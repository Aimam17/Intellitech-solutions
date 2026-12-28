"""Data model. Every row carries tenant_id (the organization: a teacher's own account, a tutoring center, a school
or a district), so each organization's student data stays isolated.

Design rules the schema makes visible:
- Grades exist twice: what the platform proposed (with method, confidence and evidence) and what the teacher
  approved. Only approved grades are released to students, parents or an LMS. Overrides keep their history.
- Mastery is an estimate from recent evidence (LearningEvidence within a window), never a stored label on the
  student. There is no "at risk", ability or behaviour field.
- Consent and school authorization are records with who, when and how (COPPA, FERPA).
- Student names never go to a model: prompts carry ids and answer text only.
"""

from __future__ import annotations

import enum
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from eduflow.db import Base

EMBEDDING_DIM = 1024

try:  # registers the "vector" type for reflection, so migration checks recognize pgvector columns
    import pgvector.sqlalchemy  # noqa: F401
except ImportError:  # SQLite-only installs (tests, local development) do not need it
    pass


class EmbeddingVector(TypeDecorator):
    """pgvector ``vector(1024)`` on PostgreSQL; JSON elsewhere (SQLite in tests and local development)."""

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            from pgvector.sqlalchemy import Vector

            return dialect.type_descriptor(Vector(EMBEDDING_DIM))
        return dialect.type_descriptor(JSON())

    def process_result_value(self, value, dialect):
        return None if value is None else [float(x) for x in value]


def _id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ---------------------------------------------------------------------------------------------- platform
class JobStatus(str, enum.Enum):
    pending = "pending"
    running = "running"
    waiting_approval = "waiting_approval"
    succeeded = "succeeded"
    failed = "failed"
    dead = "dead"


class ApprovalStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class Tenant(Base):
    """An organization. Teachers on Free / Teacher Pro / Premium have their own; schools may belong to a district."""

    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    kind: Mapped[str] = mapped_column(String(20), default="individual")  # individual, tutoring_center, school, district
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("tenants.id"))  # a school's district
    plan: Mapped[str] = mapped_column(String(30), default="free")
    subscription_status: Mapped[str] = mapped_column(String(30), default="active")
    stripe_customer_id: Mapped[str | None] = mapped_column(String(80))
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(80))
    branding: Mapped[dict] = mapped_column(JSON, default=dict)  # white label: display name, colors, logo
    settings: Mapped[dict] = mapped_column(JSON, default=dict)  # thresholds, locale, frameworks, pilot baselines
    contract_ends_on: Mapped[date | None] = mapped_column(Date)  # student data is deleted after this (+ grace)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Membership(Base):
    """Staff access. Teachers see only the classrooms they teach (ClassroomTeacher); school admins see the school."""

    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_membership"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    name: Mapped[str | None] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20), default="teacher")  # teacher, school_admin, owner, district_admin
    created_by: Mapped[str] = mapped_column(String(320))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AgentControl(Base):
    __tablename__ = "agent_controls"
    __table_args__ = (UniqueConstraint("tenant_id", "agent", name="uq_agent_control"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    agent: Mapped[str] = mapped_column(String(40))
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    monthly_budget_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    reason: Mapped[str | None] = mapped_column(String(300))
    updated_by: Mapped[str] = mapped_column(String(320))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key", name="uq_job_idem"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    type: Mapped[str] = mapped_column(String(80), index=True)
    bot: Mapped[str] = mapped_column(String(40), index=True)
    status: Mapped[JobStatus] = mapped_column(Enum(JobStatus), default=JobStatus.pending, index=True)
    priority: Mapped[int] = mapped_column(Integer, default=5)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict | None] = mapped_column(JSON)
    idempotency_key: Mapped[str] = mapped_column(String(200))
    correlation_id: Mapped[str | None] = mapped_column(String(32), index=True)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("jobs.id"))
    student_id: Mapped[str | None] = mapped_column(ForeignKey("students.id"))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_run_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    locked_by: Mapped[str | None] = mapped_column(String(120))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Approval(Base):
    """Something a teacher must approve before it reaches a student, parent or LMS (messages, reports,
    generated assessments, grade release)."""

    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("jobs.id"))
    classroom_id: Mapped[str | None] = mapped_column(ForeignKey("classrooms.id"), index=True)
    action: Mapped[str] = mapped_column(String(80))
    dedupe_key: Mapped[str | None] = mapped_column(String(200), index=True)
    summary: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[ApprovalStatus] = mapped_column(Enum(ApprovalStatus), default=ApprovalStatus.pending)
    requested_by: Mapped[str] = mapped_column(String(80))
    required_role: Mapped[str] = mapped_column(String(40), default="teacher")
    decided_by: Mapped[str | None] = mapped_column(String(320))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditEvent(Base):
    """Append-only: who did what, with references. No answer text, names or contact details."""

    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    actor: Mapped[str] = mapped_column(String(320))
    action: Mapped[str] = mapped_column(String(120))
    entity_type: Mapped[str | None] = mapped_column(String(60))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    correlation_id: Mapped[str | None] = mapped_column(String(32))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class LlmUsage(Base):
    __tablename__ = "llm_usage"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    bot: Mapped[str] = mapped_column(String(40))
    purpose: Mapped[str] = mapped_column(String(80))
    model: Mapped[str] = mapped_column(String(80))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 5), default=Decimal(0))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class PortalToken(Base):
    """Access links for students and parents (printed login cards or emailed links). Only a hash is stored."""

    __tablename__ = "portal_tokens"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    subject_type: Mapped[str] = mapped_column(String(20))  # student, guardian
    subject_id: Mapped[str] = mapped_column(String(32), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Incident(Base):
    """Security or privacy incident record (incident response)."""

    __tablename__ = "incidents"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("tenants.id"), index=True)
    severity: Mapped[str] = mapped_column(String(10))  # low, medium, high, critical
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open, contained, resolved
    students_affected: Mapped[int | None] = mapped_column(Integer)
    notified_schools_at: Mapped[datetime | None] = mapped_column(DateTime)
    reported_by: Mapped[str] = mapped_column(String(320))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class BillingEvent(Base):
    __tablename__ = "billing_events"
    id: Mapped[str] = mapped_column(String(120), primary_key=True)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("tenants.id"))
    type: Mapped[str] = mapped_column(String(80))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PageUsage(Base):
    """Processed pages per organization per month (plan limits: 30 / 500 / 1,500)."""

    __tablename__ = "page_usage"
    __table_args__ = (UniqueConstraint("tenant_id", "submission_id", name="uq_page_usage"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    submission_id: Mapped[str] = mapped_column(String(32))
    period: Mapped[str] = mapped_column(String(7), index=True)
    pages: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Feedback(Base):
    """Teacher satisfaction (1-5) for pilot acceptance."""

    __tablename__ = "feedback"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(String(320))
    score: Mapped[int] = mapped_column(Integer)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- identity
class DataAgreement(Base):
    """A school or district agreement: data-processing agreement (FERPA school-official terms), the school's COPPA
    authorization for educational use, or a district contract."""

    __tablename__ = "data_agreements"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # dpa, coppa_school_authorization, district_contract
    counterparty: Mapped[str] = mapped_column(String(200))
    signed_by: Mapped[str] = mapped_column(String(200))
    signed_on: Mapped[date] = mapped_column(Date)
    expires_on: Mapped[date | None] = mapped_column(Date)
    reference: Mapped[str | None] = mapped_column(String(120))
    recorded_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Classroom(Base):
    __tablename__ = "classrooms"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(40), default="math")
    grade_level: Mapped[int] = mapped_column(Integer)
    term: Mapped[str | None] = mapped_column(String(40))
    framework: Mapped[str] = mapped_column(String(30), default="common_core")  # common_core, fl_best, other
    lms_provider: Mapped[str | None] = mapped_column(String(30))  # google_classroom, canvas, microsoft, clever, classlink
    lms_course_id: Mapped[str | None] = mapped_column(String(120))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ClassroomTeacher(Base):
    __tablename__ = "classroom_teachers"
    __table_args__ = (UniqueConstraint("classroom_id", "email", name="uq_classroom_teacher"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    classroom_id: Mapped[str] = mapped_column(ForeignKey("classrooms.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Student(Base):
    __tablename__ = "students"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    first_name: Mapped[str] = mapped_column(String(120))
    last_name: Mapped[str] = mapped_column(String(120))
    external_id: Mapped[str | None] = mapped_column(String(80), index=True)  # SIS / LMS id
    grade_level: Mapped[int | None] = mapped_column(Integer)
    under_13: Mapped[bool] = mapped_column(Boolean, default=True)  # set by the school; COPPA rules apply
    accommodations: Mapped[dict] = mapped_column(JSON, default=dict)  # extended_time (x), read_aloud, large_print
    target_grade: Mapped[float | None] = mapped_column(Float)  # set by the teacher (percent)
    locale: Mapped[str] = mapped_column(String(10), default="en")
    lms_user_id: Mapped[str | None] = mapped_column(String(120))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def display_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class Enrollment(Base):
    __tablename__ = "enrollments"
    __table_args__ = (UniqueConstraint("classroom_id", "student_id", name="uq_enrollment"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    classroom_id: Mapped[str] = mapped_column(ForeignKey("classrooms.id"), index=True)
    student_id: Mapped[str] = mapped_column(ForeignKey("students.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Guardian(Base):
    __tablename__ = "guardians"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    student_id: Mapped[str] = mapped_column(ForeignKey("students.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(320))
    relationship: Mapped[str] = mapped_column(String(40), default="parent")
    locale: Mapped[str] = mapped_column(String(10), default="en")
    receives_reports: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Consent(Base):
    """Per-student authorization with provenance. Kinds: school_authorization (the school consents for
    educational use under COPPA), parental_consent, ai_tutoring, lms_sync."""

    __tablename__ = "consents"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    student_id: Mapped[str] = mapped_column(ForeignKey("students.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    granted: Mapped[bool] = mapped_column(Boolean)
    given_by: Mapped[str] = mapped_column(String(320))  # school official, parent email
    method: Mapped[str] = mapped_column(String(40))  # school_agreement, signed_form, parent_portal
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- curriculum
class Standard(Base):
    """A curriculum standard (Common Core, Florida B.E.S.T. or an organization's own)."""

    __tablename__ = "standards"
    __table_args__ = (UniqueConstraint("framework", "code", "tenant_id", name="uq_standard"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("tenants.id"), index=True)  # None: shared framework
    framework: Mapped[str] = mapped_column(String(30))
    code: Mapped[str] = mapped_column(String(60))
    subject: Mapped[str] = mapped_column(String(40))
    grade_level: Mapped[int] = mapped_column(Integer)
    topic: Mapped[str] = mapped_column(String(80))
    description: Mapped[str] = mapped_column(Text)


class CurriculumDocument(Base):
    """Licensed or teacher-approved content: lesson plans, standards, question banks, rubrics, prior assessments."""

    __tablename__ = "curriculum_documents"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    classroom_id: Mapped[str | None] = mapped_column(ForeignKey("classrooms.id"))  # None: organization-wide
    title: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(30))  # lesson_plan, standards, question_bank, rubric, prior_assessment
    subject: Mapped[str] = mapped_column(String(40))
    grade_level: Mapped[int | None] = mapped_column(Integer)
    license: Mapped[str] = mapped_column(String(200))  # "teacher-approved", or the licence name
    approved_by: Mapped[str] = mapped_column(String(320))
    storage_key: Mapped[str | None] = mapped_column(String(400))
    status: Mapped[str] = mapped_column(String(20), default="processing")  # processing, ready, rejected
    standard_codes: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CurriculumChunk(Base):
    __tablename__ = "curriculum_chunks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("curriculum_documents.id"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    standard_codes: Mapped[list] = mapped_column(JSON, default=list)
    topics: Mapped[list] = mapped_column(JSON, default=list)
    model: Mapped[str | None] = mapped_column(String(60))
    embedding: Mapped[list | None] = mapped_column(EmbeddingVector())


class Rubric(Base):
    __tablename__ = "rubrics"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    # [{"id", "description", "points", "levels": [{"points", "descriptor"}]}]
    criteria: Mapped[list] = mapped_column(JSON, default=list)
    approved_by: Mapped[str | None] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Assignment(Base):
    __tablename__ = "assignments"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    classroom_id: Mapped[str] = mapped_column(ForeignKey("classrooms.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(20), default="homework")  # test, quiz, homework, practice
    graded: Mapped[bool] = mapped_column(Boolean, default=True)  # graded work: AI tutoring is restricted while open
    mode: Mapped[str] = mapped_column(String(20), default="paper")  # paper (scans/photos) or digital
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, published, closed
    source: Mapped[str] = mapped_column(String(20), default="teacher")  # teacher, generated, lms
    opens_at: Mapped[datetime | None] = mapped_column(DateTime)
    due_at: Mapped[datetime | None] = mapped_column(DateTime)
    total_points: Mapped[float] = mapped_column(Float, default=0)
    assigned_student_ids: Mapped[list] = mapped_column(JSON, default=list)  # empty: the whole class
    lms_coursework_id: Mapped[str | None] = mapped_column(String(120))
    baseline_minutes: Mapped[float | None] = mapped_column(Float)  # the teacher's usual manual grading time (pilot)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Question(Base):
    __tablename__ = "questions"
    __table_args__ = (UniqueConstraint("assignment_id", "number", name="uq_question_number"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    assignment_id: Mapped[str] = mapped_column(ForeignKey("assignments.id"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))  # mc, tf, fill, math, short, essay, diagram, code
    prompt: Mapped[str] = mapped_column(Text)
    options: Mapped[list] = mapped_column(JSON, default=list)  # mc: ["A text", ...]
    points: Mapped[float] = mapped_column(Float, default=1)
    # {"answer": ..., "alternates": [...], "tolerance": 0.01, "form": "simplified", "partial": {...}}
    answer_key: Mapped[dict] = mapped_column(JSON, default=dict)
    rubric_id: Mapped[str | None] = mapped_column(ForeignKey("rubrics.id"))
    tests: Mapped[list] = mapped_column(JSON, default=list)  # code: [{"call", "expected"}] or unit-test source
    topics: Mapped[list] = mapped_column(JSON, default=list)
    standard_codes: Mapped[list] = mapped_column(JSON, default=list)
    difficulty: Mapped[str | None] = mapped_column(String(20))
    explanation: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------------------------------------- submissions & scoring
class Submission(Base):
    __tablename__ = "submissions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    assignment_id: Mapped[str] = mapped_column(ForeignKey("assignments.id"), index=True)
    student_id: Mapped[str | None] = mapped_column(ForeignKey("students.id"), index=True)
    batch_id: Mapped[str | None] = mapped_column(String(32), index=True)  # one scanned stack of papers
    source: Mapped[str] = mapped_column(String(20))  # answer_sheet, scan, photo, digital, lms
    status: Mapped[str] = mapped_column(String(20), default="received")
    # received, processing, needs_match, unreadable, proposed, in_review, approved, released, failed
    document_key: Mapped[str | None] = mapped_column(String(400))
    page_keys: Mapped[list] = mapped_column(JSON, default=list)
    pages: Mapped[int] = mapped_column(Integer, default=0)
    extraction: Mapped[dict] = mapped_column(JSON, default=dict)  # method, confidence, warnings
    match_method: Mapped[str | None] = mapped_column(String(30))  # qr, roster_name, teacher, portal
    submitted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    late: Mapped[bool] = mapped_column(Boolean, default=False)
    proposed_score: Mapped[float | None] = mapped_column(Float)
    approved_score: Mapped[float | None] = mapped_column(Float)
    approved_by: Mapped[str | None] = mapped_column(String(320))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    released_at: Mapped[datetime | None] = mapped_column(DateTime)
    review_seconds: Mapped[float] = mapped_column(Float, default=0)  # teacher time spent reviewing (time savings)
    lms_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class StudentAnswer(Base):
    __tablename__ = "student_answers"
    __table_args__ = (UniqueConstraint("submission_id", "question_id", name="uq_answer"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    submission_id: Mapped[str] = mapped_column(ForeignKey("submissions.id"), index=True)
    question_id: Mapped[str] = mapped_column(ForeignKey("questions.id"), index=True)
    response: Mapped[str | None] = mapped_column(Text)
    extracted_response: Mapped[str | None] = mapped_column(Text)  # as read; differs from response if a teacher corrected it
    extraction_confidence: Mapped[float] = mapped_column(Float, default=1.0)
    crop_key: Mapped[str | None] = mapped_column(String(400))  # image of the answer box, for the teacher
    # Proposal (deterministic service or AI draft)
    method: Mapped[str | None] = mapped_column(String(20))  # exact, alternates, sympy, tests, omr, rubric_ai, multimodal
    proposed_points: Mapped[float | None] = mapped_column(Float)
    confidence: Mapped[float | None] = mapped_column(Float)
    rationale: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[list] = mapped_column(JSON, default=list)  # quotes from the answer for each rubric criterion
    error_tags: Mapped[list] = mapped_column(JSON, default=list)  # sign_error, fraction_arithmetic, ...
    feedback_proposed: Mapped[str | None] = mapped_column(Text)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    review_reasons: Mapped[list] = mapped_column(JSON, default=list)
    # Decision (teacher)
    approved_points: Mapped[float | None] = mapped_column(Float)
    feedback_approved: Mapped[str | None] = mapped_column(Text)
    overridden: Mapped[bool] = mapped_column(Boolean, default=False)
    approved_by: Mapped[str | None] = mapped_column(String(320))


class GradeOverride(Base):
    __tablename__ = "grade_overrides"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    answer_id: Mapped[str] = mapped_column(ForeignKey("student_answers.id"), index=True)
    from_points: Mapped[float | None] = mapped_column(Float)
    to_points: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(Text)
    by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- learning
class LearningEvidence(Base):
    """One approved, graded item tagged with a topic: the only input to mastery estimates."""

    __tablename__ = "learning_evidence"
    __table_args__ = (UniqueConstraint("answer_id", "topic", name="uq_evidence"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    student_id: Mapped[str] = mapped_column(ForeignKey("students.id"), index=True)
    classroom_id: Mapped[str] = mapped_column(ForeignKey("classrooms.id"), index=True)
    assignment_id: Mapped[str] = mapped_column(ForeignKey("assignments.id"))
    answer_id: Mapped[str] = mapped_column(ForeignKey("student_answers.id"))
    topic: Mapped[str] = mapped_column(String(80), index=True)
    standard_code: Mapped[str | None] = mapped_column(String(60))
    earned: Mapped[float] = mapped_column(Float)
    possible: Mapped[float] = mapped_column(Float)
    error_tags: Mapped[list] = mapped_column(JSON, default=list)
    observed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class MasterySnapshot(Base):
    """Weekly snapshot of each student's topic estimates (history for trends; recomputed from evidence)."""

    __tablename__ = "mastery_snapshots"
    __table_args__ = (UniqueConstraint("student_id", "topic", "week", name="uq_mastery_snapshot"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    student_id: Mapped[str] = mapped_column(ForeignKey("students.id"), index=True)
    topic: Mapped[str] = mapped_column(String(80))
    week: Mapped[str] = mapped_column(String(10))  # ISO week, e.g. 2026-W52
    estimate: Mapped[float] = mapped_column(Float)
    evidence_count: Mapped[int] = mapped_column(Integer)


class LearningGap(Base):
    """A topic where recent evidence shows difficulty. Visible to the teacher; closes when new evidence improves.
    It is a prompt for instruction, not a label: it is never shown to other students or used for discipline."""

    __tablename__ = "learning_gaps"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    student_id: Mapped[str] = mapped_column(ForeignKey("students.id"), index=True)
    classroom_id: Mapped[str] = mapped_column(ForeignKey("classrooms.id"), index=True)
    topic: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(20), default="open")  # open, practicing, closed
    estimate: Mapped[float] = mapped_column(Float)
    recurring_errors: Mapped[list] = mapped_column(JSON, default=list)
    detected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)


class GenerationRequest(Base):
    """Assessment builder: the teacher's controls, the drafted questions, validation and the teacher's verdicts."""

    __tablename__ = "generation_requests"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    classroom_id: Mapped[str] = mapped_column(ForeignKey("classrooms.id"), index=True)
    requested_by: Mapped[str] = mapped_column(String(320))
    spec: Mapped[dict] = mapped_column(JSON)  # subject, grade, topics, difficulty, format, audience, length, outputs
    status: Mapped[str] = mapped_column(String(20), default="drafting")  # drafting, ready, assigned, discarded, failed
    questions: Mapped[list] = mapped_column(JSON, default=list)  # drafts with validation results and verdicts
    sources: Mapped[list] = mapped_column(JSON, default=list)  # curriculum chunks used
    assignment_id: Mapped[str | None] = mapped_column(ForeignKey("assignments.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TutorSession(Base):
    __tablename__ = "tutor_sessions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    student_id: Mapped[str] = mapped_column(ForeignKey("students.id"), index=True)
    classroom_id: Mapped[str] = mapped_column(ForeignKey("classrooms.id"))
    topic: Mapped[str | None] = mapped_column(String(80))
    question_id: Mapped[str | None] = mapped_column(ForeignKey("questions.id"))  # a practice question
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TutorMessage(Base):
    """Every tutoring turn is kept and visible to the teacher (supervised tutoring)."""

    __tablename__ = "tutor_messages"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("tutor_sessions.id"), index=True)
    role: Mapped[str] = mapped_column(String(10))  # student, tutor
    content: Mapped[str] = mapped_column(Text)
    hint_level: Mapped[int | None] = mapped_column(Integer)
    refused: Mapped[str | None] = mapped_column(String(60))  # why the tutor declined (graded work open, unsafe, ...)
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)  # a safety concern for the teacher
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- operations
class Notification(Base):
    """Rule-triggered events (section 04): teacher alerts, approved reminders, milestones, admin alerts."""

    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("tenant_id", "dedupe_key", name="uq_notification"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    rule: Mapped[str] = mapped_column(String(40))
    audience: Mapped[str] = mapped_column(String(20))  # teacher, student, guardian, admin
    classroom_id: Mapped[str | None] = mapped_column(ForeignKey("classrooms.id"), index=True)
    student_id: Mapped[str | None] = mapped_column(ForeignKey("students.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open, proposed, approved, sent, dismissed
    dedupe_key: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("tenant_id", "dedupe_key", name="uq_message"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    audience: Mapped[str] = mapped_column(String(20))  # student, guardian, teacher
    student_id: Mapped[str | None] = mapped_column(ForeignKey("students.id"), index=True)
    guardian_id: Mapped[str | None] = mapped_column(ForeignKey("guardians.id"))
    to_address: Mapped[str | None] = mapped_column(String(320))
    purpose: Mapped[str] = mapped_column(String(40))  # weekly_report, missing_work, parent_message, milestone
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, approved, sent, failed, cancelled
    dedupe_key: Mapped[str] = mapped_column(String(200))
    approved_by: Mapped[str | None] = mapped_column(String(320))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Report(Base):
    """Weekly and semester progress reports. Drafted by the platform, approved by the teacher before release."""

    __tablename__ = "reports"
    __table_args__ = (UniqueConstraint("tenant_id", "student_id", "kind", "period", name="uq_report"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    classroom_id: Mapped[str] = mapped_column(ForeignKey("classrooms.id"), index=True)
    student_id: Mapped[str] = mapped_column(ForeignKey("students.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # weekly, semester
    period: Mapped[str] = mapped_column(String(20))
    content: Mapped[dict] = mapped_column(JSON, default=dict)
    narrative: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, approved, released
    approved_by: Mapped[str | None] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LmsConnection(Base):
    """An organization's link to an LMS or rostering service. Credentials live in Secrets Manager, not here."""

    __tablename__ = "lms_connections"
    __table_args__ = (UniqueConstraint("tenant_id", "provider", name="uq_lms_connection"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    provider: Mapped[str] = mapped_column(String(30))  # google_classroom, canvas, microsoft, clever, classlink
    status: Mapped[str] = mapped_column(String(20), default="connected")
    grade_passback: Mapped[bool] = mapped_column(Boolean, default=True)
    connected_by: Mapped[str] = mapped_column(String(320))
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
