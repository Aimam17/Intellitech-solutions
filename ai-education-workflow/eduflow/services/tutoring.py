"""Supervised AI tutoring (section 01B and 04).

Rules enforced in code, before any model is called:
* **Restricted during graded work:** while a graded test or quiz is open for the student, tutoring is paused; the
  tutor only ever works on practice questions or a topic, never on an assigned graded question.
* **Consent and plan:** a student under 13 needs the school's authorization (or a parent's consent) for AI
  tutoring; the organization's plan must include tutoring and have allowance left this month.
* **Safety:** a message about harm or danger is not tutored. The student is told to reach a trusted adult, and the
  teacher is notified at once. Tutoring is not a counselling service.
* **Supervision:** every turn is stored and visible to the teacher; answers to the current problem are withheld.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from eduflow import plans
from eduflow.models import Assignment, Consent, DataAgreement, Enrollment, Student, Submission, Tenant, TutorMessage, utcnow

_SAFETY = re.compile(
    r"\b(?:kill (?:my|him|her|them)self|kill myself|suicid\w*|hurt (?:my|him|her)self|self[- ]harm|cutting myself|"
    r"want to die|end my life|abus\w*|someone (?:is )?hurting me|not safe at home|bring a (?:gun|weapon))\b", re.I)
SAFETY_REPLY = ("Thank you for telling me. This is important, and a trusted adult should know right away: please talk "
                "to your teacher, school counselor or another adult you trust today. If you are in danger now, call 911. "
                "In the US you can also call or text 988 any time.")


@dataclass
class Gate:
    allowed: bool
    reason: str | None = None


def graded_open(session: Session, student: Student) -> Assignment | None:
    now = utcnow()
    classes = select(Enrollment.classroom_id).where(Enrollment.student_id == student.id)
    for a in session.scalars(select(Assignment).where(Assignment.classroom_id.in_(classes), Assignment.status == "published",
                                                      Assignment.graded.is_(True), Assignment.kind.in_(["test", "quiz"]))):
        if a.assigned_student_ids and student.id not in a.assigned_student_ids:
            continue
        opens = a.opens_at or a.created_at
        if opens <= now and (a.due_at is None or now <= a.due_at):
            done = session.scalar(select(Submission.id).where(Submission.assignment_id == a.id, Submission.student_id == student.id))
            if not done:
                return a
    return None


def has_tutoring_consent(session: Session, student: Student) -> bool:
    def latest(kind):
        c = session.scalar(select(Consent).where(Consent.student_id == student.id, Consent.kind == kind)
                           .order_by(Consent.created_at.desc()).limit(1))
        return c.granted if c else None

    if latest("ai_tutoring") is False:
        return False
    if not student.under_13:
        return True
    school_ok = session.scalar(select(DataAgreement.id).where(DataAgreement.tenant_id == student.tenant_id,
                                                              DataAgreement.kind == "coppa_school_authorization")) is not None
    return bool(latest("ai_tutoring") or latest("parental_consent") or school_ok)


def month_usage(session: Session, tenant_id: str) -> int:
    start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return session.scalar(select(func.count(TutorMessage.id)).where(TutorMessage.tenant_id == tenant_id, TutorMessage.role == "tutor",
                                                                   TutorMessage.created_at >= start, TutorMessage.refused.is_(None))) or 0


def gate(session: Session, student: Student) -> Gate:
    tenant = session.get(Tenant, student.tenant_id)
    allowance = plans.tutoring_allowance(tenant, session)
    if allowance == 0:
        return Gate(False, "not_in_plan")
    if not has_tutoring_consent(session, student):
        return Gate(False, "consent_needed")
    if graded_open(session, student) is not None:
        return Gate(False, "graded_assessment_open")
    if allowance is not None and month_usage(session, student.tenant_id) >= allowance:
        return Gate(False, "monthly_allowance_used")
    return Gate(True)


def is_safety_concern(text: str) -> bool:
    return bool(_SAFETY.search(text or ""))


REFUSALS = {
    "not_in_plan": "Tutoring is not part of your class's plan.",
    "consent_needed": "Tutoring needs permission from your school or a parent first. Ask your teacher.",
    "graded_assessment_open": "Tutoring is paused while you have a graded test or quiz open. Good luck!",
    "monthly_allowance_used": "Your class has used this month's tutoring. Ask your teacher for help.",
    "safety": SAFETY_REPLY,
}
