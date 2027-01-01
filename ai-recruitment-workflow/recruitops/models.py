"""Data model. Every row carries tenant_id (the agency), so each agency's data stays isolated.

Design rules the schema enforces or makes visible:
- No score, rank or fit field exists for candidates. AI output is stored as per-requirement evidence with quotes
  (EvidenceReport) and a person makes every decision (Application.stage changes are attributed to a user).
- Voluntary demographic self-identification lives in its own table (DemographicResponse). It is used only for
  bias monitoring and audits and is never passed to a model or shown on review screens.
- Clearance is stored either as the candidate's own statement or as a human-verified status, never inferred.
- Every candidate record names where it came from (CandidateSource) and, for purchased data, the licence.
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
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from recruitops.db import Base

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
    failed = "failed"  # will retry
    dead = "dead"  # gave up; needs a person


class ApprovalStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class Tenant(Base):
    """A recruitment agency (the founder's own agency is the first tenant; SaaS customers are others)."""

    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    plan: Mapped[str] = mapped_column(String(30), default="internal")  # starter, growth, scale; internal, managed
    subscription_status: Mapped[str] = mapped_column(String(30), default="active")
    stripe_customer_id: Mapped[str | None] = mapped_column(String(80))
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(80))
    # White-label: display name, sender name, primary colour, logo URL, support email, portal footer.
    branding: Mapped[dict] = mapped_column(JSON, default=dict)
    # Published AI-use statement shown in notices and on the candidate portal (versioned in compliance.py).
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    # Set by the platform operator only (recruitops/plans.py): add-on products and per-use prices.
    addons: Mapped[list] = mapped_column(JSON, default=list)  # e.g. ["govtalent"]
    unit_prices: Mapped[dict] = mapped_column(JSON, default=dict)  # {"talentverify": "75", "talentassess": "99"}
    # Self-serve sign-up (recruitops/saas.py): who asked, terms accepted, email verified, platform approval.
    signup: Mapped[dict] = mapped_column(JSON, default=dict)
    # Onboarding form: legal name, address, billing and sender email, recruiting types, hiring states.
    profile: Mapped[dict] = mapped_column(JSON, default=dict)
    onboarded_at: Mapped[datetime | None] = mapped_column(DateTime)
    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime)
    # A trial agency works with test data only (candidate emails on example.com, example.org or .test).
    sandbox: Mapped[bool] = mapped_column(Boolean, default=False)
    # A downgrade waits for the end of the billing month.
    pending_plan: Mapped[str | None] = mapped_column(String(30))
    pending_plan_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Inquiry(Base):
    """An employer inquiry from the public site. Phase 5 turns these into the sales inbox (owner, stage, follow-up,
    deal value); ``version`` guards edits (If-Match)."""

    __tablename__ = "inquiries"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="employer")
    full_name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(254))
    phone: Mapped[str | None] = mapped_column(String(40))
    company: Mapped[str | None] = mapped_column(String(200))
    message: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(40), default="website")
    stage: Mapped[str] = mapped_column(String(30), default="new")
    owner: Mapped[str | None] = mapped_column(String(254))
    follow_up_at: Mapped[datetime | None] = mapped_column(DateTime)
    value_cents: Mapped[int | None] = mapped_column(Integer)
    employer_id: Mapped[str | None] = mapped_column(ForeignKey("employers.id"))
    notes: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Supplier(Base):
    """A contractor's own company (or the contractor as a sole trader): who the agency pays for approved hours."""

    __tablename__ = "suppliers"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    company: Mapped[str] = mapped_column(String(200))
    contact_name: Mapped[str] = mapped_column(String(120))
    contact_email: Mapped[str] = mapped_column(String(254))
    # {"w9": {...}, "insurance": {...}}: filename, storage key, sha256, scan status, uploaded_at
    documents: Mapped[dict] = mapped_column(JSON, default=dict)
    insurance_expires_on: Mapped[date | None] = mapped_column(Date)
    payment_terms_days: Mapped[int] = mapped_column(Integer, default=15)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Engagement(Base):
    """A contract placement. Amounts are whole cents in ``currency``; hours are hundredths of an hour."""

    __tablename__ = "engagements"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    employer_id: Mapped[str] = mapped_column(ForeignKey("employers.id"))
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"))
    supplier_id: Mapped[str | None] = mapped_column(ForeignKey("suppliers.id"))
    requisition_id: Mapped[str | None] = mapped_column(ForeignKey("requisitions.id"))
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    bill_rate_cents: Mapped[int] = mapped_column(Integer)
    pay_rate_cents: Mapped[int] = mapped_column(Integer)
    expected_hours_month: Mapped[int] = mapped_column(Integer, default=160)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    client_terms_days: Mapped[int] = mapped_column(Integer, default=30)
    # The client pays the contractor's wages directly (left out of the reserve rule).
    client_pays_wages: Mapped[bool] = mapped_column(Boolean, default=False)
    approver_contact_id: Mapped[str | None] = mapped_column(ForeignKey("employer_contacts.id"))
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, active, ended
    started_by: Mapped[str | None] = mapped_column(String(254))
    reserve_decision: Mapped[dict] = mapped_column(JSON, default=dict)  # owner's recorded decision on a shortfall
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Timesheet(Base):
    __tablename__ = "timesheets"
    __table_args__ = (UniqueConstraint("engagement_id", "week_start", name="uq_timesheet_week"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    engagement_id: Mapped[str] = mapped_column(ForeignKey("engagements.id"), index=True)
    week_start: Mapped[date] = mapped_column(Date)
    hours_x100: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="submitted")  # submitted, approved, rejected
    submitted_by: Mapped[str] = mapped_column(String(254))
    decided_by: Mapped[str | None] = mapped_column(String(254))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    note: Mapped[str | None] = mapped_column(String(500))
    client_invoice_id: Mapped[str | None] = mapped_column(String(32))
    supplier_bill_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ClientInvoice(Base):
    __tablename__ = "client_invoices"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    engagement_id: Mapped[str] = mapped_column(ForeignKey("engagements.id"), index=True)
    hours_x100: Mapped[int] = mapped_column(Integer)
    amount_cents: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    issued_on: Mapped[date] = mapped_column(Date)
    due_on: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open, paid, void
    paid_on: Mapped[date | None] = mapped_column(Date)
    recorded_by: Mapped[str | None] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SupplierBill(Base):
    __tablename__ = "supplier_bills"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    engagement_id: Mapped[str] = mapped_column(ForeignKey("engagements.id"), index=True)
    supplier_id: Mapped[str | None] = mapped_column(ForeignKey("suppliers.id"))
    hours_x100: Mapped[int] = mapped_column(Integer)
    amount_cents: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    due_on: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open, paid
    paid_on: Mapped[date | None] = mapped_column(Date)
    recorded_by: Mapped[str | None] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CashBalance(Base):
    """Cleared funds on a date, entered by the owner (or imported). Unpaid invoices are never cash."""

    __tablename__ = "cash_balances"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    as_of: Mapped[date] = mapped_column(Date)
    operating_cents: Mapped[int] = mapped_column(Integer)
    reserve_cents: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    entered_by: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CandidateBrief(Base):
    """A versioned one-page brief: what the candidate says they did, what a person observed, what is still open.
    A published version never changes; an edit makes a new version. The candidate can correct a version before it
    is approved, and clients see only the latest approved version, through a grant for that search."""

    __tablename__ = "candidate_briefs"
    __table_args__ = (UniqueConstraint("application_id", "version", name="uq_brief_version"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    # draft, with_candidate, corrected, confirmed, approved, superseded
    status: Mapped[str] = mapped_column(String(20), default="draft")
    headline: Mapped[str] = mapped_column(String(300), default="")
    account: Mapped[list] = mapped_column(JSON, default=list)  # [{"text", "source"}]: the candidate's own account
    observed: Mapped[list] = mapped_column(JSON, default=list)  # [{"text", "source", "by"}]: what a person observed
    open_questions: Mapped[list] = mapped_column(JSON, default=list)  # [{"text", "criterion_id"}]
    corrections: Mapped[list] = mapped_column(JSON, default=list)  # [{"at", "section", "text"}] from the candidate
    candidate_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_by: Mapped[str] = mapped_column(String(254))
    approved_by: Mapped[str | None] = mapped_column(String(254))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ClientGrant(Base):
    """A client contact may read approved briefs for one search until the grant expires or is revoked."""

    __tablename__ = "client_grants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    requisition_id: Mapped[str] = mapped_column(ForeignKey("requisitions.id"), index=True)
    contact_id: Mapped[str] = mapped_column(ForeignKey("employer_contacts.id"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_by: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ApiIdempotency(Base):
    """One stored response per (scope, route, Idempotency-Key): a retried create returns the same receipt, and the
    same key with a different body is refused (409)."""

    __tablename__ = "api_idempotency"
    __table_args__ = (UniqueConstraint("scope", "route", "key", name="uq_api_idempotency"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    scope: Mapped[str] = mapped_column(String(64))  # an agency id, or "public"
    route: Mapped[str] = mapped_column(String(120))
    key: Mapped[str] = mapped_column(String(200))
    digest: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int] = mapped_column(Integer)
    response: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Membership(Base):
    """Who works for the agency, with which role. Identity comes from SSO; the role comes from here."""

    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_membership"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    role: Mapped[str] = mapped_column(String(20))  # viewer, coordinator, recruiter, lead, owner
    # Compliance officers may see demographic statistics and bias reports; nobody else can.
    compliance_officer: Mapped[bool] = mapped_column(Boolean, default=False)
    commission_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal(0))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)  # for access reviews


class AgentControl(Base):
    """Per-agency switches for one of the agents (recruitops/workforce.py): pause it, or cap its monthly AI
    spend. A paused agent's jobs wait in the queue; nothing is lost or skipped."""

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
    priority: Mapped[int] = mapped_column(Integer, default=5)  # 1 = most urgent
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict | None] = mapped_column(JSON)
    idempotency_key: Mapped[str] = mapped_column(String(200))
    correlation_id: Mapped[str | None] = mapped_column(String(32), index=True)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("jobs.id"))
    candidate_id: Mapped[str | None] = mapped_column(ForeignKey("candidates.id"))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_run_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    locked_by: Mapped[str | None] = mapped_column(String(120))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("jobs.id"))
    action: Mapped[str] = mapped_column(String(80))
    dedupe_key: Mapped[str | None] = mapped_column(String(200), index=True)
    summary: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[ApprovalStatus] = mapped_column(Enum(ApprovalStatus), default=ApprovalStatus.pending)
    requested_by: Mapped[str] = mapped_column(String(40))
    required_role: Mapped[str] = mapped_column(String(40), default="recruiter")
    decided_by: Mapped[str | None] = mapped_column(String(320))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditEvent(Base):
    """Append-only record of who did what. Holds references and decisions, not résumé text."""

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


class Task(Base):
    """Work for a person: review evidence, investigate a discrepancy, send an explanation, follow up."""

    __tablename__ = "tasks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str | None] = mapped_column(ForeignKey("candidates.id"))
    application_id: Mapped[str | None] = mapped_column(ForeignKey("applications.id"))
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    due_date: Mapped[date | None] = mapped_column(Date)
    assignee: Mapped[str | None] = mapped_column(String(320))
    status: Mapped[str] = mapped_column(String(30), default="open")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    closed_by: Mapped[str | None] = mapped_column(String(320))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)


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
    """Magic-link access for candidates and employer contacts. Only a hash is stored."""

    __tablename__ = "portal_tokens"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    subject_type: Mapped[str] = mapped_column(String(20))  # candidate, employer_contact
    subject_id: Mapped[str] = mapped_column(String(32), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- employers
class Employer(Base):
    """A hiring company the agency works for (or a prospect from business discovery)."""

    __tablename__ = "employers"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    domain: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="prospect")  # prospect, active, paused
    # Recruitment agreement terms (employer-paid direct hire)
    agreement_ref: Mapped[str | None] = mapped_column(String(120))
    agreement_signed_on: Mapped[date | None] = mapped_column(Date)
    # Fees and terms take effect only after an owner approves them (lifecycle step 2).
    agreement_status: Mapped[str] = mapped_column(String(20), default="none")  # none, proposed, approved
    agreement_approved_by: Mapped[str | None] = mapped_column(String(320))
    agreement_approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    fee_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("15.00"))
    guarantee_days: Mapped[int] = mapped_column(Integer, default=90)
    payment_terms_days: Mapped[int] = mapped_column(Integer, default=30)
    # Where submissions go: "portal" (employer portal) or "greenhouse" (their ATS via Harvest v3)
    ats: Mapped[str] = mapped_column(String(20), default="portal")
    ats_config: Mapped[dict] = mapped_column(JSON, default=dict)  # e.g. {"source_id": 123}; credentials live in secrets
    stripe_customer_id: Mapped[str | None] = mapped_column(String(80))
    billing_email: Mapped[str | None] = mapped_column(String(320))
    # Client onboarding form: billing contact, purchase order, staffing partner, engagement types.
    profile: Mapped[dict] = mapped_column(JSON, default=dict)
    onboarded_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class EmployerContact(Base):
    __tablename__ = "employer_contacts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    employer_id: Mapped[str] = mapped_column(ForeignKey("employers.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(320))
    title: Mapped[str | None] = mapped_column(String(200))
    can_decide: Mapped[bool] = mapped_column(Boolean, default=True)  # may record hiring decisions in the portal
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Lead(Base):
    """Business discovery: a company that is hiring for roles the agency recruits for."""

    __tablename__ = "leads"
    __table_args__ = (UniqueConstraint("tenant_id", "source", "source_ref", name="uq_lead_source"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    company: Mapped[str] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(40))  # greenhouse_board, lever, manual
    source_ref: Mapped[str] = mapped_column(String(300))  # posting id or URL
    job_title: Mapped[str] = mapped_column(String(300))
    job_url: Mapped[str | None] = mapped_column(String(600))
    location: Mapped[str | None] = mapped_column(String(200))
    focus_area: Mapped[str | None] = mapped_column(String(60))  # cloud_devops, security, data, ...
    brief: Mapped[str | None] = mapped_column(Text)  # AI-prepared, for the founder's sales call
    # Prospect priority from documented hiring signals (agents/discovery.py SIGNALS). Ranks companies, never people.
    priority_score: Mapped[int] = mapped_column(Integer, default=0)
    signals: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="new")  # new, researching, contacted, qualified, dropped
    employer_id: Mapped[str | None] = mapped_column(ForeignKey("employers.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Requisition(Base):
    """An open role. Criteria are written as job-related requirements and approved by a person before use."""

    __tablename__ = "requisitions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    employer_id: Mapped[str] = mapped_column(ForeignKey("employers.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text, default="")
    location: Mapped[str | None] = mapped_column(String(200))  # city/state or "Remote (US)"; never a ZIP code
    work_mode: Mapped[str] = mapped_column(String(20), default="hybrid")  # remote, hybrid, onsite
    salary_min: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    salary_max: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    # [{"id": "c1", "text": "...", "kind": "required|preferred", "category": "skill|certification|experience|education|clearance"}]
    criteria: Mapped[list] = mapped_column(JSON, default=list)
    criteria_version: Mapped[int] = mapped_column(Integer, default=0)
    criteria_approved_by: Mapped[str | None] = mapped_column(String(320))
    criteria_approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, open, on_hold, filled, closed
    # Jurisdictions whose AI-in-hiring rules apply (where the job is, or where candidates are): NYC, CO, IL, CA
    jurisdictions: Mapped[list] = mapped_column(JSON, default=list)
    clearance_required: Mapped[str | None] = mapped_column(String(40))  # e.g. "Secret", "TS/SCI"; verified, never inferred
    lcat_id: Mapped[str | None] = mapped_column(ForeignKey("lcats.id"))
    assessment_ids: Mapped[list] = mapped_column(JSON, default=list)  # frozen when opened: same exercise for every candidate
    interview_guide: Mapped[dict] = mapped_column(JSON, default=dict)  # structured questions, same for every candidate
    fee_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))  # overrides the employer agreement
    owner: Mapped[str | None] = mapped_column(String(320))  # recruiter responsible
    source: Mapped[str] = mapped_column(String(30), default="recruiter")  # recruiter, employer_portal
    submitted_by_contact_id: Mapped[str | None] = mapped_column(ForeignKey("employer_contacts.id"))
    # Role request form: business outcome, essential and teachable skills, start date, interview steps.
    role_details: Mapped[dict] = mapped_column(JSON, default=dict)
    engagement_type: Mapped[str] = mapped_column(String(20), default="direct_hire")  # direct_hire, contract
    bill_rate_cents: Mapped[int | None] = mapped_column(Integer)  # contract roles: hourly bill rate
    opened_at: Mapped[datetime | None] = mapped_column(DateTime)
    filled_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- candidates
class DataLicense(Base):
    """Where purchased or licensed candidate data came from, and what it may be used for."""

    __tablename__ = "data_licenses"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    provider: Mapped[str] = mapped_column(String(120))
    license_ref: Mapped[str] = mapped_column(String(200))
    permitted_uses: Mapped[list] = mapped_column(JSON, default=list)  # recruiting_outreach, enrichment, ...
    expires_on: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Candidate(Base):
    __tablename__ = "candidates"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_candidate_email"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    first_name: Mapped[str] = mapped_column(String(120))
    last_name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(40))
    sms_phone: Mapped[str | None] = mapped_column(String(20), index=True)  # +1…, set only with sms_reminders consent
    city: Mapped[str | None] = mapped_column(String(120))
    region: Mapped[str | None] = mapped_column(String(80))  # state/province; ZIP codes are not collected
    country: Mapped[str | None] = mapped_column(String(2))
    headline: Mapped[str | None] = mapped_column(String(300))
    skills_text: Mapped[str] = mapped_column(Text, default="")  # searchable summary (candidate- or recruiter-provided)
    # How the record was obtained: applied, referral, candidate_portal, licensed_import, agency_network, event
    source: Mapped[str] = mapped_column(String(40))
    source_detail: Mapped[str | None] = mapped_column(String(300))
    license_id: Mapped[str | None] = mapped_column(ForeignKey("data_licenses.id"))
    do_not_contact: Mapped[bool] = mapped_column(Boolean, default=False)
    work_authorization_stated: Mapped[str | None] = mapped_column(String(120))
    clearance_stated: Mapped[str | None] = mapped_column(String(40))  # what the candidate told us
    clearance_verified: Mapped[str | None] = mapped_column(String(40))  # set only by a person after authorized verification
    clearance_verified_by: Mapped[str | None] = mapped_column(String(320))
    clearance_verified_on: Mapped[date | None] = mapped_column(Date)
    # What the candidate wants: {"roles", "locations", "work_modes", "min_base_salary", "relocate", "contact_channel",
    # "notes"}. Shown to recruiters next to sourcing matches; never sent to a model.
    preferences: Mapped[dict] = mapped_column(JSON, default=dict)
    merged_into_id: Mapped[str | None] = mapped_column(String(32))  # set when a person merged a duplicate record
    last_activity_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    anonymized_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class Consent(Base):
    """A candidate's permission for one purpose. Revocation is a new state, not a deletion."""

    __tablename__ = "consents"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), index=True)
    # processing, outreach, ai_assisted_review, verification, background_check, submission:<requisition_id>,
    # proposal_naming:<bid>, talent_pool
    purpose: Mapped[str] = mapped_column(String(120), index=True)
    granted: Mapped[bool] = mapped_column(Boolean, default=True)
    text_version: Mapped[str] = mapped_column(String(40))
    captured_via: Mapped[str] = mapped_column(String(40))  # portal, email_reply, recruiter_call, import
    captured_by: Mapped[str | None] = mapped_column(String(320))
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


class DemographicResponse(Base):
    """Voluntary self-identification for bias monitoring. Separate table; never shown to reviewers or models."""

    __tablename__ = "demographic_responses"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), unique=True)
    sex: Mapped[str | None] = mapped_column(String(40))  # categories per EEO-1 / NYC LL144 audit rules, or "decline"
    race_ethnicity: Mapped[str | None] = mapped_column(String(80))
    collected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("tenant_id", "sha256", "candidate_id", name="uq_document_hash"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str | None] = mapped_column(ForeignKey("candidates.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # resume, cover_letter, work_sample, certificate, assessment
    filename: Mapped[str] = mapped_column(String(300))
    mime_type: Mapped[str] = mapped_column(String(120))
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(500))
    size_bytes: Mapped[int] = mapped_column(Integer)
    scan_status: Mapped[str] = mapped_column(String(20), default="pending")  # pending, clean, rejected
    text_key: Mapped[str | None] = mapped_column(String(500))  # extracted text, stored alongside
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Application(Base):
    """A candidate in one requisition's pipeline. Stage changes are made by people (or by recorded consent)."""

    __tablename__ = "applications"
    __table_args__ = (UniqueConstraint("requisition_id", "candidate_id", name="uq_application"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    requisition_id: Mapped[str] = mapped_column(ForeignKey("requisitions.id"), index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), index=True)
    stage: Mapped[str] = mapped_column(String(30), default="sourced", index=True)
    stage_changed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    stage_changed_by: Mapped[str | None] = mapped_column(String(320))
    # "ai_assisted": evidence extraction may run; "human_only": the alternative process (no AI on this candidate)
    review_mode: Mapped[str] = mapped_column(String(20), default="ai_assisted")
    notice_sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    ai_review_allowed_from: Mapped[date | None] = mapped_column(Date)  # NYC: 10 business days after notice
    ai_involved: Mapped[bool] = mapped_column(Boolean, default=False)  # any AI output was shown to a reviewer
    rejection_reason: Mapped[str | None] = mapped_column(String(60))
    rejection_note: Mapped[str | None] = mapped_column(Text)
    adverse_explanation_due: Mapped[date | None] = mapped_column(Date)
    adverse_explanation_sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    accommodation_request: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class StageEvent(Base):
    """Every pipeline move, for time-to-fill analytics and bias monitoring (selection rates per stage)."""

    __tablename__ = "stage_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    from_stage: Mapped[str | None] = mapped_column(String(30))
    to_stage: Mapped[str] = mapped_column(String(30))
    actor: Mapped[str] = mapped_column(String(320))
    ai_involved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class EvidenceReport(Base):
    """Qualification agent output: for each approved criterion, quotes from the candidate's own documents.
    Deliberately no overall score, rank or recommendation."""

    __tablename__ = "evidence_reports"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    criteria_version: Mapped[int] = mapped_column(Integer)
    # [{"criterion_id", "status": "evidence_found|not_found_in_documents|unclear", "quotes": [..], "document_id"}]
    items: Mapped[list] = mapped_column(JSON, default=list)
    interview_topics: Mapped[list] = mapped_column(JSON, default=list)  # follow-ups to verify claims in conversation
    model: Mapped[str] = mapped_column(String(80))
    dropped_unverifiable_quotes: Mapped[int] = mapped_column(Integer, default=0)
    reviewed_by: Mapped[str | None] = mapped_column(String(320))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    reviewer_notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- assessment
class Assessment(Base):
    """A standardized, job-related exercise with a rubric. The same version goes to every candidate."""

    __tablename__ = "assessments"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    skill: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(200))
    instructions: Mapped[str] = mapped_column(Text)
    rubric: Mapped[list] = mapped_column(JSON, default=list)  # [{"id", "criterion", "max_points"}]
    time_limit_minutes: Mapped[int] = mapped_column(Integer, default=90)
    provider: Mapped[str] = mapped_column(String(30), default="internal")  # internal, hackerrank, codesignal
    provider_ref: Mapped[str | None] = mapped_column(String(120))
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AssessmentAssignment(Base):
    __tablename__ = "assessment_assignments"
    __table_args__ = (UniqueConstraint("application_id", "assessment_id", name="uq_assignment"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    assessment_id: Mapped[str] = mapped_column(ForeignKey("assessments.id"))
    assessment_version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="assigned")  # assigned, submitted, scored, expired
    due_at: Mapped[datetime] = mapped_column(DateTime)
    accommodation: Mapped[str | None] = mapped_column(Text)  # granted adjustment (extra time, format)
    submission_text: Mapped[str | None] = mapped_column(Text)
    submission_document_id: Mapped[str | None] = mapped_column(ForeignKey("documents.id"))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    ai_summary: Mapped[list] = mapped_column(JSON, default=list)  # per rubric item: quotes from the submission
    scores: Mapped[dict] = mapped_column(JSON, default=dict)  # rubric id -> points, entered by a person
    scored_by: Mapped[str | None] = mapped_column(String(320))
    scored_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- verification
class Verification(Base):
    """Candidate-authorized check of one claim. Results are objective comparisons; a person reviews any
    discrepancy. Nothing is ever inferred from facial expressions, voice or behaviour."""

    __tablename__ = "verifications"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), index=True)
    application_id: Mapped[str | None] = mapped_column(ForeignKey("applications.id"))
    kind: Mapped[str] = mapped_column(String(30))  # certification, employment, education, identity, clearance
    claim: Mapped[dict] = mapped_column(JSON)  # what the candidate stated
    provider: Mapped[str] = mapped_column(String(40))
    provider_ref: Mapped[str | None] = mapped_column(String(120))
    is_consumer_report: Mapped[bool] = mapped_column(Boolean, default=False)  # FCRA process applies
    status: Mapped[str] = mapped_column(String(30), default="requested")  # requested, consistent, discrepancy, unable_to_verify
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    discrepancies: Mapped[list] = mapped_column(JSON, default=list)
    outcome: Mapped[str | None] = mapped_column(String(40))  # cleared, candidate_explained, follow_up, adverse_action
    reviewed_by: Mapped[str | None] = mapped_column(String(320))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    price_usd: Mapped[Decimal] = mapped_column(Numeric(8, 2), default=Decimal(0))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdverseActionNotice(Base):
    """FCRA steps when a consumer report contributes to an adverse decision: pre-adverse notice with a copy of
    the report and the summary of rights, a waiting period, then the final notice."""

    __tablename__ = "adverse_action_notices"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"))
    verification_id: Mapped[str] = mapped_column(ForeignKey("verifications.id"))
    stage: Mapped[str] = mapped_column(String(20))  # pre_adverse, final, withdrawn
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    earliest_final_on: Mapped[date | None] = mapped_column(Date)
    sent_by: Mapped[str] = mapped_column(String(320))


# ---------------------------------------------------------------------------------------------- communication
class Message(Base):
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str | None] = mapped_column(ForeignKey("candidates.id"), index=True)
    employer_contact_id: Mapped[str | None] = mapped_column(ForeignKey("employer_contacts.id"))
    lead_id: Mapped[str | None] = mapped_column(ForeignKey("leads.id"))
    direction: Mapped[str] = mapped_column(String(10))  # out, in
    purpose: Mapped[str] = mapped_column(String(40))  # first_outreach, follow_up, scheduling, assessment, notice, ...
    to_address: Mapped[str] = mapped_column(String(320))
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, pending_approval, sent, received, failed
    provider_message_id: Mapped[str | None] = mapped_column(String(200), index=True)
    thread_id: Mapped[str | None] = mapped_column(String(200), index=True)
    intent: Mapped[str | None] = mapped_column(String(40))  # inbound: interested, not_interested, unsubscribe, question, ...
    drafted_by: Mapped[str] = mapped_column(String(320))
    approved_by: Mapped[str | None] = mapped_column(String(320))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Suppression(Base):
    """Addresses that must never be contacted again (unsubscribe, request, bounce)."""

    __tablename__ = "suppressions"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_suppression"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(String(320))
    reason: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Interview(Base):
    __tablename__ = "interviews"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # recruiter_screen, technical, employer
    interviewers: Mapped[list] = mapped_column(JSON, default=list)
    proposed_slots: Mapped[list] = mapped_column(JSON, default=list)  # ISO start times offered to the candidate
    start_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_minutes: Mapped[int] = mapped_column(Integer, default=45)
    calendar_event_id: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="proposed")  # proposed, scheduled, completed, cancelled
    reschedule_count: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[list] = mapped_column(JSON, default=list)  # [{"by", "question_id", "note", "at"}] written by people
    summary: Mapped[str | None] = mapped_column(Text)  # AI summary of the interviewers' own notes
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Submission(Base):
    """Presenting a candidate to an employer. Needs the candidate's approval for this role and a recruiter's."""

    __tablename__ = "submissions"
    __table_args__ = (UniqueConstraint("application_id", name="uq_submission_application"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"))
    employer_id: Mapped[str] = mapped_column(ForeignKey("employers.id"), index=True)
    summary: Mapped[str] = mapped_column(Text, default="")  # recruiter-reviewed write-up
    candidate_approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    recruiter_approved_by: Mapped[str | None] = mapped_column(String(320))
    status: Mapped[str] = mapped_column(String(30), default="awaiting_candidate")
    # awaiting_candidate, awaiting_recruiter, sending, sent, employer_interview, offer, declined, withdrawn
    channel: Mapped[str | None] = mapped_column(String(20))
    external_ids: Mapped[dict] = mapped_column(JSON, default=dict)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    employer_feedback: Mapped[list] = mapped_column(JSON, default=list)
    # Lifecycle step 10: the employer's offer terms and the candidate's own answer to them.
    offer: Mapped[dict] = mapped_column(JSON, default=dict)  # {"base_salary", "start_date", "by", "at"}
    candidate_decision: Mapped[str | None] = mapped_column(String(20))  # accepted, declined
    candidate_decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- money
class Placement(Base):
    __tablename__ = "placements"
    __table_args__ = (UniqueConstraint("application_id", name="uq_placement_application"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"))
    employer_id: Mapped[str] = mapped_column(ForeignKey("employers.id"), index=True)
    base_salary: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    fee_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    start_date: Mapped[date] = mapped_column(Date)
    guarantee_until: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="accepted")  # accepted, started, fell_off, refunded, replaced
    recruiter: Mapped[str | None] = mapped_column(String(320))
    commission_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal(0))
    invoice_id: Mapped[str | None] = mapped_column(String(80))
    invoice_status: Mapped[str | None] = mapped_column(String(30))  # draft, open, paid, void
    invoice_due_on: Mapped[date | None] = mapped_column(Date)
    recorded_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class BillingEvent(Base):
    """Processed Stripe webhook events (dedupe) and the effect they had."""

    __tablename__ = "billing_events"
    id: Mapped[str] = mapped_column(String(120), primary_key=True)  # provider event id
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("tenants.id"))
    type: Mapped[str] = mapped_column(String(80))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- government
class Lcat(Base):
    """Government contract labor category: the contract's own qualification requirements."""

    __tablename__ = "lcats"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    contract: Mapped[str] = mapped_column(String(200))
    code: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(200))
    min_years: Mapped[int] = mapped_column(Integer, default=0)
    min_education: Mapped[str | None] = mapped_column(String(40))  # none, associate, bachelor, master, doctorate
    education_substitution_years: Mapped[int] = mapped_column(Integer, default=0)  # years accepted in lieu of degree
    required_certs: Mapped[list] = mapped_column(JSON, default=list)  # any-of groups: [["Security+", "CISSP"], ...]
    clearance_required: Mapped[str | None] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(Text, default="")


class StaffingPlanEntry(Base):
    """Proposal staffing: a named candidate against an LCAT for a bid. Needs the candidate's consent to be named."""

    __tablename__ = "staffing_plan_entries"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    bid: Mapped[str] = mapped_column(String(200), index=True)
    lcat_id: Mapped[str] = mapped_column(ForeignKey("lcats.id"))
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"))
    qualification: Mapped[dict] = mapped_column(JSON, default=dict)  # deterministic checklist result
    letter_of_commitment: Mapped[str] = mapped_column(String(20), default="not_requested")  # requested, signed, declined
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CandidateFact(Base):
    """Structured facts a recruiter confirmed from documents or verification (used by LCAT mapping).
    Separate from AI output on purpose: only a person writes these."""

    __tablename__ = "candidate_facts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # years_experience, education, certification
    value: Mapped[str] = mapped_column(String(200))
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(60))  # resume, verification:<id>, interview
    confirmed_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- compliance
class NoticeRecord(Base):
    """Every legally significant notice sent to a candidate (AI use, adverse outcome, FCRA, privacy)."""

    __tablename__ = "notice_records"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str | None] = mapped_column(ForeignKey("candidates.id"), index=True)
    application_id: Mapped[str | None] = mapped_column(ForeignKey("applications.id"))
    kind: Mapped[str] = mapped_column(String(40))  # ai_use, adverse_outcome_explanation, fcra_pre_adverse, ...
    jurisdictions: Mapped[list] = mapped_column(JSON, default=list)
    content_version: Mapped[str] = mapped_column(String(40))
    message_id: Mapped[str | None] = mapped_column(ForeignKey("messages.id"))
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DataRequest(Base):
    """Candidate privacy requests: export, correction, deletion, human review / reconsideration."""

    __tablename__ = "data_requests"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str | None] = mapped_column(ForeignKey("candidates.id"))
    kind: Mapped[str] = mapped_column(String(30))  # export, correction, deletion, human_review, more_information
    detail: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open, completed, declined
    due_on: Mapped[date] = mapped_column(Date)
    resolved_by: Mapped[str | None] = mapped_column(String(320))
    resolution: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)


# ---------------------------------------------------------------------------------------------- follow-up
class FollowUp(Base):
    """Lifecycle step 12: retention check-ins after a placement starts (day 30, 60, 90) and at the end of the
    guarantee. Each milestone runs once per placement."""

    __tablename__ = "follow_ups"
    __table_args__ = (UniqueConstraint("placement_id", "milestone", name="uq_follow_up"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    placement_id: Mapped[str] = mapped_column(ForeignKey("placements.id"), index=True)
    milestone: Mapped[str] = mapped_column(String(20))  # day30, day60, day90, guarantee_end
    due_on: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="sent")  # sent, completed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SatisfactionResponse(Base):
    """A 1-5 rating and comment from the placed candidate or the employer, given in their portal."""

    __tablename__ = "satisfaction_responses"
    __table_args__ = (UniqueConstraint("placement_id", "respondent", "milestone", name="uq_satisfaction"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    placement_id: Mapped[str] = mapped_column(ForeignKey("placements.id"), index=True)
    respondent: Mapped[str] = mapped_column(String(20))  # candidate, employer
    milestone: Mapped[str] = mapped_column(String(20))
    score: Mapped[int] = mapped_column(Integer)
    still_employed: Mapped[bool | None] = mapped_column(Boolean)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- commercial
class UsageRecord(Base):
    """Metered products (TalentVerify per verification, TalentAssess per assessment). One row per billable unit,
    keyed by what it measures, so a retried job never bills twice."""

    __tablename__ = "usage_records"
    __table_args__ = (UniqueConstraint("tenant_id", "product", "ref_id", name="uq_usage"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    product: Mapped[str] = mapped_column(String(30))  # talentverify, talentassess
    ref_type: Mapped[str] = mapped_column(String(30))
    ref_id: Mapped[str] = mapped_column(String(64))
    unit_price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    period: Mapped[str] = mapped_column(String(7), index=True)  # YYYY-MM
    reported_at: Mapped[datetime | None] = mapped_column(DateTime)
    external_id: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CareerSubscription(Base):
    """CareerAI: a candidate's own subscription to career tools. Kept apart from recruiting on purpose: recruiters
    never see it, and it never changes how an application is handled."""

    __tablename__ = "career_subscriptions"
    __table_args__ = (UniqueConstraint("candidate_id", name="uq_career_candidate"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"))
    tier: Mapped[str] = mapped_column(String(20))  # monthly (older rows: basic, plus, pro)
    # trialing, active, free (trial over, no card), pending (checkout started), canceled
    status: Mapped[str] = mapped_column(String(20), default="pending")
    stripe_customer_id: Mapped[str | None] = mapped_column(String(80))
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(80))
    feedback: Mapped[list] = mapped_column(JSON, default=list)  # [{"at", "suggestions": [{"area", "suggestion"}]}]
    trial_started_at: Mapped[datetime | None] = mapped_column(DateTime)
    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime)
    reminders: Mapped[list] = mapped_column(JSON, default=list)  # trial days a reminder went out for: [23, 28]
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class CareerTrialClaim(Base):
    """One free trial per email address per agency, kept as a hash so it outlives account deletion."""

    __tablename__ = "career_trial_claims"
    __table_args__ = (UniqueConstraint("tenant_id", "email_hash", name="uq_career_trial_claim"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    email_hash: Mapped[str] = mapped_column(String(64))
    claimed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Expense(Base):
    """Operating costs entered by the admin/finance portal (model spend is added automatically from LlmUsage)."""

    __tablename__ = "expenses"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    spent_on: Mapped[date] = mapped_column(Date, index=True)
    category: Mapped[str] = mapped_column(String(30))
    vendor: Mapped[str] = mapped_column(String(200))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    recurring: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str | None] = mapped_column(Text)
    recorded_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- access reviews
class AccessReview(Base):
    """Periodic review of who has access and with which role. Each member gets a keep/change/revoke decision."""

    __tablename__ = "access_reviews"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open, completed
    items: Mapped[list] = mapped_column(JSON, default=list)  # snapshot: [{"email", "role", "compliance_officer", "last_seen_at"}]
    decisions: Mapped[list] = mapped_column(JSON, default=list)  # [{"email", "decision", "new_role", "note"}]
    started_by: Mapped[str] = mapped_column(String(320))
    due_on: Mapped[date] = mapped_column(Date)
    completed_by: Mapped[str | None] = mapped_column(String(320))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- semantic search
class CandidateEmbedding(Base):
    """Vector of a candidate's redacted skills summary (pgvector on PostgreSQL). Used only to find candidates whose
    stated skills relate to an approved criterion; results are listed in neutral order, never by similarity."""

    __tablename__ = "candidate_embeddings"
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    model: Mapped[str] = mapped_column(String(60))
    text_hash: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[list] = mapped_column(EmbeddingVector())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
