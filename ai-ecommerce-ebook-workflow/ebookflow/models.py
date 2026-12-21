"""Data model. Every row carries tenant_id (the studio), and every creative or commercial record links back to one
story id, so assets, editions, SKUs, listings, production costs and sales can be traced to the story they came from.

Design rules the schema makes visible:
- Every asset has a rights record (AssetRight): where it came from, under which licence, and whether commercial
  use is allowed. Nothing without one can pass QA.
- Editorial approvals are versioned (EditorialApproval.story_version); editing a story after approval needs a new
  approval before anything is published.
- Customers are adults (parents, educators). The store collects no child data: orders hold the buyer's email only,
  for delivery, and it is erased after the retention period.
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

from ebookflow.db import Base


def _id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


MONEY = Numeric(12, 2)


# ---------------------------------------------------------------------------------------------- platform
class JobStatus(str, enum.Enum):
    pending = "pending"
    running = "running"
    waiting_approval = "waiting_approval"
    succeeded = "succeeded"
    failed = "failed"  # will retry
    dead = "dead"  # gave up: dead-letter, needs a person


class ApprovalStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class Tenant(Base):
    """A publishing studio (the founder's own imprint first; author-SaaS customers later)."""

    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    imprint: Mapped[str] = mapped_column(String(200), default="")  # publisher name on books and listings
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_membership"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    role: Mapped[str] = mapped_column(String(20))  # viewer, producer, editor, publisher, owner
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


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
    story_id: Mapped[str | None] = mapped_column(ForeignKey("stories.id"), index=True)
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
    amount_usd: Mapped[Decimal | None] = mapped_column(MONEY)  # money it commits, if any
    status: Mapped[ApprovalStatus] = mapped_column(Enum(ApprovalStatus), default=ApprovalStatus.pending)
    requested_by: Mapped[str] = mapped_column(String(320))
    required_role: Mapped[str] = mapped_column(String(40), default="publisher")
    decided_by: Mapped[str | None] = mapped_column(String(320))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    actor: Mapped[str] = mapped_column(String(320))
    action: Mapped[str] = mapped_column(String(80))
    entity_type: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(64), index=True)
    correlation_id: Mapped[str | None] = mapped_column(String(32))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Task(Base):
    """Work for a person: manual KDP upload, rights questions, QA failures, reorder reviews."""

    __tablename__ = "tasks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    story_id: Mapped[str | None] = mapped_column(ForeignKey("stories.id"))
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    assignee: Mapped[str | None] = mapped_column(String(320))
    due_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="open")
    closed_by: Mapped[str | None] = mapped_column(String(320))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Spend(Base):
    """Every paid call (model, image, voice, video, print, ads) with the agent and story it was for. Budgets and
    per-story production cost both come from here."""

    __tablename__ = "spend"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    agent: Mapped[str] = mapped_column(String(40), index=True)
    story_id: Mapped[str | None] = mapped_column(ForeignKey("stories.id"), index=True)
    provider: Mapped[str] = mapped_column(String(40))
    purpose: Mapped[str] = mapped_column(String(60))
    units: Mapped[float] = mapped_column(Float, default=0)  # tokens, images, characters, seconds...
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 5))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


# ---------------------------------------------------------------------------------------------- research
class TrendImport(Base):
    """A data file a person uploaded from an authorized source (KDP report, Google/Pinterest Trends export, Shopify
    analytics, an Amazon category report from an account the studio owns). No scraping."""

    __tablename__ = "trend_imports"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    source: Mapped[str] = mapped_column(String(40))  # google_trends, pinterest_trends, kdp_report, shopify, amazon_category, social, seasonal, feedback
    filename: Mapped[str] = mapped_column(String(255))
    authorization: Mapped[str] = mapped_column(String(300))  # how the studio is allowed to use this data
    rows: Mapped[int] = mapped_column(Integer, default=0)
    imported_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TrendSignal(Base):
    __tablename__ = "trend_signals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    import_id: Mapped[str | None] = mapped_column(ForeignKey("trend_imports.id"))
    source: Mapped[str] = mapped_column(String(40))
    topic: Mapped[str] = mapped_column(String(200), index=True)
    metric: Mapped[str] = mapped_column(String(40))  # interest, growth, competition, units, revenue, rating, season
    value: Mapped[float] = mapped_column(Float)
    period: Mapped[str | None] = mapped_column(String(20))  # e.g. 2026-11 or 2026-W48
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class StoryIdea(Base):
    """A proposed story with its weighted opportunity score, the evidence behind it and a cost estimate."""

    __tablename__ = "story_ideas"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    topic: Mapped[str] = mapped_column(String(200), index=True)
    premise: Mapped[str] = mapped_column(Text, default="")
    age_band: Mapped[str] = mapped_column(String(10), default="3-6")
    franchise_id: Mapped[str | None] = mapped_column(ForeignKey("franchises.id"))
    sequel_of: Mapped[str | None] = mapped_column(ForeignKey("stories.id", use_alter=True, name="fk_idea_sequel_of"))
    origin: Mapped[str] = mapped_column(String(20), default="trend")  # trend, feedback, staff
    factors: Mapped[dict] = mapped_column(JSON, default=dict)  # demand, competition, growth, profitability, seasonality, brand (0-100)
    score: Mapped[float] = mapped_column(Float, default=0)
    band: Mapped[str] = mapped_column(String(20), default="deprioritize")  # prioritize >=80, investigate 65-79
    evidence: Mapped[list] = mapped_column(JSON, default=list)  # [{source, metric, value, period, import_id}]
    estimated_cost_usd: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("50"))
    checks: Mapped[dict] = mapped_column(JSON, default=dict)  # {rights: [...problems], safety: [...problems]}
    status: Mapped[str] = mapped_column(String(20), default="proposed")  # proposed, approved, rejected, blocked
    decided_by: Mapped[str | None] = mapped_column(String(320))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- creative
class Franchise(Base):
    __tablename__ = "franchises"
    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_franchise"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    theme: Mapped[str] = mapped_column(String(100), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    style_guide: Mapped[dict] = mapped_column(JSON, default=dict)  # palette, line style, lighting, typography
    trademark_checked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Character(Base):
    """Character bible entry: the single source of truth for how a character looks and behaves across books and
    videos. Reference images are assets; prompts reuse this record so the character stays consistent."""

    __tablename__ = "characters"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    franchise_id: Mapped[str] = mapped_column(ForeignKey("franchises.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    bible: Mapped[dict] = mapped_column(JSON, default=dict)  # species, appearance, colors, proportions, clothing, personality, environments, never
    reference_asset_ids: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)
    approved_by: Mapped[str | None] = mapped_column(String(320))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Story(Base):
    """One story and everything made from it. ``state`` follows the production state machine (pipeline.py)."""

    __tablename__ = "stories"
    __table_args__ = (UniqueConstraint("tenant_id", "slug", name="uq_story_slug"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    idea_id: Mapped[str | None] = mapped_column(ForeignKey("story_ideas.id"))
    franchise_id: Mapped[str | None] = mapped_column(ForeignKey("franchises.id"))
    title: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(120))
    category: Mapped[str] = mapped_column(String(80), default="")  # e.g. bedtime animals; used in optimization
    age_band: Mapped[str] = mapped_column(String(10), default="3-6")
    state: Mapped[str] = mapped_column(String(30), default="IDEA_APPROVED", index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)  # bumps on every manuscript or art change
    synopsis: Mapped[str] = mapped_column(Text, default="")
    objectives: Mapped[list] = mapped_column(JSON, default=list)  # educational objectives
    character_ids: Mapped[list] = mapped_column(JSON, default=list)
    narration_script: Mapped[str] = mapped_column(Text, default="")
    sequel_ideas: Mapped[list] = mapped_column(JSON, default=list)
    # Disclosure facts (KDP asks about AI-generated text, images and translations).
    ai_generated_text: Mapped[bool] = mapped_column(Boolean, default=True)
    ai_generated_images: Mapped[bool] = mapped_column(Boolean, default=True)
    human_contribution: Mapped[str] = mapped_column(Text, default="")  # what people wrote, chose and changed
    manuscript_approved_by: Mapped[str | None] = mapped_column(String(320))
    manuscript_approved_version: Mapped[int | None] = mapped_column(Integer)
    budget_usd: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("50"))
    created_by: Mapped[str] = mapped_column(String(320))
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class StoryPage(Base):
    __tablename__ = "story_pages"
    __table_args__ = (UniqueConstraint("story_id", "number", name="uq_story_page"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    story_id: Mapped[str] = mapped_column(ForeignKey("stories.id"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    scene: Mapped[str] = mapped_column(Text, default="")  # what the illustration shows
    character_ids: Mapped[list] = mapped_column(JSON, default=list)
    environment: Mapped[str] = mapped_column(String(120), default="")
    alt_text: Mapped[str] = mapped_column(Text, default="")
    illustration_asset_id: Mapped[str | None] = mapped_column(ForeignKey("assets.id"))
    motion: Mapped[str] = mapped_column(String(20), default="zoom_in")  # zoom_in, zoom_out, pan_left, pan_right, generated


class Asset(Base):
    __tablename__ = "assets"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    story_id: Mapped[str | None] = mapped_column(ForeignKey("stories.id"), index=True)
    character_id: Mapped[str | None] = mapped_column(ForeignKey("characters.id"))
    # reference, illustration, cover, narration, music, captions, video, promo, epub, pdf, print_interior,
    # print_cover, bundle, report
    kind: Mapped[str] = mapped_column(String(30), index=True)
    storage_key: Mapped[str] = mapped_column(String(500))
    mime_type: Mapped[str] = mapped_column(String(100))
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration_s: Mapped[float | None] = mapped_column(Float)
    story_version: Mapped[int | None] = mapped_column(Integer)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AssetRight(Base):
    """Provenance and commercial rights for one asset."""

    __tablename__ = "asset_rights"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), unique=True)
    origin: Mapped[str] = mapped_column(String(20))  # generated, licensed, original, commissioned, derived
    provider: Mapped[str] = mapped_column(String(80), default="")  # e.g. openai, elevenlabs, studio
    model: Mapped[str] = mapped_column(String(120), default="")
    license_ref: Mapped[str] = mapped_column(String(300), default="")  # contract, licence id or provider terms URL
    commercial_use: Mapped[bool] = mapped_column(Boolean, default=False)
    attribution: Mapped[str] = mapped_column(String(300), default="")
    prompt_sha256: Mapped[str | None] = mapped_column(String(64))
    source_asset_ids: Mapped[list] = mapped_column(JSON, default=list)  # what it was derived from
    recorded_by: Mapped[str] = mapped_column(String(320))
    verified_by: Mapped[str | None] = mapped_column(String(320))  # person who checked a licence for licensed assets
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class QAReport(Base):
    __tablename__ = "qa_reports"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    story_id: Mapped[str] = mapped_column(ForeignKey("stories.id"), index=True)
    story_version: Mapped[int] = mapped_column(Integer)
    checks: Mapped[list] = mapped_column(JSON, default=list)  # [{name, status: pass|warn|fail, detail}]
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class EditorialApproval(Base):
    """A person's sign-off on one version of a story: manuscript, final book, final video."""

    __tablename__ = "editorial_approvals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    story_id: Mapped[str] = mapped_column(ForeignKey("stories.id"), index=True)
    story_version: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))  # manuscript, book, video
    decision: Mapped[str] = mapped_column(String(20))  # approved, changes_requested, rejected
    reviewer: Mapped[str] = mapped_column(String(320))
    checklist: Mapped[dict] = mapped_column(JSON, default=dict)
    notes: Mapped[str] = mapped_column(Text, default="")
    qa_report_id: Mapped[str | None] = mapped_column(ForeignKey("qa_reports.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Edition(Base):
    """A rendered deliverable of one story version: epub, pdf, print interior + cover, video, promo, bundle."""

    __tablename__ = "editions"
    __table_args__ = (UniqueConstraint("story_id", "format", "story_version", name="uq_edition"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    story_id: Mapped[str] = mapped_column(ForeignKey("stories.id"), index=True)
    story_version: Mapped[int] = mapped_column(Integer)
    format: Mapped[str] = mapped_column(String(20))  # epub, pdf, print, video, promo, activity, bundle
    asset_ids: Mapped[list] = mapped_column(JSON, default=list)
    validation: Mapped[dict] = mapped_column(JSON, default=dict)  # {ok, errors, warnings, tool}
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- commerce
class Product(Base):
    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("tenant_id", "sku", name="uq_sku"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    sku: Mapped[str] = mapped_column(String(80))
    # ebook, video, book_video_bundle, paperback, activity, audiobook, complete_bundle, collection, membership, license
    format: Mapped[str] = mapped_column(String(30))
    story_ids: Mapped[list] = mapped_column(JSON, default=list)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text, default="")
    price: Mapped[Decimal] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    digital: Mapped[bool] = mapped_column(Boolean, default=True)
    components: Mapped[list] = mapped_column(JSON, default=list)  # edition formats delivered: ["epub", "pdf", "video"]
    unit_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))  # printing etc. per unit
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, active, paused, archived
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MarketplaceListing(Base):
    __tablename__ = "marketplace_listings"
    __table_args__ = (UniqueConstraint("product_id", "channel", name="uq_listing"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20))  # shopify, kdp
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, package_ready, pending_review, live, paused
    external_id: Mapped[str | None] = mapped_column(String(120))  # Shopify product GID or ASIN
    story_version: Mapped[int | None] = mapped_column(Integer)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, default=dict)  # title, subtitle, keywords, categories...
    ai_disclosure: Mapped[dict] = mapped_column(JSON, default=dict)  # {text, images, translations: generated|assisted|none}
    kdp_select: Mapped[bool] = mapped_column(Boolean, default=False)
    royalty_option: Mapped[str | None] = mapped_column(String(5))  # 35 or 70 (KDP e-books)
    published_by: Mapped[str | None] = mapped_column(String(320))
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (UniqueConstraint("tenant_id", "channel", "external_id", name="uq_order"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20))  # shopify (KDP sales arrive as royalty reports)
    external_id: Mapped[str] = mapped_column(String(120))
    name: Mapped[str] = mapped_column(String(40), default="")  # e.g. #1001
    buyer_email: Mapped[str | None] = mapped_column(String(320))  # adult purchaser, for delivery only; erased later
    shipping: Mapped[dict] = mapped_column(JSON, default=dict)  # only for physical items; erased with the email
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    subtotal: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    discounts: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    fees: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    status: Mapped[str] = mapped_column(String(20), default="paid")  # paid, partially_refunded, refunded, cancelled
    acquisition: Mapped[dict] = mapped_column(JSON, default=dict)  # utm source/medium/campaign, discount code
    placed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    erased_at: Mapped[datetime | None] = mapped_column(DateTime)


class OrderLine(Base):
    __tablename__ = "order_lines"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    external_id: Mapped[str] = mapped_column(String(120))
    product_id: Mapped[str | None] = mapped_column(ForeignKey("products.id"))
    sku: Mapped[str] = mapped_column(String(80))
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    unit_price: Mapped[Decimal] = mapped_column(MONEY)
    fulfillment: Mapped[str] = mapped_column(String(20), default="pending")  # pending, delivered, printing, shipped, failed, refunded
    print_job_id: Mapped[str | None] = mapped_column(String(120))
    print_cost: Mapped[Decimal | None] = mapped_column(MONEY)


class DownloadGrant(Base):
    __tablename__ = "download_grants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    order_line_id: Mapped[str] = mapped_column(ForeignKey("order_lines.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    downloads: Mapped[int] = mapped_column(Integer, default=0)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Refund(Base):
    __tablename__ = "refunds"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    reason: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, approved, issued, recorded, declined
    external_id: Mapped[str | None] = mapped_column(String(120))
    requested_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CustomerMessage(Base):
    """Support conversations with buyers (adults). Agents draft replies; a person sends them."""

    __tablename__ = "customer_messages"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"))
    direction: Mapped[str] = mapped_column(String(10))  # in, out
    email: Mapped[str] = mapped_column(String(320))
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    intent: Mapped[str | None] = mapped_column(String(40))  # download_help, refund_request, print_status, other
    status: Mapped[str] = mapped_column(String(20), default="received")  # received, draft, pending_approval, sent
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Supplier(Base):
    __tablename__ = "suppliers"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(20))  # print_on_demand, offset, merchandise
    lead_time_days: Mapped[int] = mapped_column(Integer, default=14)
    contact_email: Mapped[str | None] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class InventoryItem(Base):
    """Stocked physical goods only. Print-on-demand and digital products have no stock."""

    __tablename__ = "inventory"
    __table_args__ = (UniqueConstraint("tenant_id", "product_id", name="uq_inventory"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"))
    supplier_id: Mapped[str] = mapped_column(ForeignKey("suppliers.id"))
    on_hand: Mapped[int] = mapped_column(Integer, default=0)
    on_order: Mapped[int] = mapped_column(Integer, default=0)
    safety_stock: Mapped[int] = mapped_column(Integer, default=25)
    lead_time_days: Mapped[int | None] = mapped_column(Integer)  # overrides the supplier's
    unit_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    min_order_qty: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    supplier_id: Mapped[str] = mapped_column(ForeignKey("suppliers.id"))
    lines: Mapped[list] = mapped_column(JSON, default=list)  # [{product_id, sku, quantity, unit_cost}]
    total: Mapped[Decimal] = mapped_column(MONEY)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, approved, sent, received, cancelled
    rationale: Mapped[dict] = mapped_column(JSON, default=dict)  # reorder-point arithmetic shown to the approver
    idempotency_key: Mapped[str] = mapped_column(String(120), unique=True)
    approved_by: Mapped[str | None] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------------------------- finance & marketing
class RoyaltyImport(Base):
    __tablename__ = "royalty_imports"
    __table_args__ = (UniqueConstraint("tenant_id", "sha256", name="uq_royalty_file"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20), default="kdp")
    filename: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64))
    period: Mapped[str] = mapped_column(String(20))
    rows: Mapped[int] = mapped_column(Integer, default=0)
    unmatched: Mapped[list] = mapped_column(JSON, default=list)  # rows whose ASIN/ISBN has no listing
    imported_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SalesMetric(Base):
    """Daily sales per SKU and channel. Shopify orders and KDP royalty reports both land here."""

    __tablename__ = "sales_metrics"
    __table_args__ = (UniqueConstraint("tenant_id", "day", "channel", "sku", "source_ref", name="uq_sales"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    channel: Mapped[str] = mapped_column(String(20))
    sku: Mapped[str] = mapped_column(String(80))
    product_id: Mapped[str | None] = mapped_column(ForeignKey("products.id"))
    story_ids: Mapped[list] = mapped_column(JSON, default=list)
    units: Mapped[int] = mapped_column(Integer, default=0)
    gross: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))  # retail value
    net: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))  # what the studio receives (royalty or revenue less fees)
    direct_cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))  # printing, delivery
    refunds: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    source_ref: Mapped[str] = mapped_column(String(80), default="")  # order id or royalty import id
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MarketingCampaign(Base):
    __tablename__ = "marketing_campaigns"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    channel: Mapped[str] = mapped_column(String(30))  # amazon_ads, instagram, facebook, pinterest, tiktok, youtube, google_ads, email
    name: Mapped[str] = mapped_column(String(200))
    product_ids: Mapped[list] = mapped_column(JSON, default=list)
    audience: Mapped[dict] = mapped_column(JSON, default=dict)  # adults only: parents, educators, gift buyers
    creative: Mapped[dict] = mapped_column(JSON, default=dict)  # headline, body, asset ids
    daily_budget: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    total_budget: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    spend_to_date: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    attributed_revenue: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    utm_campaign: Mapped[str] = mapped_column(String(80), default="")
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft, pending_approval, active, paused, ended
    approved_by: Mapped[str | None] = mapped_column(String(320))
    starts_on: Mapped[date | None] = mapped_column(Date)
    ends_on: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Report(Base):
    __tablename__ = "reports"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # trend_top10, weekly_performance, optimization
    period: Mapped[str] = mapped_column(String(20))
    body: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
