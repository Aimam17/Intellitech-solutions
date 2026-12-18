"""Data model (proposal section 10): source & rights, discovery, commercial, production, distribution, operations."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from clipflow.shared.database import Base

SCHEMA_VERSION = 1


def _id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


Money = Numeric(14, 4)


# ------------------------------------------------------------------ brands and accounts
class Brand(Base):
    __tablename__ = "brands"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(60), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=False)  # launch in stages
    tags: Mapped[list] = mapped_column(JSON, default=list)  # content tags this brand covers, e.g. ["irl"]
    monetized: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (UniqueConstraint("platform", "handle", name="uq_account"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    brand_id: Mapped[str] = mapped_column(ForeignKey("brands.id"), index=True)
    platform: Mapped[str] = mapped_column(String(20))  # youtube / tiktok / instagram / facebook
    handle: Mapped[str] = mapped_column(String(120))
    authorized: Mapped[bool] = mapped_column(Boolean, default=False)  # OAuth / publishing access verified
    publish_mode: Mapped[str] = mapped_column(String(20), default="manual")  # api / scheduler / manual
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False)
    daily_limit: Mapped[int] = mapped_column(Integer, default=3)
    credentials_ref: Mapped[str | None] = mapped_column(String(200))  # secret name, never the secret
    format_rules: Mapped[dict] = mapped_column(JSON, default=dict)  # max_seconds, title_max, hashtags...


# ------------------------------------------------------------------ source and rights
class Creator(Base):
    __tablename__ = "creators"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="watchlist")  # watchlist/contacted/licensed/declined
    twitch_user_id: Mapped[str | None] = mapped_column(String(40), index=True)
    kick_channel: Mapped[str | None] = mapped_column(String(80))
    youtube_channel_id: Mapped[str | None] = mapped_column(String(80))
    tags: Mapped[list] = mapped_column(JSON, default=list)  # e.g. ["irl"], ["podcast"], ["gta"]
    baseline: Mapped[dict] = mapped_column(JSON, default=dict)  # rolling chat/viewer baselines
    notes: Mapped[str | None] = mapped_column(Text)


class ContentRight(Base):
    """Written license for a creator's footage. No rights evidence, no publication."""

    __tablename__ = "content_rights"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    creator_id: Mapped[str] = mapped_column(ForeignKey("creators.id"), index=True)
    platforms: Mapped[list] = mapped_column(JSON, default=list)  # where clips may be published
    commercial_use: Mapped[bool] = mapped_column(Boolean, default=False)
    campaign_use: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_editing_allowed: Mapped[bool] = mapped_column(Boolean, default=True)
    third_party_clearances: Mapped[list] = mapped_column(JSON, default=list)  # e.g. ["rockstar_gta_commercial"]
    starts_on: Mapped[date] = mapped_column(Date)
    expires_on: Mapped[date | None] = mapped_column(Date)
    evidence_ref: Mapped[str] = mapped_column(String(500))  # signed agreement location
    evidence_sha256: Mapped[str | None] = mapped_column(String(64))
    royalty_pct: Mapped[Decimal] = mapped_column(Numeric(6, 3), default=Decimal("0"))
    status: Mapped[str] = mapped_column(String(20), default="active")  # active / revoked / disputed
    restrictions: Mapped[dict] = mapped_column(JSON, default=dict)  # prohibited_edits, notes
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SourceFeed(Base):
    __tablename__ = "source_feeds"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    creator_id: Mapped[str] = mapped_column(ForeignKey("creators.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # twitch / kick / youtube / creator_upload / rtmp
    external_id: Mapped[str | None] = mapped_column(String(120))
    right_id: Mapped[str | None] = mapped_column(ForeignKey("content_rights.id"))
    live: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class SourceVideo(Base):
    __tablename__ = "source_videos"
    __table_args__ = (UniqueConstraint("sha256", name="uq_source_hash"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    creator_id: Mapped[str] = mapped_column(ForeignKey("creators.id"), index=True)
    right_id: Mapped[str] = mapped_column(ForeignKey("content_rights.id"))
    feed_id: Mapped[str | None] = mapped_column(ForeignKey("source_feeds.id"))
    title: Mapped[str] = mapped_column(String(300), default="")
    storage_key: Mapped[str] = mapped_column(String(500))
    sha256: Mapped[str] = mapped_column(String(64))
    duration_s: Mapped[float | None] = mapped_column(Float)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    transcript: Mapped[list | None] = mapped_column(JSON)  # [{start, end, text, speaker?}]
    chat_signal: Mapped[list | None] = mapped_column(JSON)  # [{t, messages, viewers?}] per interval
    status: Mapped[str] = mapped_column(String(20), default="received")  # received/analyzed/expired/blocked
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ------------------------------------------------------------------ discovery
class SignalSnapshot(Base):
    __tablename__ = "signal_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    creator_id: Mapped[str] = mapped_column(ForeignKey("creators.id"), index=True)
    source: Mapped[str] = mapped_column(String(30))  # twitch_chat / twitch_clip / viewers / trend
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    value: Mapped[float] = mapped_column(Float)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    creator_id: Mapped[str] = mapped_column(ForeignKey("creators.id"), index=True)
    source_video_id: Mapped[str | None] = mapped_column(ForeignKey("source_videos.id"))
    start_s: Mapped[float] = mapped_column(Float)
    end_s: Mapped[float] = mapped_column(Float)
    context_start_s: Mapped[float] = mapped_column(Float)
    context_end_s: Mapped[float] = mapped_column(Float)
    triggers: Mapped[list] = mapped_column(JSON, default=list)
    confidence: Mapped[float] = mapped_column(Float)
    transcript_excerpt: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    detector_version: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ClipCandidate(Base):
    """The unit that moves through the state machine (see shared/states.py)."""

    __tablename__ = "clip_candidates"
    __table_args__ = (UniqueConstraint("event_id", name="uq_candidate_event"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"))
    creator_id: Mapped[str] = mapped_column(ForeignKey("creators.id"), index=True)
    right_id: Mapped[str | None] = mapped_column(ForeignKey("content_rights.id"))
    brand_id: Mapped[str | None] = mapped_column(ForeignKey("brands.id"))
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id"))
    state: Mapped[str] = mapped_column(String(30), default="discovered", index=True)
    blocked_reason: Mapped[str | None] = mapped_column(Text)
    features: Mapped[dict] = mapped_column(JSON, default=dict)
    missing_features: Mapped[list] = mapped_column(JSON, default=list)
    score: Mapped[float | None] = mapped_column(Float)
    score_breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    priority: Mapped[str | None] = mapped_column(String(10))  # high / review / defer
    lane: Mapped[str] = mapped_column(String(10), default="proven")  # proven / explore
    expected_contribution: Mapped[Decimal | None] = mapped_column(Money)
    assessment: Mapped[dict] = mapped_column(JSON, default=dict)  # model judgment (stands_alone, hook...)
    model_version: Mapped[str | None] = mapped_column(String(80))
    strategy_version: Mapped[int | None] = mapped_column(Integer)
    dedupe_of: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


# ------------------------------------------------------------------ commercial
class Campaign(Base):
    __tablename__ = "campaigns"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(200))
    marketplace: Mapped[str] = mapped_column(String(60))  # e.g. whop
    external_ref: Mapped[str | None] = mapped_column(String(300))
    creator_id: Mapped[str | None] = mapped_column(ForeignKey("creators.id"))
    status: Mapped[str] = mapped_column(String(20), default="discovered")  # discovered/reviewed/enrolled/paused/closed
    platforms: Mapped[list] = mapped_column(JSON, default=list)
    regions: Mapped[list] = mapped_column(JSON, default=list)
    ai_editing_allowed: Mapped[bool] = mapped_column(Boolean, default=False)
    disclosure_text: Mapped[str | None] = mapped_column(String(200))
    brief: Mapped[dict] = mapped_column(JSON, default=dict)  # required_messaging, prohibited_edits, min_s, max_s, hashtags
    rate_per_1k: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    fee_pct: Mapped[Decimal] = mapped_column(Numeric(6, 3), default=Decimal("0"))
    per_post_cap: Mapped[Decimal | None] = mapped_column(Money)
    budget_total: Mapped[Decimal | None] = mapped_column(Money)
    budget_remaining: Mapped[Decimal | None] = mapped_column(Money)
    min_payout: Mapped[Decimal | None] = mapped_column(Money)
    validation_days: Mapped[int] = mapped_column(Integer, default=7)
    payment_method: Mapped[str | None] = mapped_column(String(60))
    auto_submit_permitted: Mapped[bool] = mapped_column(Boolean, default=False)
    terms_checked_on: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Submission(Base):
    __tablename__ = "submissions"
    __table_args__ = (UniqueConstraint("campaign_id", "publication_id", name="uq_submission"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id"), index=True)
    publication_id: Mapped[str] = mapped_column(ForeignKey("publications.id"))
    status: Mapped[str] = mapped_column(String(20), default="prepared")  # prepared/submitted/approved/rejected/settled
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    verified_views: Mapped[int | None] = mapped_column(Integer)
    payable_amount: Mapped[Decimal | None] = mapped_column(Money)
    rejection_reason: Mapped[str | None] = mapped_column(Text)


class Payout(Base):
    __tablename__ = "payouts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(Money)
    received_on: Mapped[date] = mapped_column(Date)
    reference: Mapped[str | None] = mapped_column(String(200))


# ------------------------------------------------------------------ production
class RenderedClip(Base):
    __tablename__ = "rendered_clips"
    __table_args__ = (UniqueConstraint("candidate_id", "version", name="uq_clip_version"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("clip_candidates.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    template: Mapped[str] = mapped_column(String(40))
    source_intervals: Mapped[list] = mapped_column(JSON)  # [[start_s, end_s]] of the source used
    storage_key: Mapped[str] = mapped_column(String(500))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    phash: Mapped[str | None] = mapped_column(String(32))
    duration_s: Mapped[float] = mapped_column(Float)
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    hashtags: Mapped[list] = mapped_column(JSON, default=list)
    disclosure: Mapped[str | None] = mapped_column(String(200))
    qc: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="qc")  # qc / awaiting_review / approved / rejected
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class QCReview(Base):
    __tablename__ = "qc_reviews"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    clip_id: Mapped[str] = mapped_column(ForeignKey("rendered_clips.id"), index=True)
    reviewer: Mapped[str] = mapped_column(String(120))
    decision: Mapped[str] = mapped_column(String(10))  # approve / reject
    checks: Mapped[dict] = mapped_column(JSON, default=dict)  # context_ok, quote_verified, destination_ok...
    notes: Mapped[str | None] = mapped_column(Text)
    review_seconds: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ------------------------------------------------------------------ distribution
class Publication(Base):
    __tablename__ = "publications"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_pub_idem"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    clip_id: Mapped[str] = mapped_column(ForeignKey("rendered_clips.id"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id"))
    # approved -> scheduled -> submitting -> published -> verified -> monitoring | manual_pending | failed | taken_down
    state: Mapped[str] = mapped_column(String(20), default="approved", index=True)
    platform_id: Mapped[str | None] = mapped_column(String(120))
    url: Mapped[str | None] = mapped_column(String(500))
    asset_sha256: Mapped[str] = mapped_column(String(64))
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    last_error: Mapped[str | None] = mapped_column(Text)
    progress: Mapped[dict | None] = mapped_column(JSON)  # intermediate platform ids (e.g. Instagram container)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PerformanceMetric(Base):
    __tablename__ = "performance_metrics"
    __table_args__ = (UniqueConstraint("publication_id", "age_bucket", name="uq_metric_age"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    publication_id: Mapped[str] = mapped_column(ForeignKey("publications.id"), index=True)
    age_bucket: Mapped[str] = mapped_column(String(5))  # 1h / 6h / 24h / 72h / 7d
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    views: Mapped[int | None] = mapped_column(Integer)
    likes: Mapped[int | None] = mapped_column(Integer)
    comments: Mapped[int | None] = mapped_column(Integer)
    shares: Mapped[int | None] = mapped_column(Integer)
    follows: Mapped[int | None] = mapped_column(Integer)
    avg_view_pct: Mapped[float | None] = mapped_column(Float)  # retention; platform definitions differ
    source: Mapped[str] = mapped_column(String(20), default="api")  # api / manual


# ------------------------------------------------------------------ operations
class JobExecution(Base):
    __tablename__ = "job_executions"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_job_idem"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    type: Mapped[str] = mapped_column(String(60), index=True)
    bot: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending/running/succeeded/failed/dead
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict | None] = mapped_column(JSON)
    essential: Mapped[bool] = mapped_column(Boolean, default=True)  # nonessential jobs pause when budget is spent
    priority: Mapped[int] = mapped_column(Integer, default=5)
    idempotency_key: Mapped[str] = mapped_column(String(200))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_run_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    timeout_s: Mapped[int] = mapped_column(Integer, default=900)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class StrategyVersion(Base):
    __tablename__ = "strategy_versions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    allocations: Mapped[dict] = mapped_column(JSON)  # brand slug -> share of daily capacity
    explore_share: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(20), default="proposed")  # proposed / active / rejected / superseded
    major_change: Mapped[bool] = mapped_column(Boolean, default=False)
    rationale: Mapped[dict] = mapped_column(JSON, default=dict)
    approved_by: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OperationalCost(Base):
    __tablename__ = "operational_costs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(30), index=True)  # ai_api / gpu / storage / vps / tools / review
    amount: Mapped[Decimal] = mapped_column(Money)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    candidate_id: Mapped[str | None] = mapped_column(String(32))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class SystemFlag(Base):
    """Global switches: kill switch, budget pause."""

    __tablename__ = "system_flags"
    name: Mapped[str] = mapped_column(String(60), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str | None] = mapped_column(Text)
    set_by: Mapped[str | None] = mapped_column(String(120))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ReviewTask(Base):
    """Things a person must look at: sensitive content, manual uploads, disputes, takedown review."""

    __tablename__ = "review_tasks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    title: Mapped[str] = mapped_column(String(300))
    ref_type: Mapped[str | None] = mapped_column(String(40))
    ref_id: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(20), default="open")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class GpuTask(Base):
    """Work for the production (GPU) worker. Agents pull tasks over HTTPS and never hold DB or platform credentials."""

    __tablename__ = "gpu_tasks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    kind: Mapped[str] = mapped_column(String(20))  # render / transcribe
    job_id: Mapped[str] = mapped_column(ForeignKey("job_executions.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending/claimed/done/failed
    inputs: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    agent_id: Mapped[str | None] = mapped_column(String(80))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class GpuSession(Base):
    """One period an on-demand GPU pod was running, for cost tracking."""

    __tablename__ = "gpu_sessions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pod_id: Mapped[str] = mapped_column(String(80))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime)
    hourly_usd: Mapped[Decimal | None] = mapped_column(Money)
    cost_usd: Mapped[Decimal | None] = mapped_column(Money)


class WebhookMessage(Base):
    """Seen webhook message ids, for replay/duplicate protection."""

    __tablename__ = "webhook_messages"
    id: Mapped[str] = mapped_column(String(120), primary_key=True)
    source: Mapped[str] = mapped_column(String(30))
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(120))
    action: Mapped[str] = mapped_column(String(80), index=True)
    ref_type: Mapped[str | None] = mapped_column(String(40))
    ref_id: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
