"""Student and parent portals (section 01B, 01C).

Students sign in with the access link on their login card; parents with the link the teacher sends. A student sees
their own assignments, released grades and feedback, practice and the supervised tutor. A parent sees released
grades, approved reports, milestones and messages, and can record consent. Neither sees other students, class
rankings, AI proposals that the teacher has not approved, or answer keys.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from eduflow import audit, providers
from eduflow import queue as q
from eduflow.auth import PortalSubject, guardian_portal, student_portal
from eduflow.config import get_settings
from eduflow.db import get_session
from eduflow.models import (
    Assignment,
    Classroom,
    Consent,
    Enrollment,
    Guardian,
    Message,
    Question,
    Report,
    Student,
    StudentAnswer,
    Submission,
    Tenant,
    TutorMessage,
    TutorSession,
    utcnow,
)
from eduflow.services import grading, mathcheck, tutoring
from eduflow.storage import IntakeRejected, ScannerUnavailable, validate_upload

router = APIRouter(prefix="/portal")


def _rooms(s: Session, student: Student) -> list[Classroom]:
    return list(s.scalars(select(Classroom).join(Enrollment, Enrollment.classroom_id == Classroom.id)
                          .where(Enrollment.student_id == student.id)))


def _visible_assignments(s: Session, student: Student) -> list[Assignment]:
    rooms = [r.id for r in _rooms(s, student)]
    rows = s.scalars(select(Assignment).where(Assignment.classroom_id.in_(rooms or [""]), Assignment.status.in_(["published", "closed"]))
                     .order_by(Assignment.due_at.is_(None), Assignment.due_at, Assignment.created_at.desc()))
    return [a for a in rows if not a.assigned_student_ids or student.id in a.assigned_student_ids]


def _assignment(s: Session, student: Student, assignment_id: str) -> Assignment:
    for a in _visible_assignments(s, student):
        if a.id == assignment_id:
            return a
    raise HTTPException(404, "assignment not found")


def _released(s: Session, student: Student) -> list[dict]:
    out = []
    for sub, a in s.execute(select(Submission, Assignment).join(Assignment, Assignment.id == Submission.assignment_id)
                            .where(Submission.student_id == student.id, Submission.status == "released")
                            .order_by(Submission.released_at.desc())).all():
        out.append({"submission_id": sub.id, "assignment": a.title, "kind": a.kind, "score": sub.approved_score,
                    "out_of": a.total_points, "released_at": sub.released_at})
    return out


# ============================================================================================ student
@router.get("/student/me")
def student_me(sub: PortalSubject = Depends(student_portal), s: Session = Depends(get_session)) -> dict:
    st = sub.student
    t = s.get(Tenant, st.tenant_id)
    g = tutoring.gate(s, st)
    return {"first_name": st.first_name, "locale": st.locale, "school": t.branding.get("display_name", t.name),
            "branding": t.branding, "classes": [{"id": r.id, "name": r.name, "subject": r.subject} for r in _rooms(s, st)],
            "accommodations": st.accommodations, "tutoring": {"available": g.allowed, "reason": g.reason}}


class LocaleIn(BaseModel):
    locale: str = Field(pattern="^(en|es)$")


@router.put("/student/locale")
def student_locale(body: LocaleIn, sub: PortalSubject = Depends(student_portal)) -> dict:
    sub.student.locale = body.locale
    return {"locale": body.locale}


@router.get("/student/assignments")
def student_assignments(sub: PortalSubject = Depends(student_portal), s: Session = Depends(get_session)) -> list[dict]:
    st = sub.student
    mine = {x.assignment_id: x for x in s.scalars(select(Submission).where(Submission.student_id == st.id))}
    out = []
    for a in _visible_assignments(s, st):
        x = mine.get(a.id)
        out.append({"id": a.id, "title": a.title, "kind": a.kind, "mode": a.mode, "graded": a.graded, "due_at": a.due_at,
                    "status": ("released" if x and x.status == "released" else "submitted" if x else
                               "closed" if a.status == "closed" else "to_do"),
                    "extended_time": st.accommodations.get("extended_time")})
    return out


@router.get("/student/assignments/{assignment_id}")
def student_assignment(assignment_id: str, sub: PortalSubject = Depends(student_portal), s: Session = Depends(get_session)) -> dict:
    a = _assignment(s, sub.student, assignment_id)
    qs = s.scalars(select(Question).where(Question.assignment_id == a.id).order_by(Question.number))
    return {"id": a.id, "title": a.title, "kind": a.kind, "mode": a.mode, "due_at": a.due_at, "graded": a.graded,
            "questions": [{"id": x.id, "number": x.number, "kind": x.kind, "prompt": x.prompt, "options": x.options,
                           "points": x.points} for x in qs]}  # never the answer key


class AnswersIn(BaseModel):
    answers: dict[str, str] = Field(max_length=100)  # question id -> response


@router.post("/student/assignments/{assignment_id}/submit", status_code=202)
def submit(assignment_id: str, body: AnswersIn, sub: PortalSubject = Depends(student_portal), s: Session = Depends(get_session)) -> dict:
    """Digital answers. Graded work becomes a proposal for the teacher; practice also gets an instant check on
    objective questions (correct or not, with the worked explanation). Practice is never an official grade."""
    st = sub.student
    a = _assignment(s, st, assignment_id)
    if a.status != "published":
        raise HTTPException(409, "this assignment is closed")
    if a.mode != "digital":
        raise HTTPException(409, "hand in this assignment on paper or upload a photo")
    from eduflow.services import privacy

    ok, why = privacy.processing_allowed(s, st)
    if not ok:
        raise HTTPException(403, "your school needs to complete a permission form first")
    if a.kind != "practice" and s.scalar(select(Submission.id).where(Submission.assignment_id == a.id, Submission.student_id == st.id)):
        raise HTTPException(409, "already submitted")
    questions = {x.id: x for x in s.scalars(select(Question).where(Question.assignment_id == a.id))}
    if set(body.answers) - set(questions):
        raise HTTPException(422, "unknown question")
    x = Submission(tenant_id=st.tenant_id, assignment_id=a.id, student_id=st.id, source="digital", status="received",
                   match_method="portal", late=bool(a.due_at and utcnow() > a.due_at))
    s.add(x)
    s.flush()
    checks = []
    for qid, question in questions.items():
        response = (body.answers.get(qid) or "")[:4000]
        s.add(StudentAnswer(tenant_id=st.tenant_id, submission_id=x.id, question_id=qid, response=response,
                            extracted_response=response, extraction_confidence=1.0))
        if a.kind == "practice" and question.kind in ("mc", "tf", "math", "fill"):
            p = grading.grade(question, response)
            checks.append({"question_id": qid, "number": question.number, "correct": p.points >= question.points - 1e-9,
                           "explanation": question.explanation, "hint": _hint(p.error_tags)})
    q.enqueue(s, tenant_id=st.tenant_id, type="submission.grade", bot="grading", payload={"submission_id": x.id},
              idempotency_key=f"grade:{x.id}", student_id=st.id)
    audit.record(s, st.tenant_id, sub.actor, "work.submitted", "submission", x.id)
    return {"submission_id": x.id, "practice_check": checks or None}


def _hint(tags: list[str]) -> str | None:
    return {"sign_error": "Check the signs when you move terms.", "reciprocal": "Check which number goes on top.",
            "place_value": "Line up the place values.", "rounding": "Check your rounding.",
            "unsimplified": "Simplify your answer."}.get(next(iter(tags or []), ""), None)


@router.post("/student/assignments/{assignment_id}/photo", status_code=202)
async def upload_photo(assignment_id: str, file: UploadFile = File(...), sub: PortalSubject = Depends(student_portal),
                       s: Session = Depends(get_session)) -> dict:
    st = sub.student
    a = _assignment(s, st, assignment_id)
    if a.status != "published":
        raise HTTPException(409, "this assignment is closed")
    data = await file.read()
    try:
        ext = validate_upload(file.filename or "photo.jpg", file.content_type or "", data)
    except IntakeRejected as e:
        raise HTTPException(422, str(e)) from e
    except ScannerUnavailable as e:
        raise HTTPException(503, "try again in a minute") from e
    if ext not in (".pdf", ".png", ".jpg", ".jpeg"):
        raise HTTPException(422, "upload a photo or PDF")
    batch = uuid.uuid4().hex
    key = providers.store_for(get_settings()).put(f"{st.tenant_id}/uploads/{batch}{ext}", data)
    q.enqueue(s, tenant_id=st.tenant_id, type="submission.process", bot="document_processing",
              payload={"document_key": key, "ext": ext, "assignment_id": a.id, "student_id": st.id, "batch_id": batch,
                       "source": "photo"}, idempotency_key=f"upload:{batch}", student_id=st.id)
    return {"status": "processing"}


@router.get("/student/results")
def student_results(sub: PortalSubject = Depends(student_portal), s: Session = Depends(get_session)) -> list[dict]:
    return _released(s, sub.student)


@router.get("/student/results/{submission_id}")
def student_result(submission_id: str, sub: PortalSubject = Depends(student_portal), s: Session = Depends(get_session)) -> dict:
    x = s.get(Submission, submission_id)
    if x is None or x.student_id != sub.student.id or x.status != "released":
        raise HTTPException(404, "result not found")
    a = s.get(Assignment, x.assignment_id)
    rows = s.execute(select(StudentAnswer, Question).join(Question, Question.id == StudentAnswer.question_id)
                     .where(StudentAnswer.submission_id == x.id).order_by(Question.number)).all()
    return {"assignment": a.title, "score": x.approved_score, "out_of": a.total_points,
            "answers": [{"number": q_.number, "prompt": q_.prompt, "your_answer": ans.response, "points": ans.approved_points,
                         "out_of": q_.points, "feedback": ans.feedback_approved,
                         "explanation": q_.explanation if ans.approved_points is not None and ans.approved_points < q_.points else None}
                        for ans, q_ in rows]}


# ---------------------------------------------------------------------------------------------- tutor
class TutorStart(BaseModel):
    question_id: str | None = None
    topic: str | None = Field(default=None, max_length=80)


@router.post("/student/tutor/sessions", status_code=201)
def tutor_start(body: TutorStart, sub: PortalSubject = Depends(student_portal), s: Session = Depends(get_session)) -> dict:
    st = sub.student
    g = tutoring.gate(s, st)
    if not g.allowed:
        raise HTTPException(409, tutoring.REFUSALS[g.reason])
    rooms = _rooms(s, st)
    if not rooms:
        raise HTTPException(409, "you are not in a class yet")
    room_id = rooms[0].id
    if body.question_id:
        question = s.get(Question, body.question_id)
        a = s.get(Assignment, question.assignment_id) if question else None
        if a is None or a.graded or a.id not in {x.id for x in _visible_assignments(s, st)}:
            raise HTTPException(403, "the tutor helps with practice questions only")
        room_id = a.classroom_id
    elif not body.topic:
        raise HTTPException(422, "choose a practice question or a topic")
    ts = TutorSession(tenant_id=st.tenant_id, student_id=st.id, classroom_id=room_id, topic=body.topic, question_id=body.question_id)
    s.add(ts)
    s.flush()
    return {"session_id": ts.id}


class TutorIn(BaseModel):
    content: str = Field(min_length=1, max_length=1500)
    hint_level: int | None = Field(default=None, ge=1, le=3)


@router.post("/student/tutor/sessions/{session_id}/messages", status_code=202)
def tutor_message(session_id: str, body: TutorIn, sub: PortalSubject = Depends(student_portal), s: Session = Depends(get_session)) -> dict:
    ts = s.get(TutorSession, session_id)
    if ts is None or ts.student_id != sub.student.id:
        raise HTTPException(404, "session not found")
    m = TutorMessage(tenant_id=ts.tenant_id, session_id=ts.id, role="student", content=body.content)
    s.add(m)
    s.flush()
    q.enqueue(s, tenant_id=ts.tenant_id, type="tutor.reply", bot="tutoring",
              payload={"session_id": ts.id, "message_id": m.id, "hint_level": body.hint_level},
              idempotency_key=f"tutor:{m.id}", student_id=ts.student_id, priority=2)
    return {"message_id": m.id}


@router.get("/student/tutor/sessions/{session_id}")
def tutor_session(session_id: str, sub: PortalSubject = Depends(student_portal), s: Session = Depends(get_session)) -> dict:
    ts = s.get(TutorSession, session_id)
    if ts is None or ts.student_id != sub.student.id:
        raise HTTPException(404, "session not found")
    msgs = s.scalars(select(TutorMessage).where(TutorMessage.session_id == ts.id).order_by(TutorMessage.created_at))
    return {"topic": ts.topic, "question_id": ts.question_id,
            "messages": [{"role": m.role, "content": m.content, "hint_level": m.hint_level, "at": m.created_at} for m in msgs],
            "note": "Your teacher can read tutoring conversations."}


@router.post("/student/check")
def practice_check(body: dict, sub: PortalSubject = Depends(student_portal)) -> dict:
    """Check whether two math expressions are equivalent (practice scratchpad). No grading, nothing stored."""
    a, b = str(body.get("a", ""))[:200], str(body.get("b", ""))[:200]
    try:
        return {"equivalent": mathcheck.equivalent(mathcheck.parse(a), mathcheck.parse(b))}
    except mathcheck.MathParseError:
        return {"equivalent": None, "note": "could not read one of the expressions"}


# ============================================================================================ parent
@router.get("/parent/me")
def parent_me(sub: PortalSubject = Depends(guardian_portal), s: Session = Depends(get_session)) -> dict:
    g = sub.guardian
    st = s.get(Student, g.student_id)
    t = s.get(Tenant, st.tenant_id)
    return {"guardian": g.name, "locale": g.locale, "student_first_name": st.first_name, "school": t.branding.get("display_name", t.name),
            "branding": t.branding, "results": _released(s, st),
            "milestones": [{"subject": m.subject, "sent_at": m.sent_at} for m in s.scalars(
                select(Message).where(Message.guardian_id == g.id, Message.purpose == "milestone", Message.status == "sent"))]}


@router.get("/parent/reports")
def parent_reports(sub: PortalSubject = Depends(guardian_portal), s: Session = Depends(get_session)) -> list[dict]:
    from eduflow.services import reports as reports_svc

    g = sub.guardian
    st = s.get(Student, g.student_id)
    out = []
    for r in s.scalars(select(Report).where(Report.student_id == st.id, Report.status == "released").order_by(Report.created_at.desc())):
        room = s.get(Classroom, r.classroom_id)
        subject, body = reports_svc.render(r, st, room, g.locale)
        out.append({"id": r.id, "kind": r.kind, "period": r.period, "subject": subject, "body": body})
    return out


@router.get("/parent/messages")
def parent_messages(sub: PortalSubject = Depends(guardian_portal), s: Session = Depends(get_session)) -> list[dict]:
    return [{"subject": m.subject, "body": m.body, "sent_at": m.sent_at} for m in s.scalars(
        select(Message).where(Message.guardian_id == sub.guardian.id, Message.status == "sent").order_by(Message.sent_at.desc()))]


class ParentConsentIn(BaseModel):
    kind: str = Field(pattern="^(parental_consent|ai_tutoring)$")
    granted: bool


@router.post("/parent/consent", status_code=201)
def parent_consent(body: ParentConsentIn, sub: PortalSubject = Depends(guardian_portal), s: Session = Depends(get_session)) -> dict:
    g: Guardian = sub.guardian
    c = Consent(tenant_id=g.tenant_id, student_id=g.student_id, kind=body.kind, granted=body.granted, given_by=g.email,
                method="parent_portal")
    s.add(c)
    audit.record(s, g.tenant_id, sub.actor, "consent.recorded", "student", g.student_id, kind=body.kind, granted=body.granted)
    return {"kind": body.kind, "granted": body.granted}


@router.get("/parent/consent")
def parent_consent_status(sub: PortalSubject = Depends(guardian_portal), s: Session = Depends(get_session)) -> dict:
    out = {}
    for c in s.scalars(select(Consent).where(Consent.student_id == sub.guardian.student_id).order_by(Consent.created_at)):
        out[c.kind] = {"granted": c.granted, "at": c.created_at, "by": "you" if c.given_by == sub.guardian.email else "school"}
    return out
