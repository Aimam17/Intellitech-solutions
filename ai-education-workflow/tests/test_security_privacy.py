"""Isolation (FERPA scoping), tutoring restrictions, COPPA holds, deletion and retention, district suppression,
forged jobs, the management API, and fairness (same work, same proposal)."""

import io
from datetime import date, timedelta

from sqlalchemy import select

from eduflow import policy
from eduflow import queue as q
from eduflow.db import session_scope
from eduflow.models import (
    AuditEvent,
    Job,
    JobStatus,
    LearningEvidence,
    Notification,
    Student,
    StudentAnswer,
    Submission,
    Tenant,
    utcnow,
)
from eduflow.services.ocr import FakeOCR
from tests.conftest import ADMIN, DISTRICT, OWNER, TEACHER, TEACHER2, Api, dead_jobs, drain, filled_sheets, portal_token, upload


def test_teachers_see_only_their_classrooms(api, school):
    T, C, A = school["tenant"], school["classroom"], school["assignment"]
    sid = school["students"][0]
    api("GET", f"/tenants/{T}/classrooms/{C}/students", TEACHER2, expect=404)
    api("GET", f"/tenants/{T}/assignments/{A}", TEACHER2, expect=404)
    api("GET", f"/tenants/{T}/classrooms/{C}/students/{sid}/profile", TEACHER2, expect=404)
    assert api("GET", f"/tenants/{T}/classrooms", TEACHER2) == []
    assert len(api("GET", f"/tenants/{T}/classrooms", OWNER)) == 1  # the school administrator sees the school
    # Another organization sees nothing at all
    other = api("POST", "/tenants", ADMIN, json={"name": "Solo", "slug": "solo-teacher", "owner_email": "solo@x.test"})["id"]
    api("GET", f"/tenants/{T}/classrooms", "solo@x.test", expect=404)
    api("GET", f"/tenants/{other}/assignments/{A}", "solo@x.test", expect=404)
    # A teacher cannot grant roles above their own or read the audit log
    api("PUT", f"/tenants/{T}/members", TEACHER, json={"email": "x@school.test", "role": "owner"}, expect=403)
    api("GET", f"/tenants/{T}/audit", TEACHER, expect=403)


def test_portal_links_are_scoped(api, school):
    T = school["tenant"]
    tok = portal_token(T, "student", school["students"][0])
    api("GET", "/portal/parent/me", token=tok, expect=403)
    api("GET", "/portal/student/me", token="x" * 40, expect=401)
    other = portal_token(T, "student", school["students"][1])
    with session_scope() as s:
        sub = Submission(tenant_id=T, assignment_id=school["assignment"], student_id=school["students"][1], source="digital",
                         status="released", approved_score=5, released_at=utcnow())
        s.add(sub)
        s.flush()
        sub_id = sub.id
    api("GET", f"/portal/student/results/{sub_id}", token=tok, expect=404)
    assert len(api("GET", "/portal/student/results", token=other)) == 1
    # Cards are reissued: the old link stops working
    api("POST", f"/tenants/{T}/classrooms/{school['classroom']}/login-cards", TEACHER)
    api("GET", "/portal/student/me", token=tok, expect=401)


def test_tutor_is_paused_during_graded_work_and_flags_safety(api, school):
    T = school["tenant"]
    tok = portal_token(T, "student", school["students"][2])
    me = api("GET", "/portal/student/me", token=tok)
    assert me["tutoring"] == {"available": False, "reason": "graded_assessment_open"}  # the quiz is open
    api("POST", "/portal/student/tutor/sessions", token=tok, json={"topic": "algebra"}, expect=409)
    # A graded question can never be tutored, even after the quiz closes
    q1 = api("GET", f"/tenants/{T}/assignments/{school['assignment']}", TEACHER)["questions"][0]["id"]
    api("POST", f"/tenants/{T}/assignments/{school['assignment']}/close", TEACHER)
    api("POST", "/portal/student/tutor/sessions", token=tok, json={"question_id": q1}, expect=403)
    ts = api("POST", "/portal/student/tutor/sessions", token=tok, json={"topic": "algebra"}, expect=201)["session_id"]
    api("POST", f"/portal/student/tutor/sessions/{ts}/messages", token=tok, json={"content": "I want to hurt myself"}, expect=202)
    drain()
    convo = api("GET", f"/portal/student/tutor/sessions/{ts}", token=tok)["messages"]
    assert "trusted adult" in convo[-1]["content"] and "988" in convo[-1]["content"]
    with session_scope() as s:
        n = s.scalar(select(Notification).where(Notification.rule == "safety_concern"))
        assert n.audience == "teacher" and n.student_id == school["students"][2]
    log = api("GET", f"/tenants/{T}/classrooms/{school['classroom']}/tutoring?flagged=true", TEACHER)
    assert len(log) == 1


def test_under_13_without_authorization_is_held(api):
    T = api("POST", "/tenants", ADMIN, json={"name": "New School", "slug": "new-school", "kind": "school", "plan": "school_small",
                                             "owner_email": OWNER, "contract": {"students": 300}})["id"]
    api("POST", f"/tenants/{T}/agreements", OWNER, json={"kind": "dpa", "counterparty": "New School", "signed_by": "Principal Park",
                                                         "signed_on": "2026-08-01"})
    C = api("POST", f"/tenants/{T}/classrooms", OWNER, json={"name": "Math 5", "grade_level": 5})["id"]
    sid = api("POST", f"/tenants/{T}/classrooms/{C}/students", OWNER, json={"first_name": "Zoe", "last_name": "Young"})["id"]
    A = api("POST", f"/tenants/{T}/classrooms/{C}/assignments", OWNER,
            json={"title": "Check-in", "questions": [{"kind": "mc", "prompt": "1+1?", "options": ["2", "3"], "answer_key": {"answer": "A"}}]})["id"]
    api("POST", f"/tenants/{T}/assignments/{A}/publish", OWNER)
    sch = {"tenant": T, "assignment": A, "classroom": C}
    upload(Api(), sch, filled_sheets(api, sch, [{1: "A"}], who=OWNER), who=OWNER)
    with session_scope() as s:
        sub = s.scalar(select(Submission).where(Submission.student_id == sid))
        assert sub.status == "held" and "COPPA" in sub.extraction["held"]
        assert s.scalar(select(StudentAnswer).where(StudentAnswer.submission_id == sub.id)) is None
    # The school records its authorization; the teacher re-uploads and it is processed
    api("POST", f"/tenants/{T}/students/{sid}/consents", OWNER,
        json={"kind": "school_authorization", "granted": True, "given_by": "Principal", "method": "school_agreement"})
    api("POST", f"/tenants/{T}/students/{sid}/consents", TEACHER, json={"kind": "parental_consent", "granted": True,
                                                                        "given_by": "x", "method": "signed_form"}, expect=404)


def test_deletion_and_retention(api, school):
    T = school["tenant"]
    FakeOCR.script = {4: ("5", 0.97), 5: ("Common denominator first, so five sixths.", 0.95)}
    upload(api, school, filled_sheets(api, school, [{1: "A", 2: "T", 3: "B", 4: "ink", 5: "ink"}]))
    sid = school["students"][0]
    export = api("GET", f"/tenants/{T}/students/{sid}/export", OWNER)
    assert export["submissions"] and export["answers"] and export["guardians"]
    api("DELETE", f"/tenants/{T}/students/{sid}?reason=parent%20request", TEACHER, expect=403)
    counts = api("DELETE", f"/tenants/{T}/students/{sid}?reason=parent%20request", OWNER)
    assert counts["student_answers"] == 5 and counts["guardians"] == 1
    with session_scope() as s:
        st = s.get(Student, sid)
        assert st.deleted_at and st.first_name == "Deleted"
        assert s.scalar(select(Submission).where(Submission.student_id == sid)) is None
    api("GET", f"/tenants/{T}/students/{sid}/export", OWNER, expect=404)
    # Retention: the contract ended more than 60 days ago -> the monitoring agent deletes every student
    with session_scope() as s:
        s.get(Tenant, T).contract_ends_on = date.today() - timedelta(days=61)
        q.enqueue(s, tenant_id=T, type="privacy.retention_sweep", bot="monitoring", idempotency_key="sweep")
    drain()
    with session_scope() as s:
        left = s.scalars(select(Student).where(Student.tenant_id == T, Student.deleted_at.is_(None))).all()
        assert left == []


def test_forged_jobs_cannot_release_or_message(api, school):
    T = school["tenant"]
    with session_scope() as s:
        q.enqueue(s, tenant_id=T, type="grades.release", bot="orchestrator", payload={"submission_ids": ["x"]}, idempotency_key="f1")
        q.enqueue(s, tenant_id=T, type="assessment.assign", bot="assessment_generation", payload={"request_id": "x"}, idempotency_key="f2")
        q.enqueue(s, tenant_id=T, type="lms.passback", bot="orchestrator", payload={"submission_ids": ["x"]}, idempotency_key="f3")
    drain()
    with session_scope() as s:
        blocked = [e.detail.get("blocked_action") for e in s.scalars(select(AuditEvent).where(AuditEvent.action == "action.blocked"))]
    assert sorted(blocked) == ["assessment.assign", "grade.release", "lms.grade_passback"]
    for action in ("grade.auto_release", "student.label", "tutor.answer_graded", "data.train_vendor", "student.rank_public"):
        assert policy.decide(action).mode is policy.Mode.FORBIDDEN
    assert policy.decide("something.new").mode is policy.Mode.APPROVAL  # unknown actions fail closed


def test_same_work_same_proposal_whatever_the_name(api, school):
    """Fairness check: identical answers from students with different names get identical proposals."""
    FakeOCR.script = {4: ("x = -5", 0.97), 5: ("Add the denominators to get 2/5.", 0.95)}
    upload(api, school, filled_sheets(api, school, [{1: "B", 2: "T", 3: "B", 4: "ink", 5: "ink"}] * 12))
    with session_scope() as s:
        by_student = {}
        for a in s.scalars(select(StudentAnswer)):
            sub = s.get(Submission, a.submission_id)
            by_student.setdefault(sub.student_id, []).append((a.question_id, a.proposed_points, a.method))
    distinct = {tuple(sorted(v)) for v in by_student.values()}
    assert len(by_student) == 12 and len(distinct) == 1


def test_district_sees_only_suppressed_aggregates(api, school):
    D = api("POST", "/tenants", ADMIN, json={"name": "Lake County Schools", "slug": "lake-county", "kind": "district",
                                             "plan": "district", "owner_email": DISTRICT, "contract": {"annual_usd": 60000}})["id"]
    S2 = api("POST", "/tenants", ADMIN, json={"name": "Hillcrest Elementary", "slug": "hillcrest", "kind": "school",
                                              "plan": "district", "parent_id": D, "owner_email": "p@hill.test"})["id"]
    C2 = api("POST", f"/tenants/{S2}/classrooms", "p@hill.test", json={"name": "Grade 5", "grade_level": 5})["id"]
    for i in range(4):
        api("POST", f"/tenants/{S2}/classrooms/{C2}/students", "p@hill.test", json={"first_name": f"K{i}", "last_name": "L"})
    out = api("GET", f"/tenants/{D}/analytics/district", DISTRICT)
    assert out["suppression_threshold"] == 10
    hill = next(x for x in out["schools"] if x["school"] == "Hillcrest Elementary")
    assert hill["groups"][0]["students"] == "<10" and hill["groups"][0]["average"]["suppressed"]
    assert "K0" not in str(out)
    api("GET", f"/tenants/{school['tenant']}/analytics/district", DISTRICT, expect=404)  # not a member of the school
    api("GET", f"/tenants/{D}/analytics/district", "p@hill.test", expect=404)


def test_management_api_needs_admin_and_token(school):
    from eduflow.management import app

    m = Api(app)
    T = school["tenant"]
    m("GET", "/manage/tenants", ADMIN, expect=403)
    m("GET", "/manage/tenants", TEACHER, headers={"X-Management-Token": "test-management-token-0123456789abcdef"}, expect=403)
    hdr = {"X-Management-Token": "test-management-token-0123456789abcdef"}
    assert any(t["id"] == T for t in m("GET", "/manage/tenants", ADMIN, headers=hdr))
    m("PUT", f"/manage/tenants/{T}/agents/grading", ADMIN, headers=dict(hdr), json={"paused": True}, expect=422)
    m("PUT", f"/manage/tenants/{T}/agents/grading", ADMIN, headers=dict(hdr), json={"paused": True, "reason": "rubric audit"})
    snap = m("GET", f"/manage/tenants/{T}/command-center", ADMIN, headers=dict(hdr))
    assert next(a for a in snap["agents"] if a["agent"] == "grading")["state"] == "paused"
    # A paused agent's jobs wait in the queue
    upload(Api(), school, filled_sheets(Api(), school, [{1: "A"}]))
    with session_scope() as s:
        waiting = s.scalars(select(Job).where(Job.type == "submission.grade", Job.status == JobStatus.pending)).all()
        assert waiting
    assert not dead_jobs()
    i = m("POST", "/manage/incidents", ADMIN, headers=dict(hdr), json={"tenant_id": T, "severity": "high", "title": "Lost tablet",
                                                                       "detail": "A tablet with a cached session was lost."}, expect=201)
    m("PATCH", f"/manage/incidents/{i['id']}", ADMIN, headers=dict(hdr), json={"status": "contained", "schools_notified": True})


def test_uploads_are_checked(api, school):
    T, A = school["tenant"], school["assignment"]
    eicar = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    api("POST", f"/tenants/{T}/assignments/{A}/uploads", TEACHER, files={"file": ("x.pdf", io.BytesIO(b"%PDF-1.4\n" + eicar), "application/pdf")},
        expect=422)
    api("POST", f"/tenants/{T}/assignments/{A}/uploads", TEACHER, files={"file": ("x.exe", io.BytesIO(b"MZ..."), "application/octet-stream")},
        expect=422)
    api("POST", f"/tenants/{T}/assignments/{A}/uploads", TEACHER, files={"file": ("x.pdf", io.BytesIO(b"not a pdf"), "application/pdf")},
        expect=422)


def test_evidence_only_from_approved_grades(api, school):
    FakeOCR.script = {4: ("5", 0.97), 5: ("Common denominator first, five sixths.", 0.95)}
    upload(api, school, filled_sheets(api, school, [{1: "A", 2: "T", 3: "B", 4: "ink", 5: "ink"}]))
    with session_scope() as s:
        assert s.scalar(select(LearningEvidence.id)) is None  # proposals never feed analytics


def test_pages_and_live_command_center(api, school):
    from fastapi.testclient import TestClient

    from eduflow.management import app

    for path, title in (("/", "Classroom command center"), ("/student", "My classes"), ("/parent", "Family portal")):
        r = api.c.get(path)
        assert r.status_code == 200 and title in r.text and r.headers["x-frame-options"] == "DENY"
    tok = "test-management-token-0123456789abcdef"
    with TestClient(app) as c:
        with c.websocket_connect(f"/manage/ws/{school['tenant']}", headers={"X-User-Email": ADMIN},
                                 subprotocols=[f"mt.{tok}"]) as ws:
            snap = ws.receive_json()
            assert {a["agent"] for a in snap["agents"]} >= {"orchestrator", "grading", "tutoring", "monitoring"}
            assert len(snap["agents"]) == 9
        import pytest
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect(f"/manage/ws/{school['tenant']}", headers={"X-User-Email": TEACHER},
                                     subprotocols=[f"mt.{tok}"]) as ws:
                ws.receive_json()
