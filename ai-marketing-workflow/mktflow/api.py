"""Staff API: business configuration, claims, research, campaigns, content, creative, SEO, approvals, analytics and
the command center; plus the pages of the four apps. CRM routes are in ``crm.py``; public routes in ``public.py``.

Every route is scoped to one business (``/tenants/{tenant_id}``) and checks the caller's role there:
viewer < marketer < manager < owner. Anything public, outbound or paid waits for a person's approval.
"""

from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mktflow import approvals as approvals_mod
from mktflow import audit, checks, plans, providers, web
from mktflow.apiutil import MANAGER, MARKETER, OWNER, VIEWER, enqueue, human_approval, owned, row_dict, tenant
from mktflow.auth import (
    ROLES,
    Principal,
    check_role,
    current_principal,
    ingest_secret,
    is_compliance_reviewer,
    new_ingest_key_id,
    platform_admin,
    rank,
    role_in,
)
from mktflow.config import get_settings
from mktflow.db import get_session, init_db
from mktflow.models import (
    PIPELINE,
    Approval,
    ApprovalStatus,
    Asset,
    AuditEvent,
    Campaign,
    Claim,
    ContentItem,
    Keyword,
    Lead,
    Membership,
    Notification,
    Recommendation,
    ResearchNote,
    Sequence,
    Spend,
    Tenant,
    utcnow,
)
from mktflow.services import analytics, business, claims, economics, outreach

APPS = Path(get_settings().apps_dir) if get_settings().apps_dir else Path(__file__).resolve().parents[1] / "apps"
EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
SLUG = r"^[a-z0-9-]{2,60}$"


@asynccontextmanager
async def lifespan(_: FastAPI):
    from mktflow import telemetry
    from mktflow.logs import setup_logging

    setup_logging()
    settings = get_settings()
    checks.enforce(settings)
    telemetry.setup_tracing(settings)
    if settings.is_production:
        checks.require_migrated()
    else:
        init_db()
    yield


_settings = get_settings()
app = FastAPI(title="MktFlow", version="0.1.0", lifespan=lifespan, docs_url=None if _settings.is_production else "/docs",
              redoc_url=None, openapi_url=None if _settings.is_production else "/openapi.json")
web.install(app)
router = APIRouter(prefix="/tenants/{tenant_id}", dependencies=[Depends(current_principal)])


def run_job_or_approval(s: Session, tenant_id: str, p: Principal, action: str, summary: str, job: tuple[str, str, dict],
                        campaign_id: str | None = None, dedupe: str | None = None) -> dict:
    """A person with the required role doing the action *is* the approval; anyone else files a request."""
    from mktflow import policy

    need = policy.decide(action).required_role
    role = role_in(s, tenant_id, p)
    allowed = (need == "compliance_reviewer" and is_compliance_reviewer(s, tenant_id, p)) or \
              (need != "compliance_reviewer" and rank(role or "") >= rank(need))
    jtype, agent, payload = job
    if allowed:
        appr = human_approval(s, tenant_id, action, summary, p, payload, campaign_id=campaign_id)
        enqueue(s, tenant_id, jtype, agent, key=f"{jtype}:{appr.id}", campaign_id=campaign_id or payload.get("campaign_id"),
                approval_id=appr.id, **{k: v for k, v in payload.items() if k != "campaign_id"})
        return {"status": "approved", "approval_id": appr.id}
    if dedupe and s.scalar(select(Approval.id).where(Approval.tenant_id == tenant_id, Approval.dedupe_key == dedupe,
                                                     Approval.status == ApprovalStatus.pending)):
        raise HTTPException(409, "already waiting for approval")
    appr = Approval(tenant_id=tenant_id, action=action, summary=summary[:500], campaign_id=campaign_id, requested_by=p.email,
                    required_role=need, dedupe_key=dedupe,
                    payload={**payload, "on_approve": {"type": jtype, "bot": agent, "payload": payload}})
    s.add(appr)
    s.flush()
    audit.record(s, tenant_id, p.actor, "approval.requested", "approval", appr.id, approval_action=action)
    return {"status": "pending_approval", "approval_id": appr.id}


# ============================================================================================ pages and platform
@app.get("/health", include_in_schema=False)
def health() -> dict:
    return {"ok": True}


@app.get("/ready", include_in_schema=False)
def ready() -> dict:
    problems = checks.readiness(get_settings())
    if problems:
        raise HTTPException(503, {"ready": False, "problems": problems})
    return {"ready": True}


PAGES = {"/": "marketing-dashboard", "/portal": "business-portal", "/studio": "creative-studio", "/sales": "sales-portal"}


def _page(name: str) -> HTMLResponse:
    return HTMLResponse((APPS / name / "index.html").read_text())


for _path, _name in PAGES.items():
    app.add_api_route(_path, (lambda n=_name: _page(n)), methods=["GET"], include_in_schema=False, response_class=HTMLResponse)


@app.get("/static/common.js", include_in_schema=False)
def common_js() -> FileResponse:
    return FileResponse(APPS / "shared" / "common.js", media_type="text/javascript", headers={"Cache-Control": "public, max-age=300"})


@app.get("/me")
def me(p: Principal = Depends(current_principal), s: Session = Depends(get_session)) -> dict:
    rows = []
    q = select(Tenant).order_by(Tenant.name) if p.platform_admin else \
        select(Tenant).join(Membership, Membership.tenant_id == Tenant.id).where(Membership.email == p.email).order_by(Tenant.name)
    for t in s.scalars(q):
        m = s.scalar(select(Membership).where(Membership.tenant_id == t.id, Membership.email == p.email))
        rows.append({"tenant_id": t.id, "name": t.name, "slug": t.slug, "mode": t.mode, "paused": t.paused,
                     "role": m.role if m else "owner", "compliance_reviewer": bool(m and m.compliance_reviewer),
                     "regulated": bool((t.compliance or {}).get("regulated"))})
    return {"email": p.email, "platform_admin": p.platform_admin, "businesses": rows}


class BusinessIn(BaseModel):
    config: str | None = Field(default=None, pattern=SLUG)  # load business-configs/<config>.json
    name: str | None = Field(default=None, min_length=2, max_length=200)
    slug: str | None = Field(default=None, pattern=SLUG)
    mode: str = Field(default="b2b", pattern="^(b2b|b2c|both)$")
    owner_email: str = Field(pattern=EMAIL)


@app.post("/tenants", status_code=201)
def create_business(body: BusinessIn, p: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> dict:
    cfg = {}
    if body.config:
        try:
            cfg = business.load_config(body.config)
        except business.ConfigError as e:
            raise HTTPException(404, str(e)) from e
    slug = body.slug or cfg.get("slug")
    name = body.name or cfg.get("name")
    if not slug or not name:
        raise HTTPException(422, "give a name and slug, or a config")
    if s.scalar(select(Tenant).where(Tenant.slug == slug)):
        raise HTTPException(409, "slug taken")
    errs = business.validate(cfg.get("profile", {}), cfg.get("budgets", {}), cfg.get("sender", {}), cfg.get("compliance", {}))
    if errs:
        raise HTTPException(422, errs)
    t = Tenant(name=name, slug=slug, mode=cfg.get("mode", body.mode), profile=cfg.get("profile", {}), compliance=cfg.get("compliance", {}),
               sender=cfg.get("sender", {}), budgets=cfg.get("budgets", {}), booking=cfg.get("booking", {}),
               settings={"launch_order": cfg.get("launch_order")})
    s.add(t)
    s.flush()
    s.add(Membership(tenant_id=t.id, email=body.owner_email.lower(), role="owner", created_by=p.email))
    audit.record(s, t.id, p.actor, "business.created", "tenant", t.id, config=body.config)
    return {"id": t.id, "slug": t.slug}


@app.get("/portfolio")
def portfolio(days: int = Query(30, ge=1, le=366), p: Principal = Depends(current_principal), s: Session = Depends(get_session)) -> dict:
    """The portfolio view across every business the caller can see."""
    if p.platform_admin:
        tenants = list(s.scalars(select(Tenant).order_by(Tenant.name)))
    else:
        tenants = list(s.scalars(select(Tenant).join(Membership, Membership.tenant_id == Tenant.id).where(Membership.email == p.email)))
    end = utcnow()
    out = analytics.portfolio(s, tenants, end - timedelta(days=days), end)
    out["trend"] = analytics.monthly_trend(s, [t.id for t in tenants], 6, end)
    out["note"] = "Attributed revenue and spend from recorded events and spend imports; revenue/spend is not profit or causal lift."
    return out


@app.get("/platform/tiers")
def tiers() -> dict:
    return plans.catalog()


class CohortIn(BaseModel):
    prospects: int = Field(ge=1, le=10_000_000)
    qualified_rate: float = Field(gt=0, le=1)
    close_rate: float = Field(gt=0, le=1)
    price_monthly: float = Field(gt=0, le=1_000_000)
    months: int = Field(ge=1, le=120)
    acquisition_spend: float = Field(ge=0)
    gross_margin: float = Field(gt=0, le=1)


@app.post("/economics/cohort")
def cohort(body: CohortIn, _: Principal = Depends(current_principal)) -> dict:
    return economics.cohort(**body.model_dump())


@app.get("/economics/arr")
def arr(price_monthly: float = Query(999, gt=0), _: Principal = Depends(current_principal)) -> list[dict]:
    return economics.arr_table(price_monthly, [10, 25, 50, 100, 250])


# ============================================================================================ business configuration
@router.get("")
def get_business(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    return {**row_dict(t, "stripe_customer_id"), "checklist": business.checklist(t), "sender_missing": outreach.sender_ready(t)}


class ProfileIn(BaseModel):
    profile: dict | None = None
    compliance: dict | None = None
    sender: dict | None = None
    budgets: dict | None = None
    booking: dict | None = None
    mode: str | None = Field(default=None, pattern="^(b2b|b2c|both)$")


@router.patch("")
def update_business(tenant_id: str, body: ProfileIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    profile = body.profile if body.profile is not None else t.profile
    budgets = body.budgets if body.budgets is not None else t.budgets
    sender = body.sender if body.sender is not None else t.sender
    compliance = body.compliance if body.compliance is not None else t.compliance
    errs = business.validate(profile or {}, budgets or {}, sender or {}, compliance or {})
    if errs:
        raise HTTPException(422, errs)
    if body.budgets is not None and role_in(s, tenant_id, p) != "owner":
        old, new = t.budgets or {}, body.budgets
        raised = Decimal(str(new.get("monthly_total") or 0)) > Decimal(str(old.get("monthly_total") or 0)) or any(
            Decimal(str(v)) > Decimal(str((old.get("channels") or {}).get(k, 0))) for k, v in (new.get("channels") or {}).items())
        if raised:
            raise HTTPException(403, "raising a budget cap needs the owner")
    if body.compliance is not None and (t.compliance or {}).get("regulated") and not body.compliance.get("regulated") \
            and role_in(s, tenant_id, p) != "owner":
        raise HTTPException(403, "only the owner can mark a regulated business as unregulated")
    for k in ("profile", "compliance", "sender", "budgets", "booking", "mode"):
        v = getattr(body, k)
        if v is not None:
            setattr(t, k, v)
    audit.record(s, tenant_id, p.actor, "business.configured", "tenant", tenant_id,
                 fields=[k for k in ("profile", "compliance", "sender", "budgets", "booking", "mode") if getattr(body, k) is not None])
    return {**row_dict(t, "stripe_customer_id"), "checklist": business.checklist(t)}


class PauseIn(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


@router.post("/pause")
def pause_business(tenant_id: str, body: PauseIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    """The pause switch: no outbound email, posts or new launches until resumed. Anyone from marketer up may pull it."""
    t = tenant(s, tenant_id)
    t.paused, t.paused_reason = True, body.reason
    for c in s.scalars(select(Campaign).where(Campaign.tenant_id == tenant_id, Campaign.status == "active")):
        c.status, c.paused_reason = "paused", f"business paused: {body.reason}"
    audit.record(s, tenant_id, p.actor, "business.paused", "tenant", tenant_id, reason=body.reason)
    return {"paused": True}


@router.post("/resume")
def resume_business(tenant_id: str, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    """Resumes the business; paused campaigns stay paused until each is relaunched with approval."""
    t = tenant(s, tenant_id)
    t.paused, t.paused_reason = False, None
    audit.record(s, tenant_id, p.actor, "business.resumed", "tenant", tenant_id)
    return {"paused": False}


class MemberIn(BaseModel):
    email: str = Field(pattern=EMAIL, max_length=320)
    name: str | None = Field(default=None, max_length=200)
    role: str = Field(pattern="^(" + "|".join(ROLES) + ")$")
    compliance_reviewer: bool = False


@router.get("/members")
def members(tenant_id: str, _: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(m) for m in s.scalars(select(Membership).where(Membership.tenant_id == tenant_id).order_by(Membership.email))]


@router.put("/members")
def put_member(tenant_id: str, body: MemberIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    if rank(body.role) > rank(role_in(s, tenant_id, p)):
        raise HTTPException(403, "you cannot grant a role above your own")
    if body.compliance_reviewer and role_in(s, tenant_id, p) != "owner":
        raise HTTPException(403, "only the owner names compliance reviewers")
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == body.email.lower()))
    if m is None:
        m = Membership(tenant_id=tenant_id, email=body.email.lower(), created_by=p.email)
        s.add(m)
    m.role, m.name, m.compliance_reviewer = body.role, body.name, body.compliance_reviewer
    s.flush()
    audit.record(s, tenant_id, p.actor, "member.updated", "membership", m.id, role=body.role, compliance=body.compliance_reviewer)
    return row_dict(m)


@router.post("/ingest-key")
def rotate_ingest_key(tenant_id: str, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    """A new signing secret for product events (shown once; the previous one stops working)."""
    t = tenant(s, tenant_id)
    t.ingest_key_id = new_ingest_key_id()
    audit.record(s, tenant_id, p.actor, "ingest_key.rotated", "tenant", tenant_id)
    base = get_settings().public_base_url.rstrip("/")
    return {"endpoint": f"{base}/events/{tenant_id}", "secret": ingest_secret(tenant_id, t.ingest_key_id),
            "signature": "X-Signature: sha256=<hex HMAC-SHA256(secret, raw body)>", "shown_once": True}


# ---------------------------------------------------------------------------------------------- claims
class ClaimIn(BaseModel):
    kind: str = Field(default="claim", pattern="^(claim|statistic|case_study|testimonial)$")
    text: str = Field(min_length=5, max_length=1000)
    evidence: str = Field(min_length=5, max_length=4000)
    expires_on: date | None = None


@router.get("/claims")
def list_claims(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(c) for c in s.scalars(select(Claim).where(Claim.tenant_id == tenant_id).order_by(Claim.created_at.desc()))]


@router.post("/claims", status_code=201)
def add_claim(tenant_id: str, body: ClaimIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    """A manager approves a claim with its evidence (testimonials need the customer's permission in the evidence)."""
    if body.kind == "testimonial" and "permission" not in body.evidence.lower():
        raise HTTPException(422, "testimonials need the customer's recorded permission in the evidence")
    c = Claim(tenant_id=tenant_id, approved_by=p.email, **body.model_dump())
    s.add(c)
    s.flush()
    audit.record(s, tenant_id, p.actor, "claim.approved", "claim", c.id, kind=body.kind)
    return row_dict(c)


@router.post("/claims/{claim_id}/retire")
def retire_claim(tenant_id: str, claim_id: str, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Claim, claim_id), tenant_id, "claim")
    c.status = "retired"
    audit.record(s, tenant_id, p.actor, "claim.retired", "claim", c.id)
    return row_dict(c)


# ---------------------------------------------------------------------------------------------- research
class NoteIn(BaseModel):
    kind: str = Field(pattern="^(trend|competitor|market)$")
    title: str = Field(min_length=2, max_length=300)
    body: str = Field(min_length=2, max_length=20000)
    sources: list[str] = Field(default_factory=list, max_length=30)


@router.post("/research/notes", status_code=201)
def add_note(tenant_id: str, body: NoteIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    n = ResearchNote(tenant_id=tenant_id, created_by=p.email, verified=bool(body.sources), **body.model_dump())
    s.add(n)
    s.flush()
    return row_dict(n)


@router.get("/research")
def research(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(n) for n in s.scalars(select(ResearchNote).where(ResearchNote.tenant_id == tenant_id)
                                           .order_by(ResearchNote.created_at.desc()).limit(100))]


@router.post("/research/brief", status_code=202)
def research_brief(tenant_id: str, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    return {"job_id": enqueue(s, tenant_id, "research.brief", "market_research", key=f"brief:{utcnow():%Y%m%d%H%M%S}").id}


@router.post("/research/{note_id}/verify")
def verify_note(tenant_id: str, note_id: str, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    n = owned(s.get(ResearchNote, note_id), tenant_id, "note")
    n.verified = True
    audit.record(s, tenant_id, p.actor, "research.verified", "research_note", n.id)
    return row_dict(n)


# ============================================================================================ campaigns
class CampaignIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    code: str | None = Field(default=None, pattern=r"^[a-z0-9_-]{3,60}$")
    kind: str = Field(pattern="^(b2b_outreach|b2c_acquisition|content|ads|launch|retention)$")
    channels: list[str] = Field(default_factory=list, max_length=8)
    objective: str | None = Field(default=None, max_length=2000)
    offer: str | None = Field(default=None, max_length=120)
    audience: dict = Field(default_factory=dict)
    hypothesis: str | None = Field(default=None, max_length=1000)
    budget_cap: Decimal = Field(default=Decimal(0), ge=0, le=1_000_000)
    daily_cap: Decimal | None = Field(default=None, ge=0)
    starts_on: date | None = None
    ends_on: date | None = None


def _check_campaign(t: Tenant, body: CampaignIn) -> None:
    enabled = set((t.profile or {}).get("channels_enabled") or [])
    bad = set(body.channels) - enabled
    if bad:
        raise HTTPException(422, f"channels not enabled for this business: {sorted(bad)}")
    if body.offer and business.offer(t, body.offer) is None:
        raise HTTPException(422, "unknown offer")
    restricted = [r.lower() for r in business.restricted(t)]
    text = str(body.audience).lower()
    if any(r in text for r in restricted) or any(w in text for w in ("patient", "student", "candidate", "diagnos")):
        raise HTTPException(422, "patient, student and candidate data are never used as marketing audiences")
    total = Decimal(str((t.budgets or {}).get("monthly_total") or 0))
    if body.budget_cap and body.budget_cap > total:
        raise HTTPException(422, f"the campaign cap exceeds the business's monthly budget ({total})")


@router.post("/campaigns", status_code=201)
def create_campaign(tenant_id: str, body: CampaignIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    _check_campaign(t, body)
    code = body.code or f"{t.slug}-{body.kind}-{secrets.token_hex(3)}"
    if s.scalar(select(Campaign.id).where(Campaign.tenant_id == tenant_id, Campaign.code == code)):
        raise HTTPException(409, "campaign code taken")
    c = Campaign(tenant_id=tenant_id, created_by=p.email, **{**body.model_dump(), "code": code})
    s.add(c)
    s.flush()
    return row_dict(c)


@router.get("/campaigns")
def list_campaigns(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    out = []
    for c in s.scalars(select(Campaign).where(Campaign.tenant_id == tenant_id).order_by(Campaign.created_at.desc())):
        spent = s.scalar(select(func.coalesce(func.sum(Spend.amount), 0)).where(Spend.campaign_id == c.id))
        leads = s.scalar(select(func.count(Lead.id)).where(Lead.campaign_id == c.id))
        out.append({**row_dict(c), "spent": str(spent), "leads": leads})
    return out


@router.get("/campaigns/{campaign_id}")
def get_campaign(tenant_id: str, campaign_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Campaign, campaign_id), tenant_id, "campaign")
    return {**row_dict(c),
            "content": [row_dict(x) for x in s.scalars(select(ContentItem).where(ContentItem.campaign_id == c.id).order_by(ContentItem.created_at))],
            "sequences": [row_dict(x) for x in s.scalars(select(Sequence).where(Sequence.campaign_id == c.id))],
            "assets": [row_dict(x, "storage_key") for x in s.scalars(select(Asset).where(Asset.campaign_id == c.id))],
            "spent": str(s.scalar(select(func.coalesce(func.sum(Spend.amount), 0)).where(Spend.campaign_id == c.id)))}


@router.patch("/campaigns/{campaign_id}")
def edit_campaign(tenant_id: str, campaign_id: str, body: CampaignIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Campaign, campaign_id), tenant_id, "campaign")
    if c.status not in ("draft",):
        raise HTTPException(409, "only draft campaigns can be edited; pause and duplicate to change a live one")
    _check_campaign(tenant(s, tenant_id), body)
    for k, v in body.model_dump(exclude={"code"}).items():
        setattr(c, k, v)
    return row_dict(c)


@router.post("/campaigns/{campaign_id}/plan", status_code=202)
def plan_campaign(tenant_id: str, campaign_id: str, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Campaign, campaign_id), tenant_id, "campaign")
    return {"job_id": enqueue(s, tenant_id, "strategy.plan", "strategy", key=f"plan:{c.id}:{utcnow():%Y%m%d%H%M%S}", campaign_id=c.id).id}


def launch_problems(s: Session, t: Tenant, c: Campaign) -> list[str]:
    out = []
    if t.paused:
        out.append(f"the business is paused ({t.paused_reason})")
    items = list(s.scalars(select(ContentItem).where(ContentItem.campaign_id == c.id, ContentItem.status.not_in(["retired", "rejected"]))))
    if not items:
        out.append("no content yet")
    unapproved = [x.title for x in items if x.status not in ("approved", "scheduled", "published")]
    if unapproved:
        out.append(f"{len(unapproved)} content item(s) not approved")
    if "email" in c.channels:
        if outreach.sender_ready(t):
            out.append("set up " + ", ".join(outreach.sender_ready(t)))
        if not s.scalar(select(Sequence.id).where(Sequence.campaign_id == c.id, Sequence.status.in_(["approved", "active"]))):
            out.append("email campaigns need an approved sequence")
    if any(ch.endswith("_ads") for ch in c.channels) and not c.budget_cap:
        out.append("paid channels need a budget cap")
    for a in s.scalars(select(Asset).where(Asset.campaign_id == c.id, Asset.origin == "licensed")):
        if a.rights_expire_on and a.rights_expire_on < date.today():
            out.append(f"licence expired for asset {a.title}")
    return out


@router.post("/campaigns/{campaign_id}/launch")
def launch_campaign(tenant_id: str, campaign_id: str, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    """Submit for launch. A manager's submission is the approval; a marketer's waits for one. Audience, contact rules,
    content and claims, creative rights and the spend cap are checked first."""
    t = tenant(s, tenant_id)
    c = owned(s.get(Campaign, campaign_id), tenant_id, "campaign")
    if c.status not in ("draft", "paused", "pending_approval"):
        raise HTTPException(409, f"the campaign is {c.status}")
    problems = launch_problems(s, t, c)
    if problems:
        raise HTTPException(409, {"cannot_launch": problems})
    summary = (f"Launch '{c.name}' on {', '.join(c.channels) or 'no channels'}; cap ${c.budget_cap:,.2f}"
               + (f", daily ${c.daily_cap:,.2f}" if c.daily_cap else "") + f"; audience {c.audience or 'all eligible contacts'}")
    out = run_job_or_approval(s, tenant_id, p, "campaign.launch", summary, ("campaign.launch", "master", {"campaign_id": c.id}),
                              campaign_id=c.id, dedupe=f"launch:{c.id}")
    c.status = "approved" if out["status"] == "approved" else "pending_approval"
    if out["status"] == "approved":
        c.approved_by, c.approved_at = p.email, utcnow()
    return out


@router.post("/campaigns/{campaign_id}/pause")
def pause_campaign(tenant_id: str, campaign_id: str, body: PauseIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Campaign, campaign_id), tenant_id, "campaign")
    if c.status in ("active", "approved", "pending_approval"):
        c.status, c.paused_reason = "paused", body.reason
        audit.record(s, tenant_id, p.actor, "campaign.paused", "campaign", c.id, reason=body.reason)
    return row_dict(c)


# ============================================================================================ content
class DraftIn(BaseModel):
    kind: str = Field(pattern="^(email|landing_page|social_post|article|ad|script|sales_deck)$")
    campaign_id: str | None = None
    channel: str | None = Field(default=None, max_length=30)
    topic: str | None = Field(default=None, max_length=300)
    cta: str | None = Field(default=None, max_length=200)
    slug: str | None = Field(default=None, pattern=SLUG)
    facts: list[dict] = Field(default_factory=list, max_length=10)  # [{"text", "source"}]


@router.post("/content/draft", status_code=202)
def draft_content(tenant_id: str, body: DraftIn, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    if body.campaign_id:
        owned(s.get(Campaign, body.campaign_id), tenant_id, "campaign")
    payload = body.model_dump(exclude_none=True)
    return {"job_id": enqueue(s, tenant_id, "content.draft", "content", key=f"draft:{secrets.token_hex(6)}", **payload).id}


class ContentIn(BaseModel):
    kind: str = Field(pattern="^(email|landing_page|social_post|article|ad|script|sales_deck)$")
    campaign_id: str | None = None
    channel: str | None = Field(default=None, max_length=30)
    title: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=50000)
    data: dict = Field(default_factory=dict)


def _claims_check(s: Session, t: Tenant, item: ContentItem) -> dict:
    text = "\n".join(x for x in (item.data.get("subject"), item.title if item.kind != "email" else None, item.body) if x)
    return claims.check(text, claims=business.approved_claims(s, t.id), offer_prices=business.offer_prices(t),
                        regulated=bool((t.compliance or {}).get("regulated")))


@router.post("/content", status_code=201)
def create_content(tenant_id: str, body: ContentIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    if body.campaign_id:
        owned(s.get(Campaign, body.campaign_id), tenant_id, "campaign")
    item = ContentItem(tenant_id=tenant_id, created_by=p.email, **body.model_dump())
    item.claims_check = _claims_check(s, t, item)
    s.add(item)
    s.flush()
    return row_dict(item)


@router.get("/content")
def list_content(tenant_id: str, campaign_id: str | None = None, status: str | None = None, kind: str | None = None,
                 _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(ContentItem).where(ContentItem.tenant_id == tenant_id)
    for col, v in ((ContentItem.campaign_id, campaign_id), (ContentItem.status, status), (ContentItem.kind, kind)):
        if v:
            stmt = stmt.where(col == v)
    return [row_dict(x) for x in s.scalars(stmt.order_by(ContentItem.created_at.desc()).limit(300))]


@router.get("/content/{content_id}")
def get_content(tenant_id: str, content_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    return row_dict(owned(s.get(ContentItem, content_id), tenant_id, "content"))


class EditIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=50000)
    data: dict | None = None


@router.put("/content/{content_id}")
def edit_content(tenant_id: str, content_id: str, body: EditIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    """Edits make a new version (the old one is kept and retired); approval starts again."""
    t = tenant(s, tenant_id)
    old = owned(s.get(ContentItem, content_id), tenant_id, "content")
    if old.status in ("published",):
        raise HTTPException(409, "published content is retired, not edited: create a new version")
    new = ContentItem(tenant_id=tenant_id, campaign_id=old.campaign_id, kind=old.kind, channel=old.channel, title=body.title,
                      body=body.body, data=body.data if body.data is not None else old.data, version=old.version + 1,
                      parent_id=old.id, created_by=p.email)
    new.claims_check = _claims_check(s, t, new)
    old.status = "retired"
    s.add(new)
    s.flush()
    for seq in s.scalars(select(Sequence).where(Sequence.tenant_id == tenant_id)):
        if any(st.get("content_id") == old.id for st in seq.steps or []):
            seq.steps = [{**st, "content_id": new.id} if st.get("content_id") == old.id else st for st in seq.steps]
            if seq.status in ("approved", "active"):
                seq.status = "draft"  # changed copy needs approval again
    return row_dict(new)


@router.post("/content/{content_id}/submit")
def submit_content(tenant_id: str, content_id: str, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    item = owned(s.get(ContentItem, content_id), tenant_id, "content")
    if item.status not in ("draft", "rejected"):
        raise HTTPException(409, f"content is {item.status}")
    item.claims_check = _claims_check(s, tenant(s, tenant_id), item)
    if not item.claims_check["ok"]:
        raise HTTPException(409, {"claims": item.claims_check["findings"]})
    item.status = "in_review"
    return row_dict(item)


class ReviewIn(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


@router.post("/content/{content_id}/compliance")
def compliance_review(tenant_id: str, content_id: str, body: ReviewIn, p: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    """Regulated businesses: a compliance reviewer signs off before a manager can approve."""
    if not is_compliance_reviewer(s, tenant_id, p):
        raise HTTPException(403, "only a compliance reviewer can sign this off")
    item = owned(s.get(ContentItem, content_id), tenant_id, "content")
    item.compliance_review = {"by": p.email, "at": utcnow().isoformat(), "note": body.note}
    audit.record(s, tenant_id, p.actor, "content.compliance_reviewed", "content", item.id)
    return row_dict(item)


@router.post("/content/{content_id}/approve")
def approve_content(tenant_id: str, content_id: str, body: ReviewIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    item = owned(s.get(ContentItem, content_id), tenant_id, "content")
    if item.status not in ("draft", "in_review"):
        raise HTTPException(409, f"content is {item.status}")
    item.claims_check = _claims_check(s, t, item)
    if not item.claims_check["ok"]:
        raise HTTPException(409, {"claims": item.claims_check["findings"]})
    if (t.compliance or {}).get("regulated") and not item.compliance_review:
        raise HTTPException(409, "regulated business: a compliance reviewer must sign this off first")
    item.status, item.approved_by, item.approved_at = "approved", p.email, utcnow()
    audit.record(s, tenant_id, p.actor, "content.approved", "content", item.id, kind=item.kind, note=body.note)
    return row_dict(item)


@router.post("/content/{content_id}/reject")
def reject_content(tenant_id: str, content_id: str, body: ReviewIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    item = owned(s.get(ContentItem, content_id), tenant_id, "content")
    item.status = "rejected"
    audit.record(s, tenant_id, p.actor, "content.rejected", "content", item.id, note=body.note)
    return row_dict(item)


class ScheduleIn(BaseModel):
    at: datetime


@router.post("/content/{content_id}/schedule")
def schedule_content(tenant_id: str, content_id: str, body: ScheduleIn, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    item = owned(s.get(ContentItem, content_id), tenant_id, "content")
    if item.kind != "social_post" or item.status != "approved":
        raise HTTPException(409, "only approved social posts are scheduled")
    item.status, item.scheduled_at = "scheduled", body.at.replace(tzinfo=None)
    return row_dict(item)


@router.post("/content/{content_id}/publish")
def publish_content(tenant_id: str, content_id: str, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    """Landing pages and articles go live with approval (a manager's request is the approval)."""
    item = owned(s.get(ContentItem, content_id), tenant_id, "content")
    if item.status != "approved" or item.kind not in ("landing_page", "article"):
        raise HTTPException(409, "only approved landing pages and articles are published here")
    if item.kind == "landing_page" and not (item.data or {}).get("slug"):
        raise HTTPException(422, "set a slug for the landing page")
    return run_job_or_approval(s, tenant_id, p, "content.publish", f"Publish {item.kind} '{item.title}'",
                               ("content.publish", "content", {"content_id": item.id}), campaign_id=item.campaign_id,
                               dedupe=f"publish:{item.id}")


# ---------------------------------------------------------------------------------------------- creative assets
class RenderIn(BaseModel):
    headline: str = Field(min_length=2, max_length=120)
    subline: str | None = Field(default=None, max_length=200)
    format: str = Field(default="landscape", pattern="^(landscape|square|portrait)$")
    label: str | None = Field(default=None, max_length=60)
    campaign_id: str | None = None


@router.post("/assets/render", status_code=202)
def render_asset(tenant_id: str, body: RenderIn, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    if body.campaign_id:
        owned(s.get(Campaign, body.campaign_id), tenant_id, "campaign")
    return {"job_id": enqueue(s, tenant_id, "creative.render", "creative", key=f"render:{secrets.token_hex(6)}",
                              campaign_id=body.campaign_id, **body.model_dump(exclude_none=True, exclude={"campaign_id"})).id}


@router.post("/assets", status_code=201)
async def upload_asset(tenant_id: str, title: str = Form(..., min_length=2, max_length=300), origin: str = Form(..., pattern="^(owned|licensed)$"),
                       license: str | None = Form(None, max_length=4000), rights_expire_on: date | None = Form(None),
                       label: str | None = Form(None, max_length=60), campaign_id: str | None = Form(None),
                       file: UploadFile = File(...), p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    from mktflow.storage import IntakeRejected, ScannerUnavailable, validate_upload

    if origin == "licensed" and not license:
        raise HTTPException(422, "licensed assets need the licence terms (source, scope, expiry)")
    if campaign_id:
        owned(s.get(Campaign, campaign_id), tenant_id, "campaign")
    data = await file.read()
    try:
        ext = validate_upload(file.filename or "asset", file.content_type or "", data)
    except IntakeRejected as e:
        raise HTTPException(422, str(e)) from e
    except ScannerUnavailable as e:
        raise HTTPException(503, "the malware scanner is unavailable") from e
    if ext == ".csv":
        raise HTTPException(422, "upload an image, video or PDF")
    kind = "image" if ext in (".jpg", ".jpeg", ".png", ".webp") else "video" if ext == ".mp4" else "document"
    a = Asset(tenant_id=tenant_id, campaign_id=campaign_id, kind=kind, title=title, storage_key="", media_type=file.content_type or "",
              origin=origin, license=license, rights_expire_on=rights_expire_on, label=label, created_by=p.email,
              provenance={"uploaded_by": p.email, "filename": (file.filename or "")[:200]})
    s.add(a)
    s.flush()
    a.storage_key = providers.store_for(get_settings()).put(f"{tenant_id}/assets/{a.id}{ext}", data)
    audit.record(s, tenant_id, p.actor, "asset.uploaded", "asset", a.id, origin=origin)
    return row_dict(a, "storage_key")


@router.get("/assets")
def list_assets(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(a, "storage_key") for a in s.scalars(select(Asset).where(Asset.tenant_id == tenant_id).order_by(Asset.created_at.desc()).limit(300))]


@router.get("/assets/{asset_id}/file")
def asset_file(tenant_id: str, asset_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> Response:
    a = owned(s.get(Asset, asset_id), tenant_id, "asset")
    return Response(providers.store_for(get_settings()).get(a.storage_key), media_type=a.media_type or "application/octet-stream")


# ---------------------------------------------------------------------------------------------- SEO
@router.post("/keywords/import", status_code=202)
async def import_keywords(tenant_id: str, source: str = Form("import", max_length=40), file: UploadFile = File(...),
                          _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    key = await _store_csv(tenant_id, file, "keywords")
    return {"job_id": enqueue(s, tenant_id, "seo.import", "seo", key=f"seo-import:{key}", document_key=key, source=source).id}


async def _store_csv(tenant_id: str, file: UploadFile, folder: str) -> str:
    from mktflow.storage import IntakeRejected, ScannerUnavailable, validate_upload

    data = await file.read()
    try:
        ext = validate_upload(file.filename or "upload.csv", file.content_type or "text/csv", data)
    except IntakeRejected as e:
        raise HTTPException(422, str(e)) from e
    except ScannerUnavailable as e:
        raise HTTPException(503, "the malware scanner is unavailable") from e
    if ext != ".csv":
        raise HTTPException(422, "upload a CSV file")
    return providers.store_for(get_settings()).put(f"{tenant_id}/{folder}/{secrets.token_hex(8)}.csv", data)


@router.get("/keywords")
def keywords(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(k) for k in s.scalars(select(Keyword).where(Keyword.tenant_id == tenant_id)
                                           .order_by(Keyword.volume.desc().nullslast()).limit(500))]


@router.post("/keywords/{keyword_id}/brief", status_code=202)
def keyword_brief(tenant_id: str, keyword_id: str, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    k = owned(s.get(Keyword, keyword_id), tenant_id, "keyword")
    return {"job_id": enqueue(s, tenant_id, "seo.brief", "seo", key=f"brief:{k.id}:{utcnow():%Y%m%d%H%M%S}", keyword_id=k.id).id}


# ============================================================================================ approvals, notifications
@router.get("/approvals")
def list_approvals(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    out = []
    for a in s.scalars(select(Approval).where(Approval.tenant_id == tenant_id, Approval.status == ApprovalStatus.pending).order_by(Approval.created_at)):
        d = row_dict(a)
        d["payload"] = {k: v for k, v in (a.payload or {}).items() if k not in ("on_approve", "on_reject")}
        out.append(d)
    return out


class DecideIn(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=1000)


@router.post("/approvals/{approval_id}")
def decide(tenant_id: str, approval_id: str, body: DecideIn, p: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Approval, approval_id), tenant_id, "approval")
    if a.required_role == "compliance_reviewer":
        if not is_compliance_reviewer(s, tenant_id, p):
            raise HTTPException(403, "only a compliance reviewer can decide this")
    else:
        check_role(s, tenant_id, p, a.required_role if a.required_role in ROLES else "owner")
    if a.requested_by == p.email and body.approve and not p.platform_admin:
        raise HTTPException(403, "someone else approves your own request")
    try:
        approvals_mod.decide(s, a, approve=body.approve, decided_by=p.email, note=body.note)
    except approvals_mod.ApprovalError as e:
        raise HTTPException(409, str(e)) from e
    _after_decision(s, a, body.approve)
    return {"id": a.id, "status": a.status.value}


def _after_decision(s: Session, a: Approval, approved: bool) -> None:
    """Keep the record that waited on the approval in step with the decision."""
    pid = a.payload or {}
    if a.action == "campaign.launch" and pid.get("campaign_id"):
        c = s.get(Campaign, pid["campaign_id"])
        if c is not None and c.status == "pending_approval":
            c.status = "approved" if approved else "draft"
            if approved:
                c.approved_by, c.approved_at = a.decided_by, utcnow()
    elif a.action == "outreach.sequence" and not approved and pid.get("sequence_id"):
        seq = s.get(Sequence, pid["sequence_id"])
        if seq is not None and seq.status == "pending_approval":
            seq.status = "draft"
    elif a.action == "proposal.send" and not approved and pid.get("proposal_id"):
        from mktflow.models import Proposal

        prop = s.get(Proposal, pid["proposal_id"])
        if prop is not None and prop.status == "pending_approval":
            prop.status = "draft"


@router.get("/notifications")
def notifications(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(n) for n in s.scalars(select(Notification).where(Notification.tenant_id == tenant_id, Notification.status == "open")
                                           .order_by(Notification.created_at.desc()).limit(200))]


@router.post("/notifications/{notification_id}/dismiss")
def dismiss(tenant_id: str, notification_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    owned(s.get(Notification, notification_id), tenant_id, "notification").status = "dismissed"
    return {"ok": True}


# ============================================================================================ analytics, command center
@router.get("/analytics/channels")
def channels(tenant_id: str, days: int = Query(30, ge=1, le=366), model: str = Query("last_touch", pattern="^(last_touch|first_touch)$"),
             _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    end = utcnow()
    return analytics.channel_report(s, tenant_id, end - timedelta(days=days), end, model)


@router.get("/analytics/kpis")
def kpis(tenant_id: str, days: int = Query(30, ge=1, le=366), _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    end = utcnow()
    return analytics.kpis(s, tenant_id, end - timedelta(days=days), end)


@router.get("/recommendations")
def recs(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(r) for r in s.scalars(select(Recommendation).where(Recommendation.tenant_id == tenant_id, Recommendation.status == "open")
                                           .order_by(Recommendation.created_at.desc()))]


@router.post("/recommendations/{rec_id}")
def decide_rec(tenant_id: str, rec_id: str, body: DecideIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    """Recording the decision only: a person then changes budgets or tests through the normal approvals."""
    r = owned(s.get(Recommendation, rec_id), tenant_id, "recommendation")
    r.status, r.decided_by = ("accepted" if body.approve else "dismissed"), p.email
    audit.record(s, tenant_id, p.actor, "recommendation.decided", "recommendation", r.id, accepted=body.approve)
    return row_dict(r)


@router.get("/command-center")
def command_center(tenant_id: str, days: int = Query(30, ge=1, le=366), _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    from mktflow.management import agent_status

    end = utcnow()
    t = tenant(s, tenant_id)
    pipeline = dict(s.execute(select(Lead.stage, func.count()).where(Lead.tenant_id == tenant_id).group_by(Lead.stage)).all())
    return {"business": t.name, "paused": t.paused, "paused_reason": t.paused_reason,
            "kpis": analytics.kpis(s, tenant_id, end - timedelta(days=days), end),
            "pipeline": [{"stage": st, "count": pipeline.get(st, 0)} for st in PIPELINE],
            "campaigns": [row_dict(c) for c in s.scalars(select(Campaign).where(Campaign.tenant_id == tenant_id,
                                                                               Campaign.status.in_(["active", "pending_approval", "approved", "paused"])))],
            "approvals": list_approvals(tenant_id, None, s),
            "notifications": notifications(tenant_id, None, s)[:30],
            "agents": agent_status(s, tenant_id)}


@router.get("/audit")
def audit_log(tenant_id: str, limit: int = Query(200, le=1000), _: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(e) for e in s.scalars(select(AuditEvent).where(AuditEvent.tenant_id == tenant_id).order_by(AuditEvent.id.desc()).limit(limit))]


@app.get("/metrics", include_in_schema=False)
def metrics(request: Request):
    import hmac as _hmac

    from mktflow import telemetry
    from mktflow.db import session_scope

    token = get_settings().metrics_token
    if not token:
        raise HTTPException(404, "not found")
    if not _hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {token}"):
        raise HTTPException(401, "unauthorized")
    with session_scope() as s:
        telemetry.refresh_gauges(s)
    body, ctype = telemetry.render()
    return Response(body, media_type=ctype)


# ---------------------------------------------------------------------------------------------- wiring
from mktflow import crm, public  # noqa: E402

app.include_router(router)
app.include_router(crm.router)
app.include_router(public.router)
