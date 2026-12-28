"""LMS and roster integrations (section 05): import rosters and coursework, pass approved grades back.

| System                       | Roster | Coursework | Grade passback | API                                        |
|------------------------------|--------|------------|----------------|--------------------------------------------|
| Google Classroom             | yes    | yes        | yes (draft then assigned grade) | classroom.googleapis.com/v1 |
| Canvas                       | yes    | yes        | yes (submission posted_grade)   | /api/v1 on the school's Canvas |
| Microsoft Teams for Education| yes    | yes        | yes (outcomes; returned by the teacher) | Microsoft Graph education |
| Clever                       | yes    | no         | no (rostering only)             | api.clever.com/v3.0 |
| ClassLink (OneRoster 1.1)    | yes    | line items | results                          | OneRoster REST |

LTI 1.3 Advantage (Assignment and Grade Services) is the route for other platforms; it needs a registration with
each platform and is listed as to be confirmed per school. Grades go back only after the teacher approved them
(policy ``lms.grade_passback``), and the passback is idempotent per submission.

Credentials are per organization, stored in Secrets Manager as ``EDUFLOW_LMS_CREDENTIALS`` (a JSON object keyed by
connection id); access tokens are refreshed by the platform's own OAuth flow. Nothing here stores a password.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

import httpx

PROVIDERS = ("google_classroom", "canvas", "microsoft", "clever", "classlink")
CAPABILITIES = {"google_classroom": {"roster", "coursework", "grades"}, "canvas": {"roster", "coursework", "grades"},
                "microsoft": {"roster", "coursework", "grades"}, "clever": {"roster"},
                "classlink": {"roster", "coursework", "grades"}}


class LmsError(Exception):
    pass


@dataclass
class RosterClass:
    external_id: str
    name: str
    subject: str | None = None
    grade_level: str | None = None
    students: list[dict] = field(default_factory=list)  # {external_id, first_name, last_name, email?, grade?}


@dataclass
class Coursework:
    external_id: str
    title: str
    max_points: float | None


class LmsAdapter(ABC):
    provider = "base"

    @abstractmethod
    def classes(self) -> list[RosterClass]: ...

    def coursework(self, class_id: str) -> list[Coursework]:
        raise LmsError(f"{self.provider} does not provide coursework")

    def ensure_coursework(self, class_id: str, title: str, max_points: float) -> str:
        raise LmsError(f"{self.provider} cannot create coursework")

    def post_grade(self, class_id: str, coursework_id: str, student_id: str, score: float, max_points: float) -> dict:
        raise LmsError(f"{self.provider} does not accept grades (rostering only)")


class FakeLms(LmsAdapter):
    """In-memory classroom for development and tests; grades it receives are kept in ``posted``."""

    def __init__(self, provider: str = "fake", path: str | None = None):
        self.provider = provider
        self.path = Path(path) if path else None
        self.state = {"classes": [], "coursework": {}, "posted": []}
        if self.path and self.path.exists():
            self.state = json.loads(self.path.read_text())

    def _save(self):
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.state))

    def seed(self, classes: list[dict]):
        self.state["classes"] = classes
        self._save()

    def classes(self):
        return [RosterClass(**c) for c in self.state["classes"]]

    def coursework(self, class_id):
        return [Coursework(**c) for c in self.state["coursework"].get(class_id, [])]

    def ensure_coursework(self, class_id, title, max_points):
        for c in self.state["coursework"].setdefault(class_id, []):
            if c["title"] == title:
                return c["external_id"]
        cid = f"cw-{len(self.state['coursework'][class_id]) + 1}"
        self.state["coursework"][class_id].append({"external_id": cid, "title": title, "max_points": max_points})
        self._save()
        return cid

    def post_grade(self, class_id, coursework_id, student_id, score, max_points):
        if self.provider == "clever":
            return super().post_grade(class_id, coursework_id, student_id, score, max_points)
        entry = {"class": class_id, "coursework": coursework_id, "student": student_id, "score": score}
        self.state["posted"] = [p for p in self.state["posted"] if not (p["coursework"] == coursework_id and p["student"] == student_id)]
        self.state["posted"].append(entry)
        self._save()
        return {"status": "posted", **entry}


class _Http(LmsAdapter):
    base = ""

    def __init__(self, token: str, client: httpx.Client | None = None, base: str | None = None):
        self.base = (base or self.base).rstrip("/")
        self.http = client or httpx.Client(timeout=30)
        self.headers = {"Authorization": f"Bearer {token}"}

    def _get(self, path: str, **params) -> dict | list:
        r = self.http.get(f"{self.base}{path}", headers=self.headers, params=params)
        if r.status_code >= 400:
            raise LmsError(f"{self.provider} GET {path}: {r.status_code}")
        return r.json()

    def _send(self, method: str, path: str, body: dict, params: dict | None = None) -> dict:
        r = self.http.request(method, f"{self.base}{path}", headers=self.headers, json=body, params=params)
        if r.status_code >= 400:
            raise LmsError(f"{self.provider} {method} {path}: {r.status_code}")
        return r.json() if r.content else {}


class GoogleClassroom(_Http):
    provider = "google_classroom"
    base = "https://classroom.googleapis.com/v1"
    # Scopes: classroom.courses.readonly, classroom.rosters.readonly, classroom.coursework.students

    def classes(self):
        out = []
        for c in self._get("/courses", courseStates="ACTIVE").get("courses", []):
            students = self._get(f"/courses/{c['id']}/students").get("students", [])
            out.append(RosterClass(c["id"], c["name"], c.get("section"), None,
                                   [{"external_id": s["userId"], "first_name": s["profile"]["name"].get("givenName", ""),
                                     "last_name": s["profile"]["name"].get("familyName", ""),
                                     "email": s["profile"].get("emailAddress")} for s in students]))
        return out

    def coursework(self, class_id):
        return [Coursework(w["id"], w["title"], w.get("maxPoints"))
                for w in self._get(f"/courses/{class_id}/courseWork").get("courseWork", [])]

    def ensure_coursework(self, class_id, title, max_points):
        for w in self.coursework(class_id):
            if w.title == title:
                return w.external_id
        return self._send("POST", f"/courses/{class_id}/courseWork",
                          {"title": title, "workType": "ASSIGNMENT", "state": "PUBLISHED", "maxPoints": max_points})["id"]

    def post_grade(self, class_id, coursework_id, student_id, score, max_points):
        subs = self._get(f"/courses/{class_id}/courseWork/{coursework_id}/studentSubmissions", userId=student_id)
        sub = (subs.get("studentSubmissions") or [None])[0]
        if sub is None:
            raise LmsError("no Classroom submission for this student")
        self._send("PATCH", f"/courses/{class_id}/courseWork/{coursework_id}/studentSubmissions/{sub['id']}",
                   {"draftGrade": score, "assignedGrade": score}, params={"updateMask": "draftGrade,assignedGrade"})
        return {"status": "posted", "submission": sub["id"]}


class Canvas(_Http):
    provider = "canvas"

    def classes(self):
        out = []
        for c in self._get("/api/v1/courses", enrollment_type="teacher", state="available", per_page=100):
            users = self._get(f"/api/v1/courses/{c['id']}/users", enrollment_type="student", per_page=200)
            out.append(RosterClass(str(c["id"]), c["name"], None, None,
                                   [{"external_id": str(u["id"]), "first_name": u.get("short_name") or u["name"].split(" ")[0],
                                     "last_name": u.get("sortable_name", "").split(",")[0], "email": u.get("email")} for u in users]))
        return out

    def coursework(self, class_id):
        return [Coursework(str(a["id"]), a["name"], a.get("points_possible"))
                for a in self._get(f"/api/v1/courses/{class_id}/assignments", per_page=100)]

    def ensure_coursework(self, class_id, title, max_points):
        for a in self.coursework(class_id):
            if a.title == title:
                return a.external_id
        return str(self._send("POST", f"/api/v1/courses/{class_id}/assignments",
                              {"assignment": {"name": title, "points_possible": max_points, "published": True}})["id"])

    def post_grade(self, class_id, coursework_id, student_id, score, max_points):
        self._send("PUT", f"/api/v1/courses/{class_id}/assignments/{coursework_id}/submissions/{student_id}",
                   {"submission": {"posted_grade": str(score)}})
        return {"status": "posted"}


class MicrosoftEducation(_Http):
    provider = "microsoft"
    base = "https://graph.microsoft.com/v1.0"
    # Permissions: EduRoster.ReadBasic, EduAssignments.ReadWrite (delegated, the teacher's own classes)

    def classes(self):
        out = []
        for c in self._get("/education/me/classes").get("value", []):
            members = self._get(f"/education/classes/{c['id']}/members").get("value", [])
            out.append(RosterClass(c["id"], c["displayName"], None, None,
                                   [{"external_id": m["id"], "first_name": m.get("givenName", ""), "last_name": m.get("surname", ""),
                                     "email": m.get("mail")} for m in members]))
        return out

    def coursework(self, class_id):
        return [Coursework(a["id"], a["displayName"], (a.get("grading") or {}).get("maxPoints"))
                for a in self._get(f"/education/classes/{class_id}/assignments").get("value", [])]

    def post_grade(self, class_id, coursework_id, student_id, score, max_points):
        subs = self._get(f"/education/classes/{class_id}/assignments/{coursework_id}/submissions",
                         **{"$filter": f"recipient/userId eq '{student_id}'"}).get("value", [])
        if not subs:
            raise LmsError("no Teams submission for this student")
        sid = subs[0]["id"]
        outcomes = self._get(f"/education/classes/{class_id}/assignments/{coursework_id}/submissions/{sid}/outcomes").get("value", [])
        points = next((o for o in outcomes if o.get("@odata.type") == "#microsoft.graph.educationPointsOutcome"), None)
        if points is None:
            raise LmsError("assignment has no points outcome")
        self._send("PATCH", f"/education/classes/{class_id}/assignments/{coursework_id}/submissions/{sid}/outcomes/{points['id']}",
                   {"@odata.type": "#microsoft.graph.educationPointsOutcome",
                    "points": {"@odata.type": "#microsoft.graph.educationAssignmentPointsGrade", "points": score}})
        return {"status": "posted", "note": "the teacher returns the submission in Teams to publish it"}


class Clever(_Http):
    provider = "clever"
    base = "https://api.clever.com/v3.0"

    def classes(self):
        out = []
        for s in self._get("/sections").get("data", []):
            d = s["data"]
            users = self._get(f"/sections/{d['id']}/users", role="student").get("data", [])
            out.append(RosterClass(d["id"], d.get("name", ""), d.get("subject"), d.get("grade"),
                                   [{"external_id": u["data"]["id"], "first_name": u["data"]["name"].get("first", ""),
                                     "last_name": u["data"]["name"].get("last", ""), "email": u["data"].get("email")} for u in users]))
        return out


class ClassLinkOneRoster(_Http):
    provider = "classlink"
    # base: the district's OneRoster endpoint, e.g. https://<tenant>.oneroster.com/ims/oneroster/v1p1

    def classes(self):
        out = []
        for c in self._get("/classes", limit=500).get("classes", []):
            users = self._get(f"/classes/{c['sourcedId']}/students").get("users", [])
            out.append(RosterClass(c["sourcedId"], c["title"], ",".join(c.get("subjects") or []) or None,
                                   ",".join(c.get("grades") or []) or None,
                                   [{"external_id": u["sourcedId"], "first_name": u.get("givenName", ""), "last_name": u.get("familyName", ""),
                                     "email": u.get("email")} for u in users]))
        return out

    def coursework(self, class_id):
        return [Coursework(li["sourcedId"], li["title"], li.get("resultValueMax"))
                for li in self._get(f"/classes/{class_id}/lineItems").get("lineItems", [])]

    def post_grade(self, class_id, coursework_id, student_id, score, max_points):
        rid = f"{coursework_id}-{student_id}"
        self._send("PUT", f"/results/{rid}", {"result": {"sourcedId": rid, "status": "active", "lineItem": {"sourcedId": coursework_id},
                                                         "student": {"sourcedId": student_id}, "score": score,
                                                         "scoreStatus": "fully graded"}})
        return {"status": "posted"}


ADAPTERS = {"google_classroom": GoogleClassroom, "canvas": Canvas, "microsoft": MicrosoftEducation, "clever": Clever,
            "classlink": ClassLinkOneRoster}
