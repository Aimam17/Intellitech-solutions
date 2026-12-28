"""Notification rules and approved messages, LMS rosters and grade passback, plans and billing, scheduler,
curriculum retrieval, calibration and launch gates."""

import hashlib
import hmac
import io
import json
import time
from datetime import datetime, timedelta

from sqlalchemy import select

from eduflow import providers
from eduflow import queue as q
from eduflow.config import get_settings
from eduflow.db import session_scope
from eduflow.models import Assignment, LearningEvidence, LmsConnection, Notification, Student, Submission, Tenant, utcnow
from eduflow.scheduler import due_jobs
from eduflow.services.ocr import FakeOCR
from tests.conftest import ADMIN, OWNER, TEACHER, drain, filled_sheets, upload


def _evidence(T, C, sid, topic, shares, days_ago_start=20):
    """Approved work on ``topic`` in separate assessments (each a closed assignment with one graded answer)."""
    from eduflow.models import Question, StudentAnswer

    with session_scope() as s:
        for i, share in enumerate(shares):
            a = Assignment(tenant_id=T, classroom_id=C, title=f"Check {topic} {i}", created_by="t", status="closed", total_points=1)
            s.add(a)
            s.flush()
            qn = Question(tenant_id=T, assignment_id=a.id, number=1, kind="math", prompt="p", topics=[topic])
            sub = Submission(tenant_id=T, assignment_id=a.id, student_id=sid, source="digital", status="approved",
                             approved_score=share, approved_at=utcnow() - timedelta(days=days_ago_start - i))
            s.add_all([qn, sub])
            s.flush()
            ans = StudentAnswer(tenant_id=T, submission_id=sub.id, question_id=qn.id, approved_points=share)
            s.add(ans)
            s.flush()
            s.add(LearningEvidence(tenant_id=T, student_id=sid, classroom_id=C, assignment_id=a.id, answer_id=ans.id,
                                   topic=topic, earned=share, possible=1.0, observed_at=sub.approved_at))


def test_rules_draft_messages_that_wait_for_the_teacher(api, school):
    T, C, A = school["tenant"], school["classroom"], school["assignment"]
    with session_scope() as s:
        a = s.get(Assignment, A)
        a.due_at = utcnow() - timedelta(days=1)  # nobody turned it in
    for sid in school["students"][:6]:
        _evidence(T, C, sid, "fractions", [0.3, 0.4, 0.5])
    with session_scope() as s:
        q.enqueue(s, tenant_id=T, type="notify.evaluate", bot="communication", idempotency_key="rules-1")
    drain()
    rules = {n["rule"] for n in api("GET", f"/tenants/{T}/notifications", TEACHER)}
    assert {"missing_work", "persistent_difficulty", "class_difficulty"} <= rules
    pending = [a for a in api("GET", f"/tenants/{T}/approvals", TEACHER) if a["action"] == "message.missing_work"]
    assert len(pending) == 1 and pending[0]["preview"]["to"] == "maria.lopez@example.com"
    assert "Recordatorio" in pending[0]["preview"]["subject"]  # the parent reads Spanish
    mail = providers.mail_for(T, get_settings())
    assert mail.sent == []  # nothing goes out before the teacher approves
    api("POST", f"/tenants/{T}/approvals/{pending[0]['id']}", TEACHER, json={"approve": True})
    drain()
    assert [m.to for m in mail.sent] == ["maria.lopez@example.com"]
    # Evaluating again the same day does not repeat anything
    with session_scope() as s:
        before = len(s.scalars(select(Notification)).all())
        q.enqueue(s, tenant_id=T, type="notify.evaluate", bot="communication", idempotency_key="rules-2")
    drain()
    with session_scope() as s:
        assert len(s.scalars(select(Notification)).all()) == before


def test_lms_roster_and_grade_passback(api, school):
    T, C, A = school["tenant"], school["classroom"], school["assignment"]
    conn = api("POST", f"/tenants/{T}/lms/connections", OWNER, json={"provider": "google_classroom"}, expect=201)
    assert conn["capabilities"] == ["coursework", "grades", "roster"]
    clever = api("POST", f"/tenants/{T}/lms/connections", OWNER, json={"provider": "clever"}, expect=201)
    assert clever["grade_passback"] is False  # rostering only
    api("POST", f"/tenants/{T}/classrooms/{C}/lms-link", TEACHER, json={"provider": "google_classroom", "course_id": "gc-101"})
    with session_scope() as s:
        c = s.scalar(select(LmsConnection).where(LmsConnection.provider == "google_classroom"))
        fake = providers.lms_for(get_settings(), c)
        roster = [{"external_id": f"g-{i}", "first_name": f, "last_name": last} for i, (f, last) in
                  enumerate([("Ava", "Lopez"), ("Noor", "Aziz")])]
        fake.seed([{"external_id": "gc-101", "name": "Math 8", "students": roster}])
        ava = s.scalar(select(Student).where(Student.first_name == "Ava"))
        ava.lms_user_id = "g-0"
    api("POST", f"/tenants/{T}/lms/sync", TEACHER, expect=202)
    drain()
    names = [x["name"] for x in api("GET", f"/tenants/{T}/classrooms/{C}/students", TEACHER)]
    assert "Noor Aziz" in names and names.count("Ava Lopez") == 1

    FakeOCR.script = {4: ("5", 0.97), 5: ("A common denominator gives five sixths.", 0.95)}
    upload(api, school, filled_sheets(api, school, [{1: "A", 2: "T", 3: "B", 4: "ink", 5: "ink"}]))
    with session_scope() as s:
        sub = s.scalar(select(Submission).where(Submission.student_id == school["students"][0]))
        sub_id = sub.id
    for item in api("GET", f"/tenants/{T}/classrooms/{C}/review", TEACHER):
        api("POST", f"/tenants/{T}/answers/{item['answer_id']}/decision", TEACHER, json={"points": item["proposed_points"] or 0})
    api("POST", f"/tenants/{T}/submissions/{sub_id}/approve", TEACHER, json={})
    api("POST", f"/tenants/{T}/assignments/{A}/release", TEACHER, json={"lms_passback": True}, expect=202)
    drain()
    with session_scope() as s:
        c = s.scalar(select(LmsConnection).where(LmsConnection.provider == "google_classroom"))
        posted = providers.lms_for(get_settings(), c).state["posted"]
        assert len(posted) == 1 and posted[0]["student"] == "g-0"
        assert s.get(Submission, sub_id).lms_synced_at is not None


def test_plan_limits_and_billing(api):
    T = api("POST", "/tenants", ADMIN, json={"name": "Ms. Park", "slug": "ms-park", "owner_email": "park@x.test"})["id"]
    C = api("POST", f"/tenants/{T}/classrooms", "park@x.test", json={"name": "Algebra", "grade_level": 9})["id"]
    csv = "first_name,last_name\n" + "\n".join(f"S{i},L{i}" for i in range(16))
    r = api("POST", f"/tenants/{T}/classrooms/{C}/roster", "park@x.test",
            files={"file": ("roster.csv", io.BytesIO(csv.encode()), "text/csv")}, expect=402)
    assert "15 students" in r["detail"]
    api("POST", f"/tenants/{T}/lms/connections", "park@x.test", json={"provider": "canvas"}, expect=402)
    out = api("POST", f"/tenants/{T}/billing/checkout?plan=teacher_pro", "park@x.test")
    assert out["url"].startswith("https://")
    # Stripe confirms the subscription (signed webhook)
    import os

    os.environ["EDUFLOW_STRIPE_WEBHOOK_SECRET"] = "whsec_test"
    get_settings.cache_clear()
    try:
        event = {"id": "evt_1", "type": "checkout.session.completed",
                 "data": {"object": {"id": "cs_1", "metadata": {"tenant_id": T, "plan": "teacher_pro"}, "subscription": "sub_1"}}}
        body = json.dumps(event).encode()
        ts = int(time.time())
        sig = hmac.new(b"whsec_test", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        api("POST", "/billing/webhook", content=body, headers={"stripe-signature": f"t={ts},v1=bad"}, expect=400)
        api("POST", "/billing/webhook", content=body, headers={"stripe-signature": f"t={ts},v1={sig}"})
        assert api("POST", "/billing/webhook", content=body, headers={"stripe-signature": f"t={ts},v1={sig}"})["duplicate"]
    finally:
        del os.environ["EDUFLOW_STRIPE_WEBHOOK_SECRET"]
        get_settings.cache_clear()
    with session_scope() as s:
        assert s.get(Tenant, T).plan == "teacher_pro"
    api("POST", f"/tenants/{T}/classrooms/{C}/roster", "park@x.test", files={"file": ("roster.csv", io.BytesIO(csv.encode()), "text/csv")})
    assert api("GET", f"/tenants/{T}/billing", "park@x.test")["students"] == 16


def test_scheduler_runs_each_job_once_per_period(api, school):
    s = get_settings()
    friday = datetime(2026, 12, 4, 6, 45)  # a Friday, inside the daily window
    types = [j[0] for j in due_jobs(friday, s)]
    assert {"monitoring.daily", "notify.evaluate", "privacy.retention_sweep", "report.weekly", "lms.sync_rosters"} <= set(types)
    assert [j[0] for j in due_jobs(datetime(2026, 12, 4, 10, 0), s)] == ["lms.sync_rosters"]
    jan = due_jobs(datetime(2027, 1, 15, 7, 0), s)
    assert any(j[0] == "report.weekly" and j[3] == {"kind": "semester"} for j in jan)


def test_curriculum_retrieval_feeds_generation(api, school):
    T, C = school["tenant"], school["classroom"]
    from eduflow.services.curriculum import seed_standards

    with session_scope() as s:
        assert seed_standards(s) > 10
    text = ("Unit 4 lesson plan: solving two-step linear equations. Students isolate the variable by inverse operations. "
            "Example: 3x + 4 = 19, subtract 4, divide by 3. Practice equations with negative coefficients.")
    api("POST", f"/tenants/{T}/curriculum", TEACHER, data={"title": "Unit 4 plan", "kind": "lesson_plan", "license": "teacher-approved",
                                                          "classroom_id": C, "grade_level": "8"},
        files={"file": ("unit4.txt", io.BytesIO(text.encode()), "text/plain")}, expect=202)
    api("POST", f"/tenants/{T}/curriculum", TEACHER, data={"title": "District bank", "kind": "question_bank", "license": "CC BY 4.0"},
        files={"file": ("bank.txt", io.BytesIO(b"fractions"), "text/plain")}, expect=403)  # org-wide: admins only
    drain()
    docs = api("GET", f"/tenants/{T}/curriculum", TEACHER)
    assert docs[0]["status"] == "ready" and "algebra" in str(api("GET", f"/tenants/{T}/standards?grade=8", TEACHER))
    req = api("POST", f"/tenants/{T}/classrooms/{C}/generate", TEACHER,
              json={"grade": 8, "topics": ["algebra"], "length": 5, "format": "short", "outputs": ["rubric", "explanations"]}, expect=202)
    drain()
    gen = api("GET", f"/tenants/{T}/generations/{req['id']}", TEACHER)
    assert gen["sources"] and all(x["valid"] for x in gen["questions"])


def test_calibration_and_launch_gates(api, school):
    T = school["tenant"]
    gates = api("GET", f"/tenants/{T}/pilot/launch-gates", OWNER)
    assert gates["ready"] is False
    by = {g["gate"]: g["ok"] for g in gates["gates"]}
    assert by["privacy_agreements"] and by["no_open_incidents"] and not by["legal_review"]
    api("PUT", f"/tenants/{T}/pilot/reviews", OWNER, json={"area": "legal", "reviewer": "Counsel LLP", "reference": "memo-2026-11"})
    by = {g["gate"]: g["ok"] for g in api("GET", f"/tenants/{T}/pilot/launch-gates", OWNER)["gates"]}
    assert by["legal_review"]
    api("POST", f"/tenants/{T}/calibration/run", OWNER, expect=202)
    drain()
    assert api("GET", f"/tenants/{T}/calibration", OWNER)["target_accuracy"] == 0.99
    fin = api("GET", "/platform/finance", ADMIN)
    assert fin["productivity"]["value_usd"] == 8190.0 and fin["scenarios"][1]["revenue"] == 504000
