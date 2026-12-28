"""Student privacy controls (section 09B): authorization before processing, access (export), deletion and
retention after a contract ends.

* **Authorization.** Work from a student under 13 is processed only when the school has recorded its COPPA
  authorization for educational use (DataAgreement ``coppa_school_authorization``) or a parent consented.
  Organizations that are schools also need a data-processing agreement (FERPA school-official terms).
* **Access.** ``export_student`` returns everything held about a student (for a parent's or school's request).
* **Deletion.** ``delete_student`` removes the student's work, grades, evidence, files, tutoring and messages, and
  keeps a tombstone with no identity so audit counts stay consistent.
* **Retention.** After ``contract_ends_on`` plus the grace period, every student record of the organization is
  deleted by the monitoring agent.
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from eduflow import audit
from eduflow.auth import revoke_links
from eduflow.models import (
    Consent,
    DataAgreement,
    Enrollment,
    GradeOverride,
    Guardian,
    LearningEvidence,
    LearningGap,
    MasterySnapshot,
    Message,
    Notification,
    Report,
    Student,
    StudentAnswer,
    Submission,
    Tenant,
    TutorMessage,
    TutorSession,
    utcnow,
)


def processing_allowed(session: Session, student: Student) -> tuple[bool, str]:
    tenant = session.get(Tenant, student.tenant_id)
    kinds = set(session.scalars(select(DataAgreement.kind).where(DataAgreement.tenant_id == student.tenant_id)))
    if tenant.kind in ("school", "district") and "dpa" not in kinds and tenant.parent_id is None:
        return False, "the school's data-processing agreement is not recorded"
    if tenant.parent_id is not None and "dpa" not in kinds:
        parent_kinds = set(session.scalars(select(DataAgreement.kind).where(DataAgreement.tenant_id == tenant.parent_id)))
        if "dpa" not in parent_kinds and "district_contract" not in parent_kinds:
            return False, "no data-processing agreement for this school or its district"
    if student.under_13:
        authorized = "coppa_school_authorization" in kinds or (tenant.parent_id is not None and session.scalar(
            select(DataAgreement.id).where(DataAgreement.tenant_id == tenant.parent_id, DataAgreement.kind == "coppa_school_authorization")))
        consent = session.scalar(select(Consent).where(Consent.student_id == student.id, Consent.kind.in_(["parental_consent",
                                                                                                          "school_authorization"]))
                                 .order_by(Consent.created_at.desc()).limit(1))
        if not authorized and not (consent and consent.granted):
            return False, "a student under 13 needs the school's authorization or a parent's consent (COPPA)"
    return True, "ok"


def export_student(session: Session, student: Student) -> dict:
    def rows(model, *where):
        return [{c.name: getattr(r, c.name) for c in model.__table__.columns}
                for r in session.scalars(select(model).where(*where))]

    subs = [s.id for s in session.scalars(select(Submission).where(Submission.student_id == student.id))]
    sessions = [t.id for t in session.scalars(select(TutorSession).where(TutorSession.student_id == student.id))]
    return {"student": {c.name: getattr(student, c.name) for c in Student.__table__.columns},
            "guardians": rows(Guardian, Guardian.student_id == student.id),
            "consents": rows(Consent, Consent.student_id == student.id),
            "enrollments": rows(Enrollment, Enrollment.student_id == student.id),
            "submissions": rows(Submission, Submission.student_id == student.id),
            "answers": rows(StudentAnswer, StudentAnswer.submission_id.in_(subs or [""])),
            "learning_evidence": rows(LearningEvidence, LearningEvidence.student_id == student.id),
            "learning_gaps": rows(LearningGap, LearningGap.student_id == student.id),
            "reports": rows(Report, Report.student_id == student.id),
            "tutoring": rows(TutorMessage, TutorMessage.session_id.in_(sessions or [""])),
            "messages": rows(Message, Message.student_id == student.id)}


def delete_student(session: Session, student: Student, store, actor: str, reason: str) -> dict:
    subs = list(session.scalars(select(Submission).where(Submission.student_id == student.id)))
    sub_ids = [s.id for s in subs]
    answer_ids = list(session.scalars(select(StudentAnswer.id).where(StudentAnswer.submission_id.in_(sub_ids or [""]))))
    keys = [k for s in subs for k in ([s.document_key] if s.document_key else []) + list(s.page_keys or [])]
    keys += [k for k in session.scalars(select(StudentAnswer.crop_key).where(StudentAnswer.id.in_(answer_ids or [""]))) if k]
    for k in set(keys):
        try:
            store.delete(k)
        except Exception:  # noqa: BLE001, S110 - a missing file must not block deletion
            pass
    sessions = list(session.scalars(select(TutorSession.id).where(TutorSession.student_id == student.id)))
    counts = {}
    for model, cond in ((LearningEvidence, LearningEvidence.student_id == student.id),
                        (GradeOverride, GradeOverride.answer_id.in_(answer_ids or [""])),
                        (StudentAnswer, StudentAnswer.id.in_(answer_ids or [""])),
                        (TutorMessage, TutorMessage.session_id.in_(sessions or [""])),
                        (TutorSession, TutorSession.student_id == student.id),
                        (LearningGap, LearningGap.student_id == student.id),
                        (MasterySnapshot, MasterySnapshot.student_id == student.id),
                        (Report, Report.student_id == student.id),
                        (Message, Message.student_id == student.id),
                        (Notification, Notification.student_id == student.id),
                        (Consent, Consent.student_id == student.id),
                        (Guardian, Guardian.student_id == student.id),
                        (Enrollment, Enrollment.student_id == student.id)):
        counts[model.__tablename__] = session.execute(delete(model).where(cond)).rowcount
    for s in subs:
        s.document_key, s.page_keys, s.extraction = None, [], {}
    counts["submissions_detached"] = len(subs)
    session.execute(delete(Submission).where(Submission.id.in_(sub_ids or [""])))
    revoke_links(session, "student", student.id)
    student.first_name, student.last_name, student.external_id, student.lms_user_id = "Deleted", "Student", None, None
    student.accommodations, student.deleted_at = {}, utcnow()
    audit.record(session, student.tenant_id, actor, "student.deleted", "student", student.id, reason=reason, counts=counts)
    return counts
