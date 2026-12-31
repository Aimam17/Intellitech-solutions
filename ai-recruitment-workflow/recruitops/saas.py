"""SaaS packages for agencies: self-serve sign-up, email verification, platform approval, the free trial, the
onboarding form, package changes and AI budget top-ups.

Public routes live under ``/api/v1`` and every create needs an ``Idempotency-Key`` header: a retry with the same
key and body returns the same receipt; the same key with a different body is refused with 409.

A trial agency works with test data only (``sandbox``): candidate and client emails must be on example.com,
example.org, example.net or a ``.test`` domain. Live data needs a paid package and a completed onboarding form.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from recruitops import audit, plans
from recruitops import queue as q
from recruitops.auth import Principal, member, platform_admin
from recruitops.config import get_settings
from recruitops.db import get_session
from recruitops.models import (
    ApiIdempotency,
    Employer,
    LlmUsage,
    Membership,
    Requisition,
    Tenant,
    utcnow,
)

TRIAL_DAYS = 14
TRIAL_PACKAGE = "growth"
TERMS_VERSION = "2026-12-30"
EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
TEST_DOMAINS = ("example.com", "example.org", "example.net")
US_STATES = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY",
             "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
             "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR"}

public = APIRouter(prefix="/api/v1", tags=["v1"])
tenant_router = APIRouter(prefix="/tenants/{tenant_id}", tags=["packages"])
platform = APIRouter(prefix="/platform", tags=["platform"])
OWNER, VIEWER = member("owner"), member("viewer")


# ============================================================================================ idempotency
def idempotent(s: Session, scope: str, route: str, key: str | None, body: dict,
               create: Callable[[], tuple[int, dict]]) -> JSONResponse:
    """Run ``create`` once per (scope, route, key). The same key and body returns the stored response; the same key
    with another body is a 409."""
    if not key or not 8 <= len(key) <= 200:
        raise HTTPException(400, "send an Idempotency-Key header (8 to 200 characters) with every create")
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    found = s.scalar(select(ApiIdempotency).where(ApiIdempotency.scope == scope, ApiIdempotency.route == route,
                                                  ApiIdempotency.key == key))
    if found is not None:
        if found.digest != digest:
            raise HTTPException(409, "this Idempotency-Key was already used with a different request")
        return JSONResponse(found.response, status_code=found.status_code)
    status, response = create()
    try:
        with s.begin_nested():
            s.add(ApiIdempotency(scope=scope, route=route, key=key, digest=digest, status_code=status,
                                 response=response))
    except IntegrityError:  # a concurrent retry won: its writes stand, ours roll back with the request
        raise HTTPException(409, "this request is already being processed; retry it") from None
    return JSONResponse(response, status_code=status)


# ============================================================================================ test-data mode
def is_test_address(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].lower()
    return domain in TEST_DOMAINS or domain.endswith(".test") or any(domain.endswith("." + d) for d in TEST_DOMAINS)


def require_test_data(t: Tenant, *emails: str | None) -> None:
    """A trial agency may only hold test people. Refuse a real address while ``sandbox`` is on."""
    if t.sandbox and any(e and not is_test_address(e) for e in emails):
        raise HTTPException(403, "this agency is in its trial and works with test data only: use an address on "
                                 "example.com, example.org, example.net or a .test domain")


def refresh_sandbox(t: Tenant) -> None:
    """Live data unlocks once the agency pays (status active) and has completed onboarding."""
    if (t.settings or {}).get("demo"):
        return  # a demo agency holds invented people only, for good
    if t.sandbox and t.subscription_status == "active" and t.onboarded_at is not None:
        t.sandbox = False


# ============================================================================================ public: packages
@public.get("/packages")
def list_packages() -> dict:
    return {"packages": [plans.describe(name) for name in plans.PACKAGES],
            "note": "Proposed test prices, not confirmed pricing.", "trial_days": TRIAL_DAYS,
            "trial_package": TRIAL_PACKAGE}


# ============================================================================================ public: sign-up
class SignupIn(BaseModel):
    agency_name: str = Field(min_length=2, max_length=200)
    owner_name: str = Field(min_length=1, max_length=120)
    email: str = Field(pattern=EMAIL, max_length=254)
    package: str = Field(pattern="^(starter|growth|scale)$")
    accept_terms: bool
    phone: str | None = Field(default=None, max_length=40)
    website: str | None = Field(default=None, max_length=300)
    markets: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("agency_name", "owner_name", "email", mode="before")
    @classmethod
    def _trim(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("phone")
    @classmethod
    def _phone(cls, v):
        if v is None or not v.strip():
            return None
        digits = re.sub(r"\D", "", v)
        if not 7 <= len(digits) <= 15:
            raise ValueError("phone needs 7 to 15 digits")
        return v.strip()


def _slug(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "agency"
    return f"{base}-{secrets.token_hex(3)}"


def verify_token(tenant_id: str, email: str) -> str:
    return hmac.new(get_settings().portal_secret.encode(), f"agency-verify:{tenant_id}:{email.lower()}".encode(),
                    hashlib.sha256).hexdigest()


@public.post("/agencies", status_code=201)
def sign_up(body: SignupIn, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
            s: Session = Depends(get_session)) -> JSONResponse:
    if not body.accept_terms:
        raise HTTPException(422, "accept the terms of service to continue")

    def create() -> tuple[int, dict]:
        email = body.email.lower()
        t = Tenant(name=body.agency_name, slug=_slug(body.agency_name), plan=body.package,
                   subscription_status="pending_verification", sandbox=True, branding={"display_name": body.agency_name},
                   signup={"owner_name": body.owner_name, "owner_email": email, "phone": body.phone,
                           "website": body.website, "markets": [m[:80] for m in body.markets],
                           "package": body.package, "terms_version": TERMS_VERSION,
                           "terms_accepted_at": utcnow().isoformat()})
        s.add(t)
        s.flush()
        audit.record(s, t.id, "public", "agency.signed_up", "tenant", t.id, package=body.package)
        q.enqueue(s, tenant_id=t.id, type="intake.agency_verification", bot="intake",
                  idempotency_key=f"agency-verify:{t.id}", payload={"email": email})
        return 201, {"receipt_id": t.id, "status": "pending_verification",
                     "message": "Check your email to verify your address."}

    return idempotent(s, "public", "agencies", idempotency_key, body.model_dump(), create)


@public.get("/agencies/verify")
def verify_email(agency: str = Query(max_length=32), token: str = Query(max_length=64),
                 s: Session = Depends(get_session)) -> dict:
    t = s.get(Tenant, agency)
    email = (t.signup or {}).get("owner_email", "") if t else ""
    if t is None or not email or not hmac.compare_digest(verify_token(t.id, email), token):
        raise HTTPException(404, "this link is not valid")
    if t.subscription_status == "pending_verification":
        t.subscription_status = "pending_approval"
        t.signup = {**t.signup, "verified_at": utcnow().isoformat()}
        audit.record(s, t.id, "public", "agency.email_verified", "tenant", t.id)
    return {"status": t.subscription_status}


# ============================================================================================ platform approval
@platform.get("/agencies")
def list_signups(status: str = Query(default="pending_approval", pattern="^(pending_verification|pending_approval|trialing|paused|rejected)$"),
                 _: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> list[dict]:
    rows = s.scalars(select(Tenant).where(Tenant.subscription_status == status).order_by(Tenant.created_at))
    return [{"id": t.id, "name": t.name, "slug": t.slug, "package": plans.canonical(t.plan),
             "owner_email": (t.signup or {}).get("owner_email"), "signed_up_at": t.created_at.isoformat(),
             "trial_ends_at": t.trial_ends_at.isoformat() if t.trial_ends_at else None} for t in rows]


@platform.post("/agencies/{tenant_id}/approve")
def approve_signup(tenant_id: str, p: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> dict:
    t = s.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "agency not found")
    if t.subscription_status != "pending_approval":
        raise HTTPException(409, f"the agency is {t.subscription_status}; only verified sign-ups can be approved")
    owner = t.signup["owner_email"]
    t.plan, t.subscription_status, t.sandbox = TRIAL_PACKAGE, "trialing", True
    t.trial_ends_at = utcnow() + timedelta(days=TRIAL_DAYS)
    t.signup = {**t.signup, "approved_by": p.email, "approved_at": utcnow().isoformat()}
    if s.scalar(select(Membership).where(Membership.tenant_id == t.id, Membership.email == owner)) is None:
        s.add(Membership(tenant_id=t.id, email=owner, role="owner", compliance_officer=True, created_by=p.email))
    audit.record(s, t.id, p.actor, "agency.approved", "tenant", t.id, trial_ends_at=t.trial_ends_at.isoformat())
    return {"status": t.subscription_status, "package": t.plan, "trial_ends_at": t.trial_ends_at.isoformat()}


@platform.post("/agencies/{tenant_id}/reject")
def reject_signup(tenant_id: str, p: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> dict:
    t = s.get(Tenant, tenant_id)
    if t is None or t.subscription_status not in ("pending_verification", "pending_approval"):
        raise HTTPException(409, "only pending sign-ups can be rejected")
    t.subscription_status = "rejected"
    audit.record(s, t.id, p.actor, "agency.rejected", "tenant", t.id)
    return {"status": t.subscription_status}


# ============================================================================================ package and usage
def _tenant(s: Session, tenant_id: str) -> Tenant:
    t = s.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "agency not found")
    return t


def _month_spend(s: Session, tenant_id: str) -> Decimal:
    start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return Decimal(str(s.scalar(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0))
                                .where(LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= start)) or 0))


@tenant_router.get("/package")
def get_package(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    t = _tenant(s, tenant_id)
    used = {"seats": s.scalar(select(func.count(Membership.id)).where(Membership.tenant_id == t.id)),
            "open_roles": s.scalar(select(func.count(Requisition.id)).where(Requisition.tenant_id == t.id,
                                                                           Requisition.status == "open")),
            "clients": s.scalar(select(func.count(Employer.id)).where(Employer.tenant_id == t.id))}
    budget = plans.ai_budget(t, get_settings().llm_monthly_budget_usd)
    return {**plans.describe(t.plan, t.addons), "subscription_status": t.subscription_status,
            "trial_ends_at": t.trial_ends_at.isoformat() if t.trial_ends_at else None, "test_data_only": t.sandbox,
            "onboarded": t.onboarded_at is not None, "used": used,
            "ai": {"budget_usd": str(budget), "spent_usd": str(_month_spend(s, t.id).quantize(Decimal("0.01")))},
            "pending_change": {"package": t.pending_plan, "at": t.pending_plan_at.isoformat()}
            if t.pending_plan and t.pending_plan_at else None}


class ChangeIn(BaseModel):
    package: str = Field(pattern="^(starter|growth|scale)$")


def _first_of_next_month(now: datetime) -> datetime:
    return (now.replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=32)).replace(day=1)


def _price(package: str) -> str:
    prices = json.loads(os.environ.get("RECRUITOPS_STRIPE_PRICES", "{}"))
    if package not in prices and get_settings().billing_provider == "stripe":
        raise HTTPException(503, f"no Stripe price configured for {package}")
    return prices.get(package, f"price_{package}")


@tenant_router.post("/package/change")
def change_package(tenant_id: str, body: ChangeIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    """Upgrades take effect at once (prorated); downgrades wait for the end of the billing month. Nothing is deleted:
    jobs for agents a downgrade removes are closed, not run."""
    from recruitops import providers

    t = _tenant(s, tenant_id)
    current = plans.canonical(t.plan)
    if current not in plans.PACKAGES:
        raise HTTPException(409, f"the {current} plan is set by the platform operator")
    if body.package == current:
        t.pending_plan = t.pending_plan_at = None  # choosing the current package cancels a scheduled downgrade
        return {"package": current, "effective": "now"}
    upgrade = plans.ORDER[body.package] > plans.ORDER[current]
    billing = providers.billing_for(get_settings())
    meta = {"tenant_id": t.id, "plan": body.package}
    if upgrade or t.subscription_status == "trialing":
        if t.stripe_subscription_id:
            billing.change_subscription(t.stripe_subscription_id, _price(body.package), True, meta)
        t.plan, t.pending_plan, t.pending_plan_at = body.package, None, None
        audit.record(s, t.id, p.actor, "package.changed", "tenant", t.id, frm=current, to=body.package)
        return {"package": t.plan, "effective": "now"}
    period_end = None
    if t.stripe_subscription_id:
        out = billing.change_subscription(t.stripe_subscription_id, _price(body.package), False, meta)
        if out.get("current_period_end"):
            period_end = datetime.fromtimestamp(int(out["current_period_end"]), UTC).replace(tzinfo=None)
    t.pending_plan, t.pending_plan_at = body.package, period_end or _first_of_next_month(utcnow())
    audit.record(s, t.id, p.actor, "package.downgrade_scheduled", "tenant", t.id, frm=current, to=body.package,
                 at=t.pending_plan_at.isoformat())
    return {"package": current, "effective": t.pending_plan_at.isoformat(), "pending": body.package}


def apply_due_changes(s: Session, t: Tenant, now: datetime | None = None) -> dict:
    """Daily: end expired trials and apply downgrades that have reached their date."""
    now = now or utcnow()
    out: dict = {}
    if t.subscription_status == "trialing" and t.trial_ends_at and t.trial_ends_at <= now and not t.stripe_subscription_id:
        t.subscription_status = "paused"
        out["trial"] = "ended"
        audit.record(s, t.id, "system", "agency.trial_ended", "tenant", t.id)
    if t.pending_plan and t.pending_plan_at and t.pending_plan_at <= now:
        out["package"] = {"from": plans.canonical(t.plan), "to": t.pending_plan}
        t.plan, t.pending_plan, t.pending_plan_at = t.pending_plan, None, None
        audit.record(s, t.id, "system", "package.changed", "tenant", t.id, frm=out["package"]["from"], to=t.plan)
    return out


# ============================================================================================ onboarding
class OnboardingIn(BaseModel):
    legal_name: str = Field(min_length=2, max_length=200)
    address: str = Field(min_length=5, max_length=400)
    billing_email: str = Field(pattern=EMAIL, max_length=254)
    sender_email: str = Field(pattern=EMAIL, max_length=254)
    recruiting_types: list[str] = Field(min_length=1)
    hiring_states: list[str] = Field(min_length=1, max_length=60)
    logo_url: str | None = Field(default=None, max_length=600)
    default_fee_percent: Decimal | None = Field(default=None, ge=0, le=50)
    default_markup_percent: Decimal | None = Field(default=None, ge=0, le=200)

    @field_validator("recruiting_types")
    @classmethod
    def _types(cls, v):
        bad = set(v) - {"direct_hire", "contract"}
        if bad:
            raise ValueError("recruiting_types are direct_hire and/or contract")
        return sorted(set(v))

    @field_validator("hiring_states")
    @classmethod
    def _states(cls, v):
        v = sorted({x.strip().upper() for x in v})
        bad = [x for x in v if x not in US_STATES]
        if bad:
            raise ValueError(f"unknown state codes: {', '.join(bad)}")
        return v


@tenant_router.put("/onboarding")
def put_onboarding(tenant_id: str, body: OnboardingIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    t = _tenant(s, tenant_id)
    if "contract" in body.recruiting_types and not plans.has_feature(t.plan, "contracts"):
        raise HTTPException(402, "contract recruiting is included from the Growth package")
    t.profile = body.model_dump(mode="json")
    t.onboarded_at = t.onboarded_at or utcnow()
    refresh_sandbox(t)
    audit.record(s, t.id, p.actor, "agency.onboarded", "tenant", t.id, types=body.recruiting_types,
                 states=body.hiring_states)
    return {"onboarded": True, "test_data_only": t.sandbox}


@tenant_router.get("/onboarding")
def get_onboarding(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    t = _tenant(s, tenant_id)
    return {"profile": t.profile or {}, "onboarded_at": t.onboarded_at.isoformat() if t.onboarded_at else None}


# ============================================================================================ AI budget top-ups
class TopupIn(BaseModel):
    usd: Decimal = Field(gt=0, le=5000)
    note: str | None = Field(default=None, max_length=300)


@tenant_router.post("/ai-topups", status_code=201)
def add_topup(tenant_id: str, body: TopupIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    """An owner-approved addition to this month's AI budget (billed as a usage item where billing is connected)."""
    t = _tenant(s, tenant_id)
    if plans.package(t.plan)["ai_budget_usd"] is None:
        raise HTTPException(409, "this agency's AI budget is set by the platform operator")
    month = date.today().strftime("%Y-%m")
    st = dict(t.settings or {})
    topups = dict(st.get("ai_topups") or {})
    topups[month] = [*topups.get(month, []), {"usd": str(body.usd.quantize(Decimal("0.01"))), "by": p.email,
                                              "at": utcnow().isoformat(), "note": body.note}]
    st["ai_topups"] = topups
    t.settings = st
    if t.stripe_customer_id:
        from recruitops import providers

        n = len(topups[month])
        providers.billing_for(get_settings()).usage_item(
            t.stripe_customer_id, body.usd, f"AI budget top-up {month}", {"tenant_id": t.id, "kind": "ai_topup"},
            f"ai-topup:{t.id}:{month}:{n}")
    audit.record(s, t.id, p.actor, "ai_budget.topped_up", "tenant", t.id, usd=str(body.usd), month=month)
    return {"month": month, "budget_usd": str(plans.ai_budget(t, get_settings().llm_monthly_budget_usd, month))}
