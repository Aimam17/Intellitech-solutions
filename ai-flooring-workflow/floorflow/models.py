"""Data model. Every row carries tenant_id. Companies (flooring contractors, retailers, designers) are tenants;
homeowners' own projects live in the platform's consumer tenant and are isolated by homeowner. A company sees a
homeowner's project only through a ProjectShare the homeowner granted, limited to the scopes granted.

Design rules the schema makes visible:
- Geometry (RoomModel) is versioned and shared: the same rooms drive the visualizer, the 3D model and the estimate.
- Quantities and prices come from deterministic services and the contractor's rate card; AI never sets them.
- Estimates carry a confidence status: conceptual, preliminary, reviewed, final. A final proposal needs verified
  measurements and the contractor's sign-off.
- Proposals pin product revisions and rate-card snapshots, so a later price change never alters a sent proposal.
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

from floorflow.db import Base

CONSUMER_SLUG = "homeowners"  # the platform tenant that holds homeowners' own projects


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
    """A company (contractor, retailer, designer) or the platform's consumer tenant (kind ``consumer``)."""

    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    kind: Mapped[str] = mapped_column(String(20), default="contractor")  # contractor, retailer, designer, consumer
    modules: Mapped[list] = mapped_column(JSON, default=list)  # measure, estimate, crm, marketplace, white_label, visualizer_premium
    subscription_status: Mapped[str] = mapped_column(String(30), default="active")
    stripe_customer_id: Mapped[str | None] = mapped_column(String(80))
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(80))
    branding: Mapped[dict] = mapped_column(JSON, default=dict)  # display name, colors, phone, website, licence no.
    service_area: Mapped[dict] = mapped_column(JSON, default=dict)  # {"zips": [...], "zip3": [...], "states": [...]}
    flooring_types: Mapped[list] = mapped_column(JSON, default=list)  # categories the company installs
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)  # licence and insurance checked by the platform
    widget_key: Mapped[str | None] = mapped_column(String(40), unique=True)  # white-label visualizer
    allowed_origins: Mapped[list] = mapped_column(JSON, default=list)  # sites allowed to embed the visualizer
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Membership(Base):
    """Company staff: installer < estimator < manager < owner."""

    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_membership"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    name: Mapped[str | None] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20), default="estimator")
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
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_run_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    locked_by: Mapped[str | None] = mapped_column(String(120))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Approval(Base):
    """Something a person must approve: sending a proposal, a price change, a large discount, a message."""

    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("jobs.id"))
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), index=True)
    action: Mapped[str] = mapped_column(String(80))
    dedupe_key: Mapped[str | None] = mapped_column(String(200), index=True)
    summary: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[ApprovalStatus] = mapped_column(Enum(ApprovalStatus), default=ApprovalStatus.pending)
    requested_by: Mapped[str] = mapped_column(String(80))
    required_role: Mapped[str] = mapped_column(String(40), default="manager")
    decided_by: Mapped[str | None] = mapped_column(String(320))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditEvent(Base):
    """Append-only: who did what, with references. No contact details, addresses or images."""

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
    """Homeowner sign-in links (emailed). Only a keyed hash is stored."""

    __tablename__ = "portal_tokens"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    subject_type: Mapped[str] = mapped_column(String(20))  # homeowner
    subject_id: Mapped[str] = mapped_column(String(32), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("tenants.id"), index=True)
    severity: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="open")
    people_affected: Mapped[int | None] = mapped_column(Integer)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime)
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


class Feedback(Base):
    """Ratings for launch gates: visualizer quality (homeowners, contractors) and contractor satisfaction."""

    __tablename__ = "feedback"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    subject: Mapped[str] = mapped_column(String(30))  # visualizer, estimate, product
    reference_id: Mapped[str | None] = mapped_column(String(32))
    by: Mapped[str] = mapped_column(String(320))
    score: Mapped[int] = mapped_column(Integer)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- people & projects
class Homeowner(Base):
    """A homeowner's account (consumer tenant). Signs in with an emailed link; no password."""

    __tablename__ = "homeowners"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(40))
    locale: Mapped[str] = mapped_column(String(8), default="en")
    marketing_opt_in: Mapped[bool] = mapped_column(Boolean, default=False)
    last_active_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Project(Base):
    """A flooring job. Owned by a company (contractor-created) or by a homeowner in the consumer tenant."""

    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    homeowner_id: Mapped[str | None] = mapped_column(ForeignKey("homeowners.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    customer_name: Mapped[str | None] = mapped_column(String(200))  # contractor-created projects
    customer_email: Mapped[str | None] = mapped_column(String(320))
    customer_phone: Mapped[str | None] = mapped_column(String(40))
    address: Mapped[str | None] = mapped_column(String(300))  # shared only with the "address" scope
    zip: Mapped[str | None] = mapped_column(String(10), index=True)
    property_type: Mapped[str] = mapped_column(String(20), default="residential")  # residential, commercial
    scope: Mapped[str | None] = mapped_column(Text)  # what the customer wants done
    budget_min: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    budget_max: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    preferences: Mapped[dict] = mapped_column(JSON, default=dict)  # categories, colors, timing
    stage: Mapped[str] = mapped_column(String(20), default="inquiry", index=True)
    source: Mapped[str] = mapped_column(String(20), default="contractor")  # contractor, homeowner, widget
    lost_reason: Mapped[str | None] = mapped_column(String(200))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ProjectShare(Base):
    """A homeowner's permission for one company to see a project, limited to scopes:
    design (rooms, model, designs), photos, plans, contact, address."""

    __tablename__ = "project_shares"
    __table_args__ = (UniqueConstraint("project_id", "company_id", name="uq_project_share"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)  # the project's tenant
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    company_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    scopes: Mapped[list] = mapped_column(JSON, default=list)
    granted_by: Mapped[str] = mapped_column(String(64))
    granted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


class Capture(Base):
    """An upload: photo, video, LiDAR/RoomPlan export, point cloud or floor plan. Photos have EXIF removed."""

    __tablename__ = "captures"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # photo, video, roomplan, point_cloud, floor_plan
    storage_key: Mapped[str] = mapped_column(String(400))
    ext: Mapped[str] = mapped_column(String(10))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    room_name: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(20), default="received")  # received, analyzed, needs_input, failed
    analysis: Mapped[dict] = mapped_column(JSON, default=dict)  # floor mask key, floor quad, hints, flags
    calibration: Mapped[dict] = mapped_column(JSON, default=dict)  # plans: two points + known length
    uploaded_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RoomModel(Base):
    """Versioned, editable geometry (feet). ``rooms`` holds polygons, zones, exclusions, doorways and stairs; the
    same version drives visualization, the 3D model and the estimate."""

    __tablename__ = "room_models"
    __table_args__ = (UniqueConstraint("project_id", "version", name="uq_room_model_version"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(20))  # manual, plan, roomplan, point_cloud, photo, verified
    author: Mapped[str] = mapped_column(String(320))
    author_company_id: Mapped[str | None] = mapped_column(ForeignKey("tenants.id"))
    rooms: Mapped[list] = mapped_column(JSON, default=list)
    scale_status: Mapped[str] = mapped_column(String(20), default="unscaled")  # unscaled, approximate, calibrated, scanned, verified
    flags: Mapped[list] = mapped_column(JSON, default=list)  # missing measurements and checks to make
    total_area_sqft: Mapped[float] = mapped_column(Float, default=0.0)
    reviewed_by: Mapped[str | None] = mapped_column(String(320))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MeasurementVerification(Base):
    """A contractor's site verification: measured areas and site conditions (moisture, subfloor, leveling)."""

    __tablename__ = "measurement_verifications"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)  # the verifying company
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    room_model_id: Mapped[str] = mapped_column(ForeignKey("room_models.id"))
    method: Mapped[str] = mapped_column(String(20))  # laser, tape, site_scan
    rooms: Mapped[dict] = mapped_column(JSON, default=dict)  # room id -> verified area (sq ft)
    conditions: Mapped[dict] = mapped_column(JSON, default=dict)  # moisture, subfloor, leveling, existing floor
    deviation: Mapped[float | None] = mapped_column(Float)  # model area vs verified, share
    verified_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- catalog & pricing
class Product(Base):
    """A catalog product with real dimensions and authorized textures. Prices live in revisions."""

    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("tenant_id", "sku", name="uq_product_sku"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    sku: Mapped[str] = mapped_column(String(80))
    manufacturer: Mapped[str] = mapped_column(String(120))
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(30))  # see services/estimating.CATEGORIES
    color: Mapped[str] = mapped_column(String(80))
    color_hex: Mapped[str] = mapped_column(String(7), default="#a07850")
    finish: Mapped[str | None] = mapped_column(String(80))
    attributes: Mapped[dict] = mapped_column(JSON, default=dict)  # species, stain, texture, pile, grout, veining
    length_in: Mapped[float | None] = mapped_column(Float)  # plank or tile length
    width_in: Mapped[float | None] = mapped_column(Float)
    thickness_mm: Mapped[float | None] = mapped_column(Float)
    coverage_sqft: Mapped[float] = mapped_column(Float)  # per carton / box / roll
    unit: Mapped[str] = mapped_column(String(20), default="carton")
    waste_default: Mapped[float | None] = mapped_column(Float)
    install_methods: Mapped[list] = mapped_column(JSON, default=list)  # floating, glue_down, nail_down, thinset
    textures: Mapped[dict] = mapped_column(JSON, default=dict)  # albedo/normal/roughness storage keys
    texture_authorized: Mapped[bool] = mapped_column(Boolean, default=False)  # manufacturer permission recorded
    texture_source: Mapped[str | None] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProductRevision(Base):
    """A timestamped price and availability. Never edited: a change is a new revision."""

    __tablename__ = "product_revisions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"), index=True)
    material_cost_sqft: Mapped[Decimal] = mapped_column(Numeric(10, 4))  # what the customer pays per sq ft of material
    supplier: Mapped[str | None] = mapped_column(String(120))
    availability: Mapped[str] = mapped_column(String(20), default="in_stock")  # in_stock, backorder, discontinued
    lead_time_days: Mapped[int | None] = mapped_column(Integer)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class RateCard(Base):
    """The contractor's prices by category, installation method and market. Versioned like products."""

    __tablename__ = "rate_cards"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    market: Mapped[str | None] = mapped_column(String(40))  # e.g. "FL-Miami-Dade" or a zip prefix
    rates: Mapped[dict] = mapped_column(JSON, default=dict)  # see services/estimating.py RATE_FIELDS
    version: Mapped[int] = mapped_column(Integer, default=1)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- design & estimating
class DesignOption(Base):
    """Material choices per room or zone: product, pattern, direction. Compared and saved by the customer."""

    __tablename__ = "design_options"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    selections: Mapped[list] = mapped_column(JSON, default=list)  # [{room_id, zone_id?, product_id, pattern, direction_deg}]
    previews: Mapped[dict] = mapped_column(JSON, default=dict)  # capture id -> rendered image key
    favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Estimate(Base):
    __tablename__ = "estimates"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)  # who priced it
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    room_model_id: Mapped[str] = mapped_column(ForeignKey("room_models.id"))
    design_option_id: Mapped[str] = mapped_column(ForeignKey("design_options.id"))
    rate_card_id: Mapped[str | None] = mapped_column(ForeignKey("rate_cards.id"))
    status: Mapped[str] = mapped_column(String(20), default="preliminary")  # conceptual, preliminary, reviewed, final
    inputs: Mapped[dict] = mapped_column(JSON, default=dict)  # rate snapshot, product revisions, options
    line_items: Mapped[list] = mapped_column(JSON, default=list)
    quantities: Mapped[list] = mapped_column(JSON, default=list)  # per product: area, waste, cartons
    totals: Mapped[dict] = mapped_column(JSON, default=dict)
    assumptions: Mapped[list] = mapped_column(JSON, default=list)
    exclusions: Mapped[list] = mapped_column(JSON, default=list)
    flags: Mapped[list] = mapped_column(JSON, default=list)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal(0))
    direct_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal(0))  # for gross margin
    reviewed_by: Mapped[str | None] = mapped_column(String(320))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    signed_off_by: Mapped[str | None] = mapped_column(String(320))
    signed_off_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Proposal(Base):
    """A branded proposal. Sending needs approval; only the homeowner (or the customer) accepts."""

    __tablename__ = "proposals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    estimate_id: Mapped[str] = mapped_column(ForeignKey("estimates.id"))
    number: Mapped[str] = mapped_column(String(30))
    kind: Mapped[str] = mapped_column(String(20), default="preliminary")  # preliminary, final
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, pending_approval, sent, viewed, accepted, declined, expired, superseded
    cover_note: Mapped[str | None] = mapped_column(Text)
    terms: Mapped[dict] = mapped_column(JSON, default=dict)  # schedule, milestones, warranty, exclusions, validity
    pdf_key: Mapped[str | None] = mapped_column(String(400))
    pdf_sha256: Mapped[str | None] = mapped_column(String(64))
    valid_until: Mapped[date | None] = mapped_column(Date)
    previous_id: Mapped[str | None] = mapped_column(ForeignKey("proposals.id"))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    viewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    accepted_name: Mapped[str | None] = mapped_column(String(200))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


# ---------------------------------------------------------------------------------------------- CRM & operations
class Lead(Base):
    """A homeowner request a contractor was authorized to see, or a contractor's own inquiry."""

    __tablename__ = "leads"
    __table_args__ = (UniqueConstraint("tenant_id", "project_id", name="uq_lead_project"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)  # the contractor
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    source: Mapped[str] = mapped_column(String(20))  # marketplace, widget, direct, referral
    status: Mapped[str] = mapped_column(String(20), default="new")  # new, contacted, site_visit, proposal, won, lost, declined
    fee: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))  # marketplace fee, disclosed, only if enabled
    assigned_to: Mapped[str | None] = mapped_column(String(320))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Communication(Base):
    """Messages with the customer (emails sent by the platform and logged calls or notes)."""

    __tablename__ = "communications"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    direction: Mapped[str] = mapped_column(String(10))  # out, in, note
    channel: Mapped[str] = mapped_column(String(10))  # email, phone, sms, note
    subject: Mapped[str | None] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    to_address: Mapped[str | None] = mapped_column(String(320))
    status: Mapped[str] = mapped_column(String(20), default="logged")  # draft, sent, logged, failed
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Crew(Base):
    __tablename__ = "crews"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    sqft_per_day: Mapped[float] = mapped_column(Float, default=500.0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Installation(Base):
    __tablename__ = "installations"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    crew_id: Mapped[str] = mapped_column(ForeignKey("crews.id"))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="scheduled")  # scheduled, in_progress, completed, cancelled
    created_by: Mapped[str] = mapped_column(String(320))


class MaterialOrder(Base):
    __tablename__ = "material_orders"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"))
    revision_id: Mapped[str] = mapped_column(ForeignKey("product_revisions.id"))
    units: Mapped[int] = mapped_column(Integer)  # cartons, boxes, rolls
    status: Mapped[str] = mapped_column(String(20), default="reserved")  # reserved, ordered, delivered, cancelled
    supplier: Mapped[str | None] = mapped_column(String(120))
    cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Invoice(Base):
    """Payment milestones from the accepted proposal (deposit, materials delivered, completion)."""

    __tablename__ = "invoices"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    proposal_id: Mapped[str] = mapped_column(ForeignKey("proposals.id"))
    milestone: Mapped[str] = mapped_column(String(80))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    due_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, sent, paid, void
    paid_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class JobCost(Base):
    """Actual costs, for job costing and quote-versus-actual launch metrics."""

    __tablename__ = "job_costs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    category: Mapped[str] = mapped_column(String(20))  # material, labor, subcontract, disposal, other
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    quantity_sqft: Mapped[float | None] = mapped_column(Float)  # material actually installed
    note: Mapped[str | None] = mapped_column(String(300))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("tenant_id", "dedupe_key", name="uq_notification"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), index=True)
    homeowner_id: Mapped[str | None] = mapped_column(ForeignKey("homeowners.id"), index=True)
    rule: Mapped[str] = mapped_column(String(40))
    audience: Mapped[str] = mapped_column(String(20))  # company, homeowner, admin
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    dedupe_key: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
