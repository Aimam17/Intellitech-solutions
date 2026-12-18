"""Versioned request/response schemas for the control API."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

SCHEMA_VERSION = 1


class BrandIn(BaseModel):
    name: str
    slug: str = Field(pattern=r"^[a-z0-9-]{2,60}$")
    tags: list[str]
    active: bool = False
    monetized: bool = True



class AccountIn(BaseModel):
    brand_id: str
    platform: str = Field(pattern=r"^(youtube|tiktok|instagram|facebook)$")
    handle: str
    publish_mode: str = Field(default="manual", pattern=r"^(api|scheduler|manual)$")
    authorized: bool = False
    daily_limit: int = 3
    credentials_ref: str | None = None
    format_rules: dict = {}



class AccountPatch(BaseModel):
    authorized: bool | None = None
    kill_switch: bool | None = None
    daily_limit: int | None = None
    publish_mode: str | None = Field(default=None, pattern=r"^(api|scheduler|manual)$")
    by: str



class CreatorIn(BaseModel):
    name: str
    status: str = "watchlist"
    twitch_user_id: str | None = None
    kick_channel: str | None = None
    youtube_channel_id: str | None = None
    tags: list[str] = []
    notes: str | None = None



class RightIn(BaseModel):
    creator_id: str
    platforms: list[str]
    commercial_use: bool = False
    campaign_use: bool = False
    ai_editing_allowed: bool = True
    third_party_clearances: list[str] = []
    starts_on: date
    expires_on: date | None = None
    evidence_ref: str = Field(min_length=3, description="Where the signed agreement is stored")
    evidence_sha256: str | None = None
    royalty_pct: Decimal = Decimal("0")
    restrictions: dict = {}
    recorded_by: str



class DisputeIn(BaseModel):
    by: str
    claim: str



class ReviewIn(BaseModel):
    reviewer: str
    approve: bool
    checks: dict = Field(default_factory=dict, description="context_ok, quote_verified, rights_ok must be true to approve")
    notes: str | None = None
    review_seconds: int | None = None



class ManualConfirm(BaseModel):
    url: str
    platform_id: str | None = None
    by: str



class MetricIn(BaseModel):
    age_bucket: str = Field(pattern=r"^(1h|6h|24h|72h|7d)$")
    views: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    follows: int | None = None
    avg_view_pct: float | None = None



class CampaignIn(BaseModel):
    name: str
    marketplace: str
    external_ref: str | None = None
    creator_id: str | None = None
    platforms: list[str] = []
    regions: list[str] = []
    ai_editing_allowed: bool = False
    disclosure_text: str | None = None
    brief: dict = {}
    rate_per_1k: Decimal
    fee_pct: Decimal = Decimal("0")
    per_post_cap: Decimal | None = None
    budget_total: Decimal | None = None
    min_payout: Decimal | None = None
    validation_days: int = 7
    payment_method: str | None = None
    auto_submit_permitted: bool = False



class CampaignPatch(BaseModel):
    status: str | None = Field(default=None, pattern=r"^(discovered|reviewed|enrolled|paused|closed)$")
    terms_checked_on: date | None = None
    by: str



class SubmissionPatch(BaseModel):
    status: str = Field(pattern=r"^(submitted|approved|rejected|settled)$")
    verified_views: int | None = None
    rejection_reason: str | None = None
    by: str



class PayoutIn(BaseModel):
    amount: Decimal
    received_on: date
    reference: str | None = None



class KillSwitch(BaseModel):
    enabled: bool
    reason: str
    by: str



class CostIn(BaseModel):
    category: str = Field(pattern=r"^(vps|gpu|ai_api|storage|tools|domain|other)$")
    amount: Decimal
    note: str | None = None
