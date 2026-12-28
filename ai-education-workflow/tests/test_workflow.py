"""The section 03 workflow end to end: print sheets, scan, extract, grade, QA, teacher review, release, LMS, analytics,
generated practice, tutoring, reports to parents."""

from sqlalchemy import select

from eduflow.db import session_scope
from eduflow.integrations.mail import FakeMailProvider
from eduflow.models import Submission
from eduflow.services.ocr import FakeOCR
from tests.conftest import OWNER, TEACHER, dead_jobs, drain, filled_sheets, portal_token, upload

# Q1 mc (A), Q2 tf (true), Q3 mc (B), Q4 math box (5, 2 pts), Q5 short box (rubric, 2 pts)
GOOD = {1: "A", 2: "T", 3: "B", 4: "ink", 5: "ink"}
WEAK = {1: "C", 2: "F", 3: "A", 4: "ink", 5: "ink"}


def _grade_class(api, school, answers):
    FakeOCR.script = {4: ("5", 0.97), 5: ("You need a common denominator before adding, so the result is five sixths.", 0.95)}
    out = upload(api, school, filled_sheets(api, school, answers))
    assert not dead_jobs(), dead_jobs()
    with session_scope() as s:
        unmatched = [(x.status, x.extraction) for x in s.scalars(select(Submission).where(Submission.student_id.is_(None)))]
    assert not unmatched, unmatched  # every printed sheet is matched by its signed code
    return out


def test_scan_to_release(api, school):
    T, C, A = school["tenant"], school["classroom"], school["assignment"]
    answers = [GOOD] * 6 + [WEAK] * 6
    _grade_class(api, school, answers)
    subs = api("GET", f"/tenants/{T}/classrooms/{C}/assignments", TEACHER)[0]["submissions"]
    assert sum(subs.values()) == 12, subs  # every sheet matched to its student by the signed code

    with session_scope() as s:
        rows = list(s.scalars(select(Submission).where(Submission.assignment_id == A)))
        bad = [(r.match_method, r.pages, r.status, r.student_id, r.extraction) for r in rows if not (r.match_method == "qr" and r.pages == 1)]
        assert not bad, bad
    sid0 = school["students"][0]
    with session_scope() as s:
        sub0 = s.scalar(select(Submission).where(Submission.student_id == sid0)).id
    detail = api("GET", f"/tenants/{T}/submissions/{sub0}", TEACHER)
    by_q = {a["question"]: a for a in detail["answers"]}
    assert by_q[1]["proposed_points"] == 1 and by_q[1]["method"] == "exact"
    assert by_q[2]["proposed_points"] == 1
    assert by_q[4]["method"] == "sympy" and by_q[4]["proposed_points"] == 2
    assert by_q[5]["method"] == "rubric_ai" and by_q[5]["evidence"]
    assert detail["proposed_score"] == sum(a["proposed_points"] for a in detail["answers"])
    assert detail["approved_score"] is None  # nothing is official until the teacher approves

    # Nothing is visible to the student before release
    tok = portal_token(T, "student", sid0)
    assert api("GET", "/portal/student/results", token=tok) == []

    # Review queue -> teacher decisions -> approve every paper
    queue = api("GET", f"/tenants/{T}/classrooms/{C}/review", TEACHER)
    for item in queue:
        api("POST", f"/tenants/{T}/answers/{item['answer_id']}/decision", TEACHER,
            json={"points": item["proposed_points"] or 0, "feedback": "Checked."})
    with session_scope() as s:
        ids = [x.id for x in s.scalars(select(Submission).where(Submission.assignment_id == A))]
    for x in ids:
        api("POST", f"/tenants/{T}/submissions/{x}/approve", TEACHER, json={"review_seconds": 60})
    drain()
    out = api("POST", f"/tenants/{T}/assignments/{A}/release", TEACHER, json={}, expect=202)
    assert out["releasing"] == 12
    drain()
    results = api("GET", "/portal/student/results", token=tok)
    assert len(results) == 1 and results[0]["out_of"] == 7 and results[0]["score"] >= 6  # rubric draft: partial
    one = api("GET", f"/portal/student/results/{results[0]['submission_id']}", token=tok)
    assert "answer_key" not in str(one) and len(one["answers"]) == 5

    # Dashboard and gradebook
    dash = api("GET", f"/tenants/{T}/classrooms/{C}/dashboard", TEACHER)
    assert dash["students"] == 12 and dash["class_average"] is not None
    book = api("GET", f"/tenants/{T}/classrooms/{C}/gradebook", TEACHER)
    assert len(book["rows"]) == 12
    stats = api("GET", f"/tenants/{T}/assignments/{A}/stats", TEACHER)
    assert stats[0]["difficulty"] == 0.5  # half the class chose A on question 1

    # Pilot metrics come from the teacher's own decisions
    m = api("GET", f"/tenants/{T}/pilot/metrics", OWNER)
    assert m["objective_accuracy"]["value"] == 1.0 and m["objective_accuracy"]["n"] >= 36
    assert m["time_savings"]["value"] == 0.75  # 60 s per paper against a 4-minute baseline


def test_uncertain_reads_go_to_the_teacher(api, school):
    T, C = school["tenant"], school["classroom"]
    FakeOCR.script = {4: ("5", 0.42), 5: ("", 0.99)}  # faint handwriting on Q4
    double = {1: "A", 2: "T", 3: "B", 4: "ink"}
    pdf = filled_sheets(api, school, [double])
    upload(api, school, pdf)
    queue = api("GET", f"/tenants/{T}/classrooms/{C}/review", TEACHER)
    reasons = {r for item in queue for r in item["review_reasons"]}
    assert "unclear handwriting or scan" in reasons
    item = next(i for i in queue if i["question"] == 4)
    assert item["has_crop"]
    crop = api("GET", f"/tenants/{T}/answers/{item['answer_id']}/crop", TEACHER)
    assert crop.content[:4] == b"\x89PNG"
    # A paper with an answer still waiting cannot be approved
    r = api("POST", f"/tenants/{T}/submissions/{item['submission_id']}/approve", TEACHER, json={}, expect=409)
    assert "still need" in r["detail"]
    # Changing a proposal needs a reason, and is kept as an override
    api("POST", f"/tenants/{T}/answers/{item['answer_id']}/decision", TEACHER, json={"points": 1}, expect=422)
    api("POST", f"/tenants/{T}/answers/{item['answer_id']}/decision", TEACHER,
        json={"points": 1, "reason": "work shown, final answer smudged", "corrected_response": "x = 5?"})


def test_digital_practice_tutor_and_reports(api, school):
    T, C = school["tenant"], school["classroom"]
    _grade_class(api, school, [WEAK] * 12)
    with session_scope() as s:
        ids = [x.id for x in s.scalars(select(Submission))]
    queue = api("GET", f"/tenants/{T}/classrooms/{C}/review", TEACHER)
    for item in queue:
        api("POST", f"/tenants/{T}/answers/{item['answer_id']}/decision", TEACHER, json={"points": item["proposed_points"] or 0})
    for x in ids:
        api("POST", f"/tenants/{T}/submissions/{x}/approve", TEACHER, json={})
    drain()

    # Gaps opened from approved evidence -> the builder targets them
    profile = api("GET", f"/tenants/{T}/classrooms/{C}/students/{school['students'][1]}/profile", TEACHER)
    assert profile["mastery"]
    req = api("POST", f"/tenants/{T}/classrooms/{C}/generate", TEACHER,
              json={"grade": 8, "topics": ["algebra", "fractions"], "length": 6, "format": "mixed",
                    "outputs": ["answer_key", "explanations"]}, expect=202)
    drain()
    gen = api("GET", f"/tenants/{T}/generations/{req['id']}", TEACHER)
    assert gen["status"] == "ready" and len(gen["questions"]) == 6
    assert all(q["valid"] for q in gen["questions"]), [q["problems"] for q in gen["questions"]]
    api("POST", f"/tenants/{T}/generations/{req['id']}/verdicts", TEACHER,
        json=[{"index": i, "verdict": "accepted" if i < 5 else "rejected"} for i in range(6)])
    api("POST", f"/tenants/{T}/generations/{req['id']}/assign", TEACHER, expect=202)
    drain()
    gen = api("GET", f"/tenants/{T}/generations/{req['id']}", TEACHER)
    assert gen["status"] == "assigned"

    # The student practises digitally and gets an instant check on objective items
    tok = portal_token(T, "student", school["students"][1])
    mine = api("GET", "/portal/student/assignments", token=tok)
    practice = next(a for a in mine if a["kind"] == "practice")
    detail = api("GET", f"/portal/student/assignments/{practice['id']}", token=tok)
    assert "answer_key" not in str(detail)
    q0 = detail["questions"][0]
    out = api("POST", f"/portal/student/assignments/{practice['id']}/submit", token=tok, json={"answers": {q0["id"]: "4"}}, expect=202)
    assert out["practice_check"][0]["explanation"]

    # Tutoring on a practice question: hints, never the final answer
    ts = api("POST", "/portal/student/tutor/sessions", token=tok, json={"question_id": q0["id"]}, expect=201)
    api("POST", f"/portal/student/tutor/sessions/{ts['session_id']}/messages", token=tok, json={"content": "I am stuck"}, expect=202)
    drain()
    convo = api("GET", f"/portal/student/tutor/sessions/{ts['session_id']}", token=tok)
    assert convo["messages"][-1]["role"] == "tutor" and convo["messages"][-1]["hint_level"] == 1

    # Weekly reports: drafted, approved by the teacher, then emailed to the parent in Spanish
    api("POST", f"/tenants/{T}/reports/generate", TEACHER, expect=202)
    drain()
    pending = [a for a in api("GET", f"/tenants/{T}/approvals", TEACHER) if a["action"] == "report.release"]
    assert len(pending) == 1
    parent_tok = portal_token(T, "guardian", _guardian_id(school))
    assert api("GET", "/portal/parent/reports", token=parent_tok) == []
    api("POST", f"/tenants/{T}/approvals/{pending[0]['id']}", TEACHER, json={"approve": True})
    drain()
    reports = api("GET", "/portal/parent/reports", token=parent_tok)
    assert reports and reports[0]["subject"].startswith("Informe de progreso")
    from eduflow import providers
    from eduflow.config import get_settings

    mail: FakeMailProvider = providers.mail_for(T, get_settings())
    assert any(m.to == "maria.lopez@example.com" for m in mail.sent)


def _guardian_id(school):
    from eduflow.models import Guardian

    with session_scope() as s:
        return s.scalar(select(Guardian.id).where(Guardian.student_id == school["students"][0]))
