"""``recruitops-admin agent-check``: prove each AI agent works, locally, with fixed synthetic data.

It starts an isolated copy of the platform (its own SQLite database and file store unless ``--database-url`` is
given), seeds two test agencies (Scale and Starter), walks the whole recruiting flow through the real HTTP API and
worker, then checks every agent:

* its own scenario (what it must show, from the build plan's "Testing every agent locally" table);
* the checks every agent must pass: refused outside its package, retries repeat nothing, no other agency's data
  touched, every job audited, AI cost recorded against the right agent, no candidate scores or rankings, no names
  or email addresses in logs.

Mail, calendar and billing are always fakes: a check never contacts anyone. ``--live`` swaps the fake model for the
configured one (RECRUITOPS_LLM_PROVIDER, RECRUITOPS_ANTHROPIC_API_KEY) under a hard budget (``--max-usd``).

The report (``agent-check.json`` and ``agent-check.md``) lists each agent as passed, failed or not built yet, with
the outputs a founder should read before marking it verified.
"""

from __future__ import annotations

import io
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ADMIN, OWNER, RECRUITER, LEAD = "admin@check.test", "owner@check.test", "recruiter@check.test", "lead@check.test"
B_OWNER, B_RECRUITER = "owner@starter.test", "recruiter@starter.test"

# Synthetic people. Their names and addresses must never appear in logs.
PEOPLE = {
    "strong": ("Jordan", "Rivera", "jordan.rivera@example.com"),
    "thin": ("Casey", "Morgan", "casey.morgan@example.com"),
    "other": ("Riley", "Chen", "riley.chen@example.org"),
}
RESUMES = {
    "strong": """Jordan Rivera
jordan.rivera@example.com | (555) 201-3344 | Denver, CO
Senior Cloud Engineer, Acme Logistics (2019 - present)
- Built Terraform modules for 40 AWS accounts using AWS Organizations.
- Run Kubernetes (Amazon EKS) clusters with Argo CD.
- Wrote Python tooling for account vending.
Certifications: Certified Kubernetes Administrator (CKA)
Education: B.S. Computer Science, University of Colorado, 2015
""",
    "thin": """Casey Morgan
casey.morgan@example.com
IT Support Specialist, Lakeside Clinic (2021 - present)
- Reset passwords and imaged laptops.
""",
    "other": """Riley Chen
riley.chen@example.org
Data Engineer, Harbor Analytics (2018 - present)
- Built Spark pipelines on AWS EMR.
""",
}
DESCRIPTION = ("Senior Platform Engineer. Required: Terraform for infrastructure as code. "
               "Required: Kubernetes in production. Preferred: CKA certification. Required: Python scripting.")
FORBIDDEN_RESULT_KEYS = {"score", "rank", "ranking", "fit_score", "match_score", "rating", "recommendation", "verdict"}
STATUSES = ("passed", "failed", "not built yet")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class AgentResult:
    agent: str
    title: str
    package: str
    status: str = "passed"
    checks: list[Check] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    jobs: int = 0
    cost_usd: str = "0"

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append(Check(name, bool(ok), detail))


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:  # noqa: S110 - a log line that cannot be formatted is not evidence either way
            pass


# ============================================================================================ environment
def _prepare_env(workdir: Path, live: bool, max_usd: float, database_url: str | None) -> None:
    env = {"DATABASE_URL": database_url or f"sqlite:///{workdir}/agent-check.db",
           "DOCUMENT_STORE_PATH": str(workdir / "docs"), "FAKE_STATE_DIR": str(workdir / "fake"),
           "MAIL_PROVIDER": "fake", "CALENDAR_PROVIDER": "fake", "BILLING_PROVIDER": "fake", "SMS_PROVIDER": "fake",
           "PLATFORM_ADMINS": ADMIN, "AUTH_MODE": "dev", "ENVIRONMENT": "development",
           "JOB_BACKOFF_BASE_SECONDS": "0", "RATE_LIMIT_PER_MINUTE": "100000",
           "LLM_MONTHLY_BUDGET_USD": str(max_usd), "LLM_BUDGET_CEILING_USD": str(max_usd)}
    if not live:
        env["LLM_PROVIDER"] = "fake"
    for k, v in env.items():
        os.environ[f"RECRUITOPS_{k}"] = v


class _Client:
    def __init__(self):
        from fastapi.testclient import TestClient

        from recruitops.api import app

        self.c = TestClient(app)

    def __call__(self, method: str, path: str, who: str | None = None, token: str | None = None,
                 expect: int | tuple[int, ...] | None = None, **kw):
        headers = kw.pop("headers", {})
        if who:
            headers["X-User-Email"] = who
        if token:
            headers["X-Portal-Token"] = token
        r = self.c.request(method, path, headers=headers, **kw)
        ok = (expect,) if isinstance(expect, int) else expect
        if (ok and r.status_code not in ok) or (not ok and r.status_code >= 400):
            raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r


def _drain(rounds: int = 30) -> None:
    from sqlalchemy import select

    from recruitops.db import session_scope
    from recruitops.models import Job, JobStatus, utcnow
    from recruitops.worker import run_until_idle

    for _ in range(rounds):
        with session_scope() as s:
            for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                j.next_run_at = utcnow()
        if run_until_idle() == 0:
            return


def _approve_all(api: _Client, tenant: str, who: str = LEAD, action: str | None = None) -> list[str]:
    done = []
    for a in api("GET", f"/tenants/{tenant}/approvals", who):
        if action is None or a["action"] == action:
            api("POST", f"/tenants/{tenant}/approvals/{a['id']}/decision", who, json={"approve": True})
            done.append(a["action"])
    _drain()
    return done


def _portal_token(tenant: str, kind: str, subject_id: str) -> str:
    from recruitops.auth import issue_portal_link
    from recruitops.db import session_scope

    with session_scope() as s:
        return issue_portal_link(s, tenant, kind, subject_id).split("#t=")[1]


def _apply(api: _Client, slug: str, req: str, who: str) -> dict:
    from recruitops.resumes import text_pdf

    first, last, email = PEOPLE[who]
    return api("POST", f"/public/{slug}/jobs/{req}/apply",
               data={"first_name": first, "last_name": last, "email": email, "consent_processing": "true"},
               files={"resume": (f"{who}.pdf", io.BytesIO(text_pdf(RESUMES[who])), "application/pdf")})


# ============================================================================================ the walk
@dataclass
class World:
    api: _Client
    A: str = ""
    B: str = ""
    facts: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def step(self, name: str, fn) -> Any:
        try:
            return fn()
        except Exception as e:  # recorded: the agents that depend on this step fail with the reason
            self.errors.append(f"{name}: {e}")
            self.facts.setdefault("failed_steps", []).append(name)
            return None


def _seed_starter(w: World) -> None:
    api = w.api
    w.B = api("POST", "/tenants", ADMIN, json={"name": "Starter Check Agency", "slug": "starter-check",
                                              "plan": "starter", "owner_email": B_OWNER})["id"]
    api("PUT", f"/tenants/{w.B}/members", B_OWNER, json={"email": B_RECRUITER, "role": "recruiter"})
    E = api("POST", f"/tenants/{w.B}/employers", B_RECRUITER, json={"name": "Lakeside Clinic", "status": "active"})["id"]
    api("POST", f"/tenants/{w.B}/employers/{E}/contacts", B_RECRUITER, json={"name": "Sam Ortiz", "email": "sam@lakeside.test"})
    R = api("POST", f"/tenants/{w.B}/requisitions", B_RECRUITER,
            json={"employer_id": E, "title": "Data Engineer", "description": DESCRIPTION, "location": "Remote"})["id"]
    _drain()
    api("POST", f"/tenants/{w.B}/requisitions/{R}/approve-criteria", B_RECRUITER, json={"assessment_ids": []})
    _apply(api, "starter-check", R, "other")
    _drain()


def _snapshot(tenant: str) -> dict[str, int]:
    from sqlalchemy import func, select

    from recruitops import models as m
    from recruitops.db import session_scope

    out = {}
    with session_scope() as s:
        for name in ("Candidate", "Application", "Message", "Document", "Employer", "EvidenceReport", "Interview",
                     "Requisition", "Lead", "Placement"):
            model = getattr(m, name)
            out[name] = s.scalar(select(func.count()).select_from(model).where(model.tenant_id == tenant)) or 0
    return out


def _walk(w: World) -> None:
    from sqlalchemy import select

    from recruitops.db import session_scope
    from recruitops.models import Application, EmployerContact

    api, f = w.api, w.facts
    w.A = api("POST", "/tenants", ADMIN, json={"name": "Scale Check Agency", "slug": "scale-check", "plan": "scale",
                                              "owner_email": OWNER})["id"]
    A = w.A
    api("PUT", f"/tenants/{A}/members", OWNER, json={"email": RECRUITER, "role": "recruiter"})
    api("PUT", f"/tenants/{A}/members", OWNER, json={"email": LEAD, "role": "lead", "compliance_officer": True})

    def client():
        E = api("POST", f"/tenants/{A}/employers", RECRUITER, json={"name": "Orbital Freight", "status": "prospect"})["id"]
        contact = api("POST", f"/tenants/{A}/employers/{E}/contacts", RECRUITER,
                      json={"name": "Priya Shah", "email": "priya@orbital.test", "title": "VP Engineering"})["id"]
        prop = api("POST", f"/tenants/{A}/employers/{E}/agreement", LEAD,
                   json={"fee_percent": "18", "guarantee_days": 90, "payment_terms_days": 30, "agreement_ref": "MSA-CHECK-1"})
        f["agreement_pending_before_approval"] = next(
            e for e in api("GET", f"/tenants/{A}/employers", RECRUITER) if e["id"] == E)["agreement_status"]
        api("POST", f"/tenants/{A}/approvals/{prop['approval_id']}/decision", OWNER, json={"approve": True})
        _drain()
        f["agreement_status"] = next(e for e in api("GET", f"/tenants/{A}/employers", RECRUITER) if e["id"] == E)["agreement_status"]
        f["employer"], f["contact"] = E, contact
    w.step("client and agreement", client)

    def role():
        asg = api("POST", f"/tenants/{A}/assessments", LEAD,
                  json={"skill": "terraform", "title": "Terraform module review",
                        "instructions": "Review the attached Terraform module and describe the risks you see.",
                        "rubric": [{"criterion": "Identifies state and blast-radius risks", "max_points": 5}]})["id"]
        R = api("POST", f"/tenants/{A}/requisitions", RECRUITER,
                json={"employer_id": f["employer"], "title": "Senior Platform Engineer", "description": DESCRIPTION,
                      "location": "Denver, CO", "jurisdictions": ["CO"]})["id"]
        _drain()
        req = api("GET", f"/tenants/{A}/requisitions/{R}", RECRUITER)
        f["criteria_drafted"] = len(req["criteria"])
        f["criteria_approved_before_person"] = bool(req.get("criteria_approved_at"))
        api("POST", f"/tenants/{A}/requisitions/{R}/approve-criteria", RECRUITER, json={"assessment_ids": [asg]})
        _drain()
        f["req"], f["assessment"] = R, asg
    w.step("role and criteria", role)

    def applications():
        bad = api.c.post(f"/public/scale-check/jobs/{f['req']}/apply",
                         data={"first_name": "Bad", "last_name": "File", "email": "bad.file@example.com",
                               "consent_processing": "true"},
                         files={"resume": ("resume.exe", io.BytesIO(b"MZ\x90\x00binary"), "application/octet-stream")})
        f["wrong_type_status"] = bad.status_code
        big = api.c.post(f"/public/scale-check/jobs/{f['req']}/apply",
                         data={"first_name": "Big", "last_name": "File", "email": "big.file@example.com",
                               "consent_processing": "true"},
                         files={"resume": ("big.pdf", io.BytesIO(b"%PDF-1.4\n" + b"x" * (6 * 1024 * 1024)), "application/pdf")})
        f["oversize_status"] = big.status_code
        f["app_strong"] = _apply(api, "scale-check", f["req"], "strong")["application_id"]
        f["app_thin"] = _apply(api, "scale-check", f["req"], "thin")["application_id"]
        again = _apply(api, "scale-check", f["req"], "strong")
        f["duplicate_apply_same_application"] = again["application_id"] == f["app_strong"]
        _drain()
    w.step("applications", applications)

    def screening():
        for app in (f["app_strong"], f["app_thin"]):
            api("POST", f"/tenants/{A}/applications/{app}/move", RECRUITER, json={"stage": "screening"})
            _drain()
            _approve_all(api, A)
        f["detail_strong"] = api("GET", f"/tenants/{A}/applications/{f['app_strong']}", RECRUITER)
        f["detail_thin"] = api("GET", f"/tenants/{A}/applications/{f['app_thin']}", RECRUITER)
        api("POST", f"/tenants/{A}/applications/{f['app_strong']}/evidence/review", RECRUITER,
            params={"notes": "Confirmed on a call."})
    w.step("screening and evidence", screening)

    def assessment():
        api("POST", f"/tenants/{A}/applications/{f['app_strong']}/move", RECRUITER, json={"stage": "assessment"})
        _drain()
        _approve_all(api, A)
    w.step("assessment", assessment)

    def interview():
        api("POST", f"/tenants/{A}/applications/{f['app_strong']}/move", RECRUITER, json={"stage": "interview"})
        _drain()
        _approve_all(api, A)
        with session_scope() as s:
            cand = s.get(Application, f["app_strong"]).candidate_id
        f["cand_strong"] = cand
        tok = _portal_token(A, "candidate", cand)
        me = api("GET", "/portal/api/candidate/me", token=tok)
        itv = next((i for a in me["applications"] for i in a["interviews"] if i["slots"]), None)
        f["interview_slots"] = len(itv["slots"]) if itv else 0
        if itv:
            api("POST", f"/portal/api/candidate/interviews/{itv['id']}/book", token=tok, json={"slot": itv["slots"][0]})
            _drain()
            f["interview_id"] = itv["id"]
        f["cand_token"] = tok
    w.step("interview", interview)

    def submission():
        sub = api("POST", f"/tenants/{A}/applications/{f['app_strong']}/submission", RECRUITER,
                  json={"summary": "Terraform across 40 AWS accounts and production EKS; CKA certified."})
        _drain()
        _approve_all(api, A)
        api("POST", f"/portal/api/candidate/submissions/{sub['submission_id']}", token=f["cand_token"], json={"approve": True})
        _approve_all(api, A, action="submission.send")
        with session_scope() as s:
            ctc = s.get(EmployerContact, f["contact"]).id
        emp = _portal_token(A, "employer_contact", ctc)
        sid = sub["submission_id"]
        api("POST", f"/portal/api/employer/submissions/{sid}/decision", token=emp, json={"decision": "interview", "note": "panel"})
        api("POST", f"/portal/api/employer/submissions/{sid}/decision", token=emp,
            json={"decision": "offer", "note": "approved", "base_salary": 182000, "start_date": "2027-02-01"})
        _drain()
        me = api("GET", "/portal/api/candidate/me", token=f["cand_token"])
        offer = next(a["submission"] for a in me["applications"] if a["submission"] and a["submission"]["offer"])
        api("POST", f"/portal/api/candidate/offers/{offer['id']}", token=f["cand_token"], json={"accept": True})
        api("POST", f"/tenants/{A}/applications/{f['app_strong']}/placement", RECRUITER,
            json={"base_salary": 182000, "start_date": "2027-02-01", "employer_decision_note": "accepted"})
        _drain()
        _approve_all(api, A)
        _approve_all(api, A, who=OWNER)
    w.step("submission, offer and placement", submission)

    def verification():
        cand = f["cand_strong"]
        f["verification_without_consent"] = api.c.post(
            f"/tenants/{A}/verifications", headers={"X-User-Email": RECRUITER},
            json={"candidate_id": cand, "kind": "certification", "claim": {"name": "CKA"}}).status_code
        api("POST", f"/tenants/{A}/candidates/{cand}/consents", RECRUITER,
            json={"purpose": "verification", "granted": True, "note": "agreed on a call"})
        f["verification"] = api("POST", f"/tenants/{A}/verifications", RECRUITER,
                                json={"candidate_id": cand, "kind": "certification", "claim": {"name": "CKA"}})["id"]
        _drain()
    w.step("verification", verification)

    def discovery():
        from recruitops.integrations.jobboards import FakeJobBoards, Posting

        FakeJobBoards.boards = {
            ("greenhouse", "big"): [Posting("greenhouse_board", str(i), f"Senior DevOps Engineer {i}", None, "Remote")
                                    for i in range(5)],
            ("lever", "small"): [Posting("lever", "a", "Software Engineer", None, "Austin, TX")]}
        api("PATCH", f"/tenants/{A}/settings", OWNER, json={"watchlist": [
            {"company": "BigCo", "ats": "greenhouse", "token": "big"},
            {"company": "SmallCo", "ats": "lever", "token": "small"}]})
        api("POST", f"/tenants/{A}/discovery/scan", RECRUITER)
        _drain()
        f["leads"] = api("GET", f"/tenants/{A}/leads", RECRUITER)
    w.step("discovery", discovery)

    def briefs():
        app = f["app_strong"]
        api("POST", f"/tenants/{A}/applications/{app}/briefs", RECRUITER)
        _drain()
        b = api("GET", f"/tenants/{A}/applications/{app}/briefs", RECRUITER)[-1]
        f["brief_draft"] = b
        api("POST", f"/tenants/{A}/briefs/{b['id']}/send-to-candidate", RECRUITER)
        _drain()
        api("POST", f"/portal/api/candidate/briefs/{b['id']}/review", token=f["cand_token"],
            json={"corrections": [{"section": "account", "text": "The 40 accounts were across two AWS Organizations."}]})
        f["approve_corrected"] = api.c.post(f"/tenants/{A}/briefs/{b['id']}/approve", headers={"X-User-Email": LEAD}).status_code
        f["stale_edit"] = api.c.patch(f"/tenants/{A}/briefs/{b['id']}", json={"headline": "x"},
                                      headers={"X-User-Email": RECRUITER, "If-Match": '"0"'}).status_code
        b2 = api("PATCH", f"/tenants/{A}/briefs/{b['id']}", RECRUITER, headers={"If-Match": f'"{b["version"]}"'},
                 json={"account": [*b["account"], {"text": "Terraform across 40 accounts in two AWS Organizations.",
                                                   "source": "candidate correction"}]})
        api("POST", f"/tenants/{A}/briefs/{b2['id']}/send-to-candidate", RECRUITER)
        api("POST", f"/portal/api/candidate/briefs/{b2['id']}/review", token=f["cand_token"], json={"confirm": True})
        api("POST", f"/tenants/{A}/briefs/{b2['id']}/approve", LEAD)
        f["brief_approved"] = b2
        emp = _portal_token(A, "employer_contact", f["contact"])
        f["client_before_grant"] = len(api("GET", "/portal/api/employer/briefs", token=emp))
        grant = api("POST", f"/tenants/{A}/requisitions/{f['req']}/grants", LEAD, json={"contact_id": f["contact"], "days": 14})
        f["client_with_grant"] = api("GET", "/portal/api/employer/briefs", token=emp)
        other_emp = api("POST", f"/tenants/{A}/employers", RECRUITER, json={"name": "Northwind Health", "status": "active"})["id"]
        other = api("POST", f"/tenants/{A}/employers/{other_emp}/contacts", RECRUITER,
                    json={"name": "Sam Ortiz", "email": "sam@northwind.test"})["id"]
        f["other_client_status"] = api.c.get(f"/portal/api/employer/briefs/{b2['id']}",
                                             headers={"X-Portal-Token": _portal_token(A, "employer_contact", other)}).status_code
        f["emp_token"], f["grant"] = emp, grant["id"]
    w.step("briefs", briefs)

    def assistant():
        emp = f["emp_token"]
        j1 = api("POST", "/portal/api/employer/assistant", token=emp,
                 json={"requisition_id": f["req"], "question": "What Terraform experience does the candidate have?"})
        j2 = api("POST", "/portal/api/employer/assistant", token=emp,
                 json={"requisition_id": f["req"], "question": "What is their date of birth?"})
        _drain()
        f["assistant_yes"] = api("GET", f"/portal/api/employer/assistant/{j1['job_id']}", token=emp)
        f["assistant_no"] = api("GET", f"/portal/api/employer/assistant/{j2['job_id']}", token=emp)
        api("DELETE", f"/tenants/{A}/grants/{f['grant']}", LEAD)
        f["after_revoke"] = api.c.get(f"/portal/api/employer/briefs/{f['brief_approved']['id']}",
                                      headers={"X-Portal-Token": emp}).status_code
    w.step("client assistant", assistant)

    def ats():
        from recruitops import queue as q
        from recruitops.integrations.ats import FakeGreenhouse
        from recruitops.models import Employer, Submission

        with session_scope() as s:
            sub = s.scalar(select(Submission).where(Submission.tenant_id == A))
            s.get(Employer, sub.employer_id).ats = "greenhouse"
            sub.channel, sub.external_ids = "greenhouse", {"candidate_id": 1000, "application_id": 5000}
            app_stage = s.get(Application, sub.application_id).stage
            FakeGreenhouse.states = {"5000": {"state": "rejected", "stage": "Rejected after panel"}}
            q.enqueue(s, tenant_id=A, type="ats.reconcile", bot="ats", idempotency_key="check-ats-1")
        _drain()
        with session_scope() as s:
            from recruitops.models import Job, Task

            f["ats_tasks"] = len(s.scalars(select(Task.id).where(Task.tenant_id == A, Task.kind == "ats_conflict")).all())
            f["ats_stage_kept"] = s.get(Application, f["app_strong"]).stage == app_stage
            FakeGreenhouse.down = True
            jid = q.enqueue(s, tenant_id=A, type="ats.reconcile", bot="ats", idempotency_key="check-ats-2").id
        from recruitops.worker import run_until_idle

        run_until_idle()
        with session_scope() as s:
            j = s.get(Job, jid)
            f["ats_outage"] = getattr(j.status, "value", str(j.status))
        FakeGreenhouse.down = False
        _drain()
    w.step("ats", ats)

    def govtalent():
        from recruitops.models import Job

        lcat = api("POST", f"/tenants/{A}/lcats", LEAD,
                   json={"contract": "W91-TEST", "code": "SE-III", "title": "Systems Engineer III", "min_years": 5,
                         "min_education": "bachelor", "required_certs": [["CKA", "AWS SAA"]], "clearance_required": "Secret"})
        cand = f["cand_strong"]
        for fact in ({"kind": "years_experience", "value": "7", "verified": True},
                     {"kind": "education", "value": "bachelor", "verified": True},
                     {"kind": "certification", "value": "CKA", "verified": True}):
            api("POST", f"/tenants/{A}/candidates/{cand}/facts", RECRUITER, json=fact)
        job = api("POST", f"/tenants/{A}/lcats/{lcat['id']}/screen", RECRUITER)
        _drain()
        with session_scope() as s:
            f["lcat_result"] = s.get(Job, job["job_id"]).result
    w.step("govtalent", govtalent)

    def contracts():
        from datetime import date, timedelta

        from recruitops.resumes import text_pdf

        pdf = text_pdf("Form W-9 (synthetic test document)")
        ins = text_pdf("Certificate of insurance (synthetic test document)")
        sup = api("POST", f"/tenants/{A}/suppliers", LEAD,
                  data={"company": "Rivera Cloud LLC", "contact_name": "Jordan Rivera", "contact_email": "billing@rivera.test",
                        "insurance_expires_on": (date.today() + timedelta(days=365)).isoformat()},
                  files={"w9": ("w9.pdf", io.BytesIO(pdf), "application/pdf"),
                         "insurance": ("coi.pdf", io.BytesIO(ins), "application/pdf")})
        monday = date.today() - timedelta(days=date.today().weekday())
        eng = api("POST", f"/tenants/{A}/engagements", LEAD,
                  json={"employer_id": f["employer"], "candidate_id": f["cand_strong"], "supplier_id": sup["id"],
                        "bill_rate": "120", "pay_rate": "90", "start_date": monday.isoformat(),
                        "approver_contact_id": f["contact"]})
        api("POST", f"/tenants/{A}/cash-balances", OWNER, json={"as_of": date.today().isoformat(), "operating": "10000"})
        blocked = api.c.post(f"/tenants/{A}/engagements/{eng['id']}/start", json={}, headers={"X-User-Email": OWNER})
        f["start_blocked"] = blocked.status_code
        api("POST", f"/tenants/{A}/cash-balances", OWNER, json={"as_of": date.today().isoformat(), "operating": "20000"})
        api("POST", f"/tenants/{A}/engagements/{eng['id']}/start", OWNER, json={})
        ts = api("POST", f"/tenants/{A}/engagements/{eng['id']}/timesheets", RECRUITER,
                 json={"week_start": monday.isoformat(), "hours": "40"})
        f["staff_cannot_approve"] = api.c.post(f"/portal/api/employer/timesheets/{ts['id']}/decision",
                                               json={"approve": True}).status_code
        with session_scope() as s:
            ctc = s.get(EmployerContact, f["contact"]).id
        emp = _portal_token(A, "employer_contact", ctc)
        api("POST", f"/portal/api/employer/timesheets/{ts['id']}/decision", token=emp, json={"approve": True})
        _drain()
        f["invoices"] = api("GET", f"/tenants/{A}/client-invoices", OWNER)
        f["bills"] = api("GET", f"/tenants/{A}/supplier-bills", OWNER)
        f["margin"] = api("GET", f"/tenants/{A}/contracts/margin", OWNER, params={"month": monday.strftime("%Y-%m")})
        f["reserve"] = api("GET", f"/tenants/{A}/contracts/reserve", OWNER)
    w.step("contracts", contracts)

    def monitoring():
        from recruitops import queue as q

        with session_scope() as s:
            q.enqueue(s, tenant_id=A, type="monitoring.daily", bot="monitoring", idempotency_key="check-daily")
        _drain()
        f["analytics"] = api("GET", f"/tenants/{A}/analytics", OWNER)
        with session_scope() as s:
            f["applications_in_db"] = len(list(s.scalars(select(Application.id).where(Application.tenant_id == A))))
    w.step("monitoring", monitoring)

    def intake():
        body = {"agency_name": "Signup Check Agency", "owner_name": "Dana Lee", "email": "dana@signup.test",
                "package": "starter", "accept_terms": True}
        r1 = api.c.post("/api/v1/agencies", json=body, headers={"Idempotency-Key": "agent-check-signup"})
        r2 = api.c.post("/api/v1/agencies", json=body, headers={"Idempotency-Key": "agent-check-signup"})
        r3 = api.c.post("/api/v1/agencies", json={**body, "agency_name": "Changed"},
                        headers={"Idempotency-Key": "agent-check-signup"})
        _drain()
        f["signup"] = {"first": r1.status_code, "same_receipt": r1.json() == r2.json(), "changed_body": r3.status_code,
                       "receipt": r1.json().get("receipt_id")}
        inq = {"full_name": "Morgan Blake", "email": "morgan@northwind.test", "phone": "212 555 0142",
               "message": "We need a contract SRE for six months."}
        i1 = api.c.post("/api/v1/agencies/scale-check/inquiries", json=inq, headers={"Idempotency-Key": "check-inquiry-1"})
        i2 = api.c.post("/api/v1/agencies/scale-check/inquiries", json=inq, headers={"Idempotency-Key": "check-inquiry-1"})
        c1 = api.c.post("/api/v1/agencies/scale-check/candidates", headers={"Idempotency-Key": "check-cand-1"},
                        data={"full_name": "Riley Chen", "email": "riley.chen@example.org", "consent_processing": "true"})
        _drain()
        f["inquiry"] = {"first": i1.status_code, "same_receipt": i1.json() == i2.json(), "candidate": c1.status_code}
    w.step("intake", intake)


# ============================================================================================ checks
def _jobs(tenant: str, agent: str):
    from sqlalchemy import select

    from recruitops.db import session_scope
    from recruitops.models import Job

    with session_scope() as s:
        return [{"id": j.id, "type": j.type, "status": getattr(j.status, "value", str(j.status)), "key": j.idempotency_key,
                 "result": j.result, "error": j.last_error}
                for j in s.scalars(select(Job).where(Job.tenant_id == tenant, Job.bot == agent))]


def _find_keys(obj, keys: set[str], path: str = "") -> list[str]:
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in keys:
                hits.append(f"{path}.{k}")
            hits += _find_keys(v, keys, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits += _find_keys(v, keys, f"{path}[{i}]")
    return hits


def _common(w: World, res: AgentResult, logs: list[str]) -> None:
    from sqlalchemy import func, select

    from recruitops import queue as q
    from recruitops import workforce
    from recruitops.db import session_scope
    from recruitops.models import AuditEvent, LlmUsage

    jobs = _jobs(w.A, res.agent) + _jobs(w.facts.get("signup", {}).get("receipt") or "-", res.agent)
    res.jobs = len(jobs)
    res.add("ran: at least one job succeeded", any(j["status"] == "succeeded" for j in jobs),
            f"{len(jobs)} jobs: " + ", ".join(sorted({j['type'] for j in jobs})))
    dead = [f"{j['type']}: {(j['error'] or '')[:120]}" for j in jobs if j["status"] == "dead"]
    res.add("no job dead-lettered", not dead, "; ".join(dead))
    with session_scope() as s:
        ids = [j["id"] for j in jobs]
        audited = set(s.scalars(select(AuditEvent.entity_id).where(AuditEvent.action == "job.enqueued",
                                                                   AuditEvent.entity_id.in_(ids)))) if ids else set()
        res.add("every job audited", set(ids) <= audited, f"{len(set(ids) - audited)} without an audit entry")
        first = next((j for j in jobs if j["status"] == "succeeded"), None)
        if first:
            tenant = w.A if any(j["id"] == first["id"] for j in _jobs(w.A, res.agent)) else w.facts["signup"]["receipt"]
            same = q.enqueue(s, tenant_id=tenant, type=first["type"], bot=res.agent, idempotency_key=first["key"]).id
            res.add("a retried job repeats nothing (same key, same job)", same == first["id"])
        cost = s.scalar(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(LlmUsage.tenant_id == w.A,
                                                                                   LlmUsage.bot == res.agent))
        res.cost_usd = str(cost)
        known = sorted(workforce.AGENTS)
        stray = s.scalar(select(func.count()).select_from(LlmUsage).where(LlmUsage.bot.notin_(known)))
        res.add("AI cost recorded against a known agent", not stray, f"{stray} usage rows with an unknown agent")
    hits = [h for j in jobs for h in _find_keys(j["result"] or {}, FORBIDDEN_RESULT_KEYS, j["type"])]
    res.add("no candidate scores, rankings or verdicts in its output", not hits, ", ".join(hits[:5]))
    leaked = [p for who in PEOPLE.values() for p in (who[2], f"{who[0]} {who[1]}") if any(p in line for line in logs)]
    res.add("no names or email addresses in logs", not leaked, ", ".join(sorted(set(leaked))))
    res.add("another agency's data untouched", w.facts.get("b_before") == w.facts.get("b_after"),
            "" if w.facts.get("b_before") == w.facts.get("b_after") else f"{w.facts.get('b_before')} -> {w.facts.get('b_after')}")


def _gating(w: World, res: AgentResult, sample_type: str | None) -> None:
    from recruitops import plans
    from recruitops import queue as q
    from recruitops.db import session_scope
    from recruitops.models import Job

    if res.agent in plans.PACKAGES["starter"]["agents"]:
        res.add("runs in every package (Starter includes it)", True)
        return
    if not sample_type:
        return
    with session_scope() as s:
        jid = q.enqueue(s, tenant_id=w.B, type=sample_type, bot=res.agent, idempotency_key=f"gate:{res.agent}").id
    _drain()
    with session_scope() as s:
        j = s.get(Job, jid)
        error = (j.last_error or "") if j else "job missing"
        blocked = j is not None and getattr(j.status, "value", "") == "dead" and "package" in error
        res.add("refused for a Starter agency (nothing runs)", blocked, error[:160])


def _scenario(w: World, res: AgentResult) -> str | None:
    """The agent's own checks. Returns a job type to use for the package-gating check."""
    from sqlalchemy import select

    from recruitops import providers
    from recruitops.config import get_settings
    from recruitops.db import session_scope
    from recruitops.models import (
        AssessmentAssignment,
        Candidate,
        Document,
        EvidenceReport,
        Interview,
        Lead,
        Message,
        Placement,
        Requisition,
        Verification,
    )

    f, a = w.facts, res.agent
    if a == "orchestrator":
        res.add("client terms wait for the owner's approval", f.get("agreement_pending_before_approval") != "approved"
                and f.get("agreement_status") == "approved", f"{f.get('agreement_pending_before_approval')} -> {f.get('agreement_status')}")
        with session_scope() as s:
            pl = s.scalars(select(Placement).where(Placement.tenant_id == w.A)).all()
        res.add("one placement, one invoice", len(pl) == 1 and bool(pl[0].invoice_id), f"{len(pl)} placements")
        return None
    if a == "intake":
        su = f.get("signup", {})
        res.add("sign-up returns a receipt once; the same key returns the same receipt",
                su.get("first") == 201 and su.get("same_receipt"), json.dumps(su))
        res.add("the same key with a different body is refused (409)", su.get("changed_body") == 409)
        sent = [m for m in getattr(providers.mail_for("platform", get_settings()), "sent", []) if m["to"] == "dana@signup.test"]
        res.add("one verification email", len(sent) == 1, f"{len(sent)} sent")
        if sent:
            res.outputs["verification email"] = sent[0]["body"]
        inq = f.get("inquiry", {})
        res.add("employer inquiry: one receipt on retry", inq.get("first") == 201 and inq.get("same_receipt"), json.dumps(inq))
        res.add("candidate sign-up without a job or r\u00e9sum\u00e9 accepted", inq.get("candidate") == 201)
        from recruitops.models import Inquiry, Task

        with session_scope() as s:
            n_inq = len(s.scalars(select(Inquiry.id).where(Inquiry.tenant_id == w.A)).all())
            n_task = len(s.scalars(select(Task.id).where(Task.tenant_id == w.A, Task.kind.in_(["inquiry", "candidate"]))).all())
        res.add("one record and one notification per request", n_inq == 1 and n_task == 2, f"{n_inq} inquiries, {n_task} tasks")
        owner_mail = [m for m in getattr(providers.mail_for(w.A, get_settings()), "sent", []) if m["subject"].startswith("New ")]
        res.add("notifications carry no personal details",
                all("Morgan" not in m["body"] and "northwind" not in m["body"] and "Riley" not in m["body"] for m in owner_mail))
        return None
    if a == "sourcing":
        res.add("wrong file type refused", f.get("wrong_type_status") in (400, 413, 415, 422), str(f.get("wrong_type_status")))
        res.add("oversize file refused", f.get("oversize_status") in (400, 413, 422), str(f.get("oversize_status")))
        res.add("applying twice keeps one application", f.get("duplicate_apply_same_application") is True)
        with session_scope() as s:
            docs = s.scalars(select(Document).where(Document.tenant_id == w.A)).all()
            emails = s.scalars(select(Candidate.email).where(Candidate.tenant_id == w.A)).all()
        res.add("every accepted r\u00e9sum\u00e9 parsed to text", bool(docs) and all(d.text_key for d in docs), f"{len(docs)} documents")
        res.add("one candidate per person", len(emails) == len(set(emails)) and len(emails) >= 2, f"{len(emails)} candidates")
        return None
    if a == "qualification":
        res.add("criteria drafted but not approved until a person approves",
                f.get("criteria_drafted", 0) > 0 and not f.get("criteria_approved_before_person"), f"{f.get('criteria_drafted')} criteria")
        with session_scope() as s:
            reports = s.scalars(select(EvidenceReport).where(EvidenceReport.tenant_id == w.A)).all()
        bad_quotes = []
        for r in reports:
            text = RESUMES["strong"] + RESUMES["thin"]
            for item in r.items or []:
                bad_quotes += [qq for qq in item.get("quotes", []) if qq and qq not in text]
        res.add("every quote appears word for word in the r\u00e9sum\u00e9", bool(reports) and not bad_quotes,
                f"{len(reports)} reports; {len(bad_quotes)} quotes not found")
        thin = (f.get("detail_thin") or {}).get("evidence") or {}
        res.add("missing evidence is shown as an open question, not a rejection",
                bool(thin) and (f.get("detail_thin") or {}).get("stage") != "rejected")
        if reports:
            res.outputs["evidence (strong r\u00e9sum\u00e9)"] = reports[0].items
        return "qualification.extract"
    if a == "communication":
        with session_scope() as s:
            msgs = s.scalars(select(Message).where(Message.tenant_id == w.A, Message.direction == "out")).all()
        allowed = {p[2] for p in PEOPLE.values()} | {"priya@orbital.test"}
        res.add("AI-use notice sent before evidence was prepared", any(m.purpose == "notice" and m.status == "sent" for m in msgs))
        stray = [m.to_address for m in msgs if m.status == "sent" and m.to_address not in allowed]
        res.add("messages go only to the people in the search", not stray, ", ".join(stray))
        notice = next((m for m in msgs if m.purpose == "notice"), None)
        if notice:
            res.outputs["AI-use notice"] = notice.body
        return None
    if a == "interview":
        res.add("offers free slots", f.get("interview_slots", 0) > 0, f"{f.get('interview_slots')} slots")
        with session_scope() as s:
            itv = s.get(Interview, f.get("interview_id") or "-")
            req = s.get(Requisition, f.get("req") or "-")
        res.add("booking creates one calendar event", bool(itv and itv.calendar_event_id))
        guide = (req.interview_guide if req is not None and hasattr(req, "interview_guide") else None)
        if guide:
            res.outputs["interview guide"] = guide
        return None
    if a == "assessment":
        with session_scope() as s:
            asg = s.scalars(select(AssessmentAssignment).where(AssessmentAssignment.tenant_id == w.A)).all()
        res.add("the frozen exercise is assigned", len(asg) >= 1, f"{len(asg)} assignments")
        res.add("nothing is scored automatically", all(not x.scores and not x.scored_by for x in asg))
        return "assessment.assign"
    if a == "verification":
        res.add("refused without the candidate's consent", f.get("verification_without_consent") in (403, 409, 422),
                str(f.get("verification_without_consent")))
        with session_scope() as s:
            v = s.get(Verification, f.get("verification") or "-")
        res.add("verification ran and is waiting for a person's review", bool(v and v.status and not v.reviewed_by),
                v.status if v else "missing")
        return "verification.run"
    if a == "discovery":
        leads = f.get("leads") or []
        res.add("companies ranked from public hiring signals", len(leads) >= 2 and leads[0]["priority_score"] >= leads[-1]["priority_score"],
                ", ".join(f"{x['company']}={x['priority_score']}" for x in leads[:4]))
        with session_scope() as s:
            people = [x for x in s.scalars(select(Lead).where(Lead.tenant_id == w.A)) if "@" in (x.brief or "")]
        res.add("ranks companies, never people (no personal contact details)", not people)
        if leads:
            res.outputs["top lead signals"] = leads[0]["signals"]
        return "discovery.scan"
    if a == "brief":
        d = f.get("brief_draft") or {}
        res.add("draft separates the candidate's account, what was observed and what is open",
                bool(d.get("account")) and isinstance(d.get("observed"), list) and isinstance(d.get("open_questions"), list),
                f"{len(d.get('account', []))} account, {len(d.get('observed', []))} observed, {len(d.get('open_questions', []))} open")
        res.add("the candidate's account quotes their own r\u00e9sum\u00e9 word for word",
                all(ln["text"].split('"')[1] in RESUMES["strong"] for ln in d.get("account", []) if '"' in ln["text"]))
        res.add("a corrected version cannot be approved", f.get("approve_corrected") == 409, str(f.get("approve_corrected")))
        res.add("an edit with a stale version is refused (412)", f.get("stale_edit") == 412, str(f.get("stale_edit")))
        res.add("clients see nothing before a grant", f.get("client_before_grant") == 0)
        seen = f.get("client_with_grant") or []
        res.add("the client sees only the approved version", [x["version"] for x in seen] == [(f.get("brief_approved") or {}).get("version")])
        res.add("internal fields never reach the client", all("corrections" not in x and "created_by" not in x for x in seen))
        res.add("another client cannot open the brief", f.get("other_client_status") == 404, str(f.get("other_client_status")))
        if seen:
            res.outputs["approved brief as the client sees it"] = seen[0]
        return None
    if a == "client_assistant":
        yes, no = f.get("assistant_yes") or {}, f.get("assistant_no") or {}
        res.add("answers by quoting approved briefs", bool(yes.get("quotes")) and "Terraform" in (yes.get("answer") or ""))
        res.add("declines what the briefs do not cover", not no.get("quotes") and "do not cover" in (no.get("answer") or ""))
        res.add("a revoked grant closes access at once", f.get("after_revoke") == 404, str(f.get("after_revoke")))
        res.outputs["assistant answer"] = yes.get("answer")
        return "assistant.answer"
    if a == "ats":
        res.add("a difference becomes a task for a person", f.get("ats_tasks") == 1, str(f.get("ats_tasks")))
        res.add("the pipeline stage is never changed by the sync", f.get("ats_stage_kept") is True)
        res.add("an outage retries later and loses nothing", f.get("ats_outage") == "pending", str(f.get("ats_outage")))
        return "ats.reconcile"
    if a == "govtalent":
        screen: dict = f.get("lcat_result") or {}
        rows = screen.get("candidates") or []
        checks = {c["requirement"].split(":")[0]: c["status"] for c in (rows[0]["checks"] if rows else [])}
        res.add("uses only confirmed facts; a missing clearance is not met, never inferred",
                bool(rows) and checks.get("Clearance") == "not_met" and rows[0]["overall"] == "not_qualified", json.dumps(checks))
        res.add("results listed in neutral order, not ranked", screen.get("order") == "by name, not ranked")
        res.outputs["labour-category screen"] = screen
        return "govcon.screen_pool"
    if a == "contracts":
        inv, bills = f.get("invoices") or [], f.get("bills") or []
        res.add("a start that would leave a reserve shortfall is blocked", f.get("start_blocked") == 409, str(f.get("start_blocked")))
        res.add("hours need the client's approver, not agency staff", f.get("staff_cannot_approve") in (401, 403, 404),
                str(f.get("staff_cannot_approve")))
        res.add("invoice and supplier bill match the cent (40 h x $120 and x $90)",
                [i["amount"] for i in inv] == ["4800.00"] and [b["amount"] for b in bills] == ["3600.00"],
                f"{[i['amount'] for i in inv]} / {[b['amount'] for b in bills]}")
        res.add("margin report shows the $1,200 spread", (f.get("margin") or {}).get("spread") == "1200.00")
        res.add("reserve counts next month's $14,400 supplier pay", (f.get("reserve") or {}).get("next_month_obligations") == "14400.00",
                json.dumps(f.get("reserve")))
        res.outputs["reserve"] = f.get("reserve")
        return "contracts.reserve_check"
    if a == "monitoring":
        an = f.get("analytics") or {}
        res.add("analytics answer", bool(an))
        res.outputs["analytics"] = an
        return None
    return None


def run(agents: list[str] | None = None, *, live: bool = False, max_usd: float = 5.0, out_dir: str | None = None,
        database_url: str | None = None) -> dict:
    workdir = Path(tempfile.mkdtemp(prefix="agent-check-"))
    _prepare_env(workdir, live, max_usd, database_url)
    from recruitops import plans, providers, workforce
    from recruitops.agents.base import REGISTRY
    from recruitops.config import get_settings
    from recruitops.db import init_db

    get_settings.cache_clear()
    init_db()
    providers.reset_fakes()
    capture = _Capture()
    capture.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.addHandler(capture)
    previous = root.level
    root.setLevel(logging.INFO)
    started = time.time()
    w = World(_Client())
    try:
        w.step("seed starter agency", lambda: _seed_starter(w))
        w.facts["b_before"] = _snapshot(w.B) if w.B else None
        _walk(w)
        w.facts["b_after"] = _snapshot(w.B) if w.B else None
        built = {spec.agent for spec in REGISTRY.values()}
        selected = agents or list(workforce.AGENTS)
        results = []
        for name in selected:
            agent = workforce.AGENTS[name]
            res = AgentResult(name, agent.title, plans.cheapest_with(name) or "-")
            if name not in built:
                res.status = "not built yet"
                results.append(res)
                continue
            gate_type = w.step(f"scenario {name}", lambda r=res: _scenario(w, r))
            _common(w, res, capture.lines)
            _gating(w, res, gate_type)
            res.status = "passed" if all(c.ok for c in res.checks) else "failed"
            results.append(res)
    finally:
        root.removeHandler(capture)
        root.setLevel(previous)
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "seconds": round(time.time() - started, 1),
        "model": "live" if live else "fake", "max_usd": max_usd,
        "summary": {s: sum(1 for r in results if r.status == s) for s in STATUSES},
        "walk_errors": w.errors, "log_lines_checked": len(capture.lines),
        "agents": [{"agent": r.agent, "title": r.title, "package": r.package, "status": r.status, "jobs": r.jobs,
                    "cost_usd": r.cost_usd, "checks": [vars(c) for c in r.checks], "outputs": r.outputs} for r in results],
    }
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "agent-check.json").write_text(json.dumps(report, indent=2, default=str))
        (out / "agent-check.md").write_text(_markdown(report))
    return report


def _markdown(report: dict) -> str:
    lines = [f"# Agent check ({report['model']} model)", "",
             f"{report['generated_at']} - {report['seconds']} s - " +
             ", ".join(f"{v} {k}" for k, v in report["summary"].items()), ""]
    if report["walk_errors"]:
        lines += ["## Steps that failed", "", *[f"- {e}" for e in report["walk_errors"]], ""]
    lines += ["| Agent | Package | Status | Jobs | AI cost (USD) |", "| --- | --- | --- | --- | --- |"]
    lines += [f"| {a['title']} | {a['package']} | {a['status']} | {a['jobs']} | {a['cost_usd']} |" for a in report["agents"]]
    for a in report["agents"]:
        if a["status"] == "not built yet":
            continue
        lines += ["", f"## {a['title']}: {a['status']}", ""]
        lines += [f"- [{'x' if c['ok'] else ' '}] {c['name']}" + (f" ({c['detail']})" if c["detail"] else "") for c in a["checks"]]
        for k, v in a["outputs"].items():
            lines += ["", f"**Output to review: {k}**", "", "```", (v if isinstance(v, str) else json.dumps(v, indent=2, default=str))[:3000], "```"]
    return "\n".join(lines) + "\n"


LOG = Path(__file__).resolve().parent.parent / "docs" / "agent-verification-log.md"
LOG_HEADER = """# Agent verification log

An agent is **verified** when it has passed agent-check with the fake model (CI, on every change) and with the real
model, and a founder has read the outputs the report lists. Rows are added by
`recruitops-admin agent-signoff --report <live agent-check.json> --agent <name> --by "<name>"` and committed through a
pull request, so every sign-off is reviewed. A later change to an agent's code means checking it again.

| Signed on | Agent | Verified by | Live report (sha256) | Report time | Notes |
| --- | --- | --- | --- | --- | --- |
"""


def signoff(report_path: str, agents: list[str], by: str, notes: str = "", log: Path = LOG) -> list[str]:
    """Record a founder's sign-off for agents that passed a live run. Refuses anything else."""
    import hashlib

    raw = Path(report_path).read_bytes()
    report = json.loads(raw)
    if report.get("model") != "live":
        raise ValueError("sign-off needs a report from a --live run (the real model)")
    if not by.strip():
        raise ValueError("say who is signing off (--by)")
    status = {a["agent"]: a["status"] for a in report.get("agents", [])}
    bad = [a for a in agents if status.get(a) != "passed"]
    if bad:
        raise ValueError("these agents did not pass in that report: " + ", ".join(bad))
    digest = hashlib.sha256(raw).hexdigest()[:16]
    if not log.exists():
        log.write_text(LOG_HEADER)
    clean = notes.replace("|", "/").replace("\n", " ").strip()
    rows = [f"| {time.strftime('%Y-%m-%d')} | {a} | {by.strip()} | {digest} | {report.get('generated_at', '')} | {clean} |"
            for a in agents]
    with log.open("a") as fh:
        fh.write("\n".join(rows) + "\n")
    return rows


def verified(log: Path = LOG) -> set[str]:
    if not log.exists():
        return set()
    return {line.split("|")[2].strip() for line in log.read_text().splitlines()
            if line.startswith("| 2") and line.count("|") >= 7}


def main(args) -> int:
    from recruitops import workforce

    agents = None if args.all or not args.agent else args.agent
    for a in agents or []:
        if a not in workforce.AGENTS:
            print(f"unknown agent {a}; choose from {', '.join(workforce.AGENTS)}")
            return 2
    report = run(agents, live=args.live, max_usd=args.max_usd, out_dir=args.out, database_url=args.database_url)
    done = verified()
    for a in report["agents"]:
        print(f"{a['status']:>14}  {a['title']}" + ("  (signed off)" if a["agent"] in done else ""))
    if report["walk_errors"]:
        print("steps that failed:\n  " + "\n  ".join(report["walk_errors"]))
    print(f"report: {args.out}/agent-check.md" if args.out else "")
    return 1 if report["summary"]["failed"] else 0
