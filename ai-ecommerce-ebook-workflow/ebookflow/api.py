"""HTTP API for the studio team. Every route is scoped to a studio and checks the caller's role in it."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ebookflow import approvals as approvals_mod
from ebookflow import audit, checks, content, pipeline, policy, providers, web
from ebookflow import queue as q
from ebookflow.agents.base import agent_month_spend, story_spend
from ebookflow.agents.growth import audience_problem, performance
from ebookflow.agents.research import band, topic_checks, weighted_score
from ebookflow.assets import save_asset
from ebookflow.auth import ROLES, Principal, check_role, current_principal, member, platform_admin
from ebookflow.config import get_settings
from ebookflow.db import get_session, init_db
from ebookflow.models import (
    Approval,
    ApprovalStatus,
    Asset,
    AssetRight,
    AuditEvent,
    Character,
    CustomerMessage,
    Edition,
    EditorialApproval,
    Franchise,
    InventoryItem,
    Job,
    JobStatus,
    MarketingCampaign,
    MarketplaceListing,
    Membership,
    Order,
    OrderLine,
    Product,
    PurchaseOrder,
    Refund,
    Report,
    RoyaltyImport,
    SalesMetric,
    Spend,
    Story,
    StoryIdea,
    StoryPage,
    Supplier,
    Task,
    Tenant,
    TrendImport,
    utcnow,
)
from ebookflow.storage import IntakeRejected, ScannerUnavailable, safe_name, sha256, validate_upload

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    from ebookflow.logs import setup_logging

    setup_logging()
    settings = get_settings()
    checks.enforce(settings)
    if settings.is_production:
        checks.require_migrated()
    else:
        init_db()
    yield


_settings = get_settings()
app = FastAPI(title="Ebookflow", version="0.1.0", lifespan=lifespan,
              docs_url=None if _settings.is_production else "/docs", redoc_url=None,
              openapi_url=None if _settings.is_production else "/openapi.json")
web.install(app)
router = APIRouter(prefix="/tenants/{tenant_id}", dependencies=[Depends(current_principal)])
VIEWER, PRODUCER, EDITOR, PUBLISHER, OWNER = (member(r) for r in ROLES)


# ============================================================================================ helpers
def tenant(s: Session, tenant_id: str) -> Tenant:
    t = s.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "studio not found")
    return t


def owned(row, tenant_id: str, what: str):
    if row is None or getattr(row, "tenant_id", None) != tenant_id:
        raise HTTPException(404, f"{what} not found")
    return row


def row_dict(row, *exclude: str) -> dict:
    return {c.key: getattr(row, c.key) for c in row.__mapper__.column_attrs if c.key not in exclude}


def enqueue(s: Session, tenant_id: str, type_: str, agent: str, key: str | None = None, story_id: str | None = None,
            **payload) -> Job:
    return q.enqueue(s, tenant_id=tenant_id, type=type_, bot=agent, payload=payload, idempotency_key=key,
                     story_id=story_id)


async def read_upload(file: UploadFile) -> tuple[bytes, str]:
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    try:
        ext = validate_upload(file.filename or "file", file.content_type or "", data)
    except IntakeRejected as e:
        raise HTTPException(400, str(e)) from e
    except ScannerUnavailable as e:
        raise HTTPException(503, "malware scanning is temporarily unavailable; the file was not accepted") from e
    return data, ext


def staff_approval(s: Session, tenant_id: str, p: Principal, action: str, summary: str, payload: dict,
                   on_approve: dict | None, amount: Decimal | None = None, key: str | None = None) -> Approval:
    """A person asks for something that needs a second person (prices, refunds, campaigns)."""
    if key:
        existing = s.scalar(select(Approval).where(Approval.tenant_id == tenant_id, Approval.dedupe_key == key,
                                                   Approval.status == ApprovalStatus.pending))
        if existing:
            return existing
    a = Approval(tenant_id=tenant_id, action=action, summary=summary, dedupe_key=key, amount_usd=amount,
                 payload={**payload, "on_approve": on_approve}, requested_by=p.email,
                 required_role=policy.decide(action, get_settings()).required_role)
    s.add(a)
    s.flush()
    audit.record(s, tenant_id, p.actor, "approval.requested", "approval", a.id, approval_action=action)
    return a


# ============================================================================================ public
@app.get("/health", include_in_schema=False)
def health() -> dict:
    return {"ok": True}


@app.get("/ready", include_in_schema=False)
def ready() -> dict:
    problems = checks.readiness(get_settings())
    if problems:
        raise HTTPException(503, {"ready": False, "problems": problems})
    return {"ready": True}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard_page() -> str:
    return (STATIC / "dashboard.html").read_text()


@app.get("/me")
def me(p: Principal = Depends(current_principal), s: Session = Depends(get_session)) -> dict:
    rows = s.scalars(select(Membership).where(Membership.email == p.email))
    return {"email": p.email, "platform_admin": p.platform_admin, "auth": p.via,
            "memberships": [{"tenant_id": m.tenant_id, "role": m.role} for m in rows]}


class TenantIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str = Field(pattern=r"^[a-z0-9-]{3,80}$")
    imprint: str = Field(default="", max_length=200)
    owner_email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    seed_franchises: bool = True


@app.post("/tenants", status_code=201)
def create_tenant(body: TenantIn, p: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> dict:
    if s.scalar(select(Tenant).where(Tenant.slug == body.slug)):
        raise HTTPException(409, "slug taken")
    t = Tenant(name=body.name, slug=body.slug, imprint=body.imprint or body.name)
    s.add(t)
    s.flush()
    s.add(Membership(tenant_id=t.id, email=body.owner_email.lower(), role="owner", created_by=p.email))
    if body.seed_franchises:
        for f in content.franchises_seed():
            s.add(Franchise(tenant_id=t.id, name=f["name"], theme=f["theme"], description=f["description"],
                            style_guide=f["style_guide"]))
    audit.record(s, t.id, p.actor, "tenant.created", "tenant", t.id)
    return {"id": t.id, "slug": t.slug}


# ============================================================================================ members & settings
class MemberIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=320)
    role: str = Field(pattern="^(" + "|".join(ROLES) + ")$")


@router.get("/members")
def list_members(tenant_id: str, _: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(m) for m in s.scalars(select(Membership).where(Membership.tenant_id == tenant_id))]


@router.put("/members")
def put_member(tenant_id: str, body: MemberIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    email = body.email.lower()
    if email == p.email and not p.platform_admin:
        raise HTTPException(400, "you cannot change your own role")
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == email))
    if m is None:
        m = Membership(tenant_id=tenant_id, email=email, role=body.role, created_by=p.email)
        s.add(m)
    m.role = body.role
    s.flush()
    audit.record(s, tenant_id, p.actor, "membership.set", "membership", m.id, member=email, role=body.role)
    return {"email": email, "role": m.role}


class SettingsIn(BaseModel):
    imprint: str | None = None
    prices: dict[str, Decimal] | None = None  # defaults for new products: ebook, video, book_video_bundle, paperback, complete_bundle
    order_pii_days: int | None = Field(default=None, ge=120, le=2555)


@router.patch("/settings")
def patch_settings(tenant_id: str, body: SettingsIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    st = dict(t.settings or {})
    if body.imprint is not None:
        t.imprint = body.imprint[:200]
    if body.prices is not None:
        from ebookflow.agents.commerce import FORMATS

        bad = set(body.prices) - set(FORMATS)
        if bad or any(v <= 0 for v in body.prices.values()):
            raise HTTPException(422, f"prices need positive values for {sorted(FORMATS)}")
        st["prices"] = {k: str(v) for k, v in body.prices.items()}
    if body.order_pii_days is not None:
        st["order_pii_days"] = body.order_pii_days
    t.settings = st
    audit.record(s, tenant_id, p.actor, "settings.updated", "tenant", tenant_id)
    return {"imprint": t.imprint, "settings": t.settings}


@router.get("/policy")
def policy_table(tenant_id: str, _: Principal = Depends(VIEWER)) -> dict:
    return policy.rules()


# ============================================================================================ research
TREND_SOURCES = "^(google_trends|pinterest_trends|kdp_report|shopify|amazon_category|social|seasonal|feedback)$"


@router.post("/trends/imports", status_code=202)
async def upload_trends(tenant_id: str, source: str = Form(pattern=TREND_SOURCES),
                        authorization: str = Form(min_length=10, max_length=300), file: UploadFile = File(...),
                        p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    data, ext = await read_upload(file)
    if ext not in (".csv", ".tsv", ".xlsx", ".txt"):
        raise HTTPException(400, "trend data must be CSV, TSV or XLSX")
    imp = TrendImport(tenant_id=tenant_id, source=source, filename=safe_name(file.filename or "data"),
                      authorization=authorization, imported_by=p.email)
    s.add(imp)
    s.flush()
    key = f"{tenant_id}/imports/{imp.id}{ext}"
    providers.store_for(get_settings()).put(key, data)
    job = enqueue(s, tenant_id, "trend.import", "trend", f"trend-import:{imp.id}", import_id=imp.id, storage_key=key, ext=ext)
    return {"import_id": imp.id, "job_id": job.id}


@router.post("/trends/score", status_code=202)
def rescore(tenant_id: str, _: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    return {"job_id": enqueue(s, tenant_id, "trend.score", "trend").id}


@router.get("/ideas")
def list_ideas(tenant_id: str, status: str | None = None, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(StoryIdea).where(StoryIdea.tenant_id == tenant_id).order_by(StoryIdea.score.desc()).limit(300)
    if status:
        stmt = stmt.where(StoryIdea.status == status)
    return [row_dict(i) for i in s.scalars(stmt)]


class IdeaIn(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    topic: str = Field(min_length=2, max_length=200)
    premise: str = Field(default="", max_length=2000)
    age_band: str = "3-6"
    franchise_id: str | None = None
    factors: dict[str, float] = Field(default_factory=dict)  # demand, competition (low=100), growth, profitability, seasonality, brand


@router.post("/ideas", status_code=201)
def add_idea(tenant_id: str, body: IdeaIn, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    if body.age_band not in content.policy()["age_bands"]:
        raise HTTPException(422, f"age_band must be one of {sorted(content.policy()['age_bands'])}")
    if body.franchise_id:
        owned(s.get(Franchise, body.franchise_id), tenant_id, "franchise")
    factors = {k: max(0.0, min(100.0, float(body.factors.get(k, 50)))) for k in
               ("demand", "competition", "growth", "profitability", "seasonality", "brand")}
    checks_ = topic_checks(f"{body.title} {body.topic} {body.premise}")
    score = weighted_score(factors)
    idea = StoryIdea(tenant_id=tenant_id, title=body.title, topic=body.topic.lower(), premise=body.premise,
                     age_band=body.age_band, franchise_id=body.franchise_id, origin="staff", factors=factors,
                     score=score, band=band(score), checks=checks_,
                     evidence=[{"source": "staff", "metric": "judgement", "value": score, "period": None}],
                     status="blocked" if checks_["rights"] or checks_["safety"] else "proposed")
    s.add(idea)
    s.flush()
    return {"id": idea.id, "score": score, "band": idea.band, "status": idea.status, "checks": checks_}


class IdeaDecisionIn(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=1000)
    franchise_id: str | None = None
    character_ids: list[str] = Field(default_factory=list)
    category: str = Field(default="", max_length=80)
    budget_usd: Decimal = Field(default=Decimal("50"), gt=0, le=Decimal("500"))


def _slug(s: Session, tenant_id: str, title: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "story"
    slug, n = base, 2
    while s.scalar(select(Story.id).where(Story.tenant_id == tenant_id, Story.slug == slug)):
        slug, n = f"{base}-{n}", n + 1
    return slug


@router.post("/ideas/{idea_id}/decision")
def decide_idea(tenant_id: str, idea_id: str, body: IdeaDecisionIn, p: Principal = Depends(EDITOR),
                s: Session = Depends(get_session)) -> dict:
    idea = owned(s.get(StoryIdea, idea_id), tenant_id, "idea")
    if idea.status != "proposed":
        raise HTTPException(409, f"idea is {idea.status}")
    idea.decided_by, idea.decided_at = p.email, utcnow()
    if not body.approve:
        idea.status = "rejected"
        audit.record(s, tenant_id, p.actor, "idea.rejected", "idea", idea.id, note=body.note)
        return {"status": "rejected"}
    if body.budget_usd > Decimal(str(get_settings().story_budget_usd)):
        raise HTTPException(422, f"story budget cannot exceed {get_settings().story_budget_usd} USD")
    franchise_id = body.franchise_id or idea.franchise_id
    if not franchise_id:
        raise HTTPException(422, "choose a franchise (character bibles belong to a franchise)")
    owned(s.get(Franchise, franchise_id), tenant_id, "franchise")
    chars = [owned(s.get(Character, c), tenant_id, "character") for c in body.character_ids]
    if not chars:
        raise HTTPException(422, "choose at least one character from the franchise's character bible")
    if any(c.franchise_id != franchise_id for c in chars):
        raise HTTPException(422, "characters must belong to the chosen franchise")
    idea.status = "approved"
    story = Story(tenant_id=tenant_id, idea_id=idea.id, franchise_id=franchise_id, title=idea.title,
                  slug=_slug(s, tenant_id, idea.title), category=body.category or idea.topic, age_band=idea.age_band,
                  character_ids=[c.id for c in chars], budget_usd=body.budget_usd, created_by=p.email,
                  synopsis=idea.premise)
    s.add(story)
    s.flush()
    audit.record(s, tenant_id, p.actor, "idea.approved", "idea", idea.id, story_id=story.id)
    job = enqueue(s, tenant_id, "story.write", "writer", f"write:{story.id}:1", story_id=story.id)
    return {"story_id": story.id, "job_id": job.id}


@router.get("/reports")
def list_reports(tenant_id: str, kind: str | None = None, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Report).where(Report.tenant_id == tenant_id).order_by(Report.created_at.desc()).limit(50)
    if kind:
        stmt = stmt.where(Report.kind == kind)
    return [row_dict(r) for r in s.scalars(stmt)]


# ============================================================================================ franchises & characters
class FranchiseIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    theme: str = Field(default="", max_length=100)
    description: str = Field(default="", max_length=2000)
    style_guide: dict = Field(default_factory=dict)


@router.get("/franchises")
def list_franchises(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    out = []
    for f in s.scalars(select(Franchise).where(Franchise.tenant_id == tenant_id).order_by(Franchise.name)):
        chars = s.scalars(select(Character).where(Character.franchise_id == f.id))
        out.append({**row_dict(f), "characters": [row_dict(c) for c in chars]})
    return out


@router.post("/franchises", status_code=201)
def add_franchise(tenant_id: str, body: FranchiseIn, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    found = content.scan(f"{body.name} {body.description}")
    if found.ip or found.style:
        raise HTTPException(422, f"refers to others' work: {found.as_dict()}")
    f = Franchise(tenant_id=tenant_id, **body.model_dump())
    s.add(f)
    s.flush()
    return {"id": f.id}


class TrademarkIn(BaseModel):
    cleared: bool
    note: str = Field(min_length=10, max_length=1000)  # e.g. "USPTO TESS + EUIPO search 2026-12-20, no live marks in class 16/41"


@router.post("/franchises/{fid}/trademark-check")
def trademark_check(tenant_id: str, fid: str, body: TrademarkIn, p: Principal = Depends(PUBLISHER),
                    s: Session = Depends(get_session)) -> dict:
    f = owned(s.get(Franchise, fid), tenant_id, "franchise")
    f.trademark_checked = body.cleared
    audit.record(s, tenant_id, p.actor, "franchise.trademark_check", "franchise", f.id, cleared=body.cleared, note=body.note)
    return {"trademark_checked": f.trademark_checked}


class CharacterIn(BaseModel):
    franchise_id: str
    name: str = Field(min_length=1, max_length=120)
    hints: dict = Field(default_factory=dict)  # species, personality, anything the editor wants


@router.post("/characters", status_code=202)
def add_character(tenant_id: str, body: CharacterIn, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    owned(s.get(Franchise, body.franchise_id), tenant_id, "franchise")
    if content.scan(body.name).ip:
        raise HTTPException(422, "that name belongs to someone else's character")
    c = Character(tenant_id=tenant_id, franchise_id=body.franchise_id, name=body.name, bible=content.bible_template())
    s.add(c)
    s.flush()
    job = enqueue(s, tenant_id, "character.draft", "writer", f"chardraft:{c.id}", character_id=c.id, hints=body.hints)
    return {"id": c.id, "job_id": job.id}


@router.put("/characters/{cid}/bible")
def edit_bible(tenant_id: str, cid: str, bible: dict, p: Principal = Depends(EDITOR), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Character, cid), tenant_id, "character")
    found = content.scan(str(bible))
    if found.ip or found.style:
        raise HTTPException(422, f"refers to others' work: {found.as_dict()}")
    c.bible, c.version = {**content.bible_template(), **bible}, c.version + 1
    c.approved_by = c.approved_at = None
    enqueue(s, tenant_id, "character.reference", "illustrator", f"charref:{c.id}:{c.version}", character_id=c.id)
    audit.record(s, tenant_id, p.actor, "character.edited", "character", c.id, version=c.version)
    return {"version": c.version}


@router.post("/characters/{cid}/approve")
def approve_character(tenant_id: str, cid: str, p: Principal = Depends(EDITOR), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Character, cid), tenant_id, "character")
    if not c.reference_asset_ids:
        raise HTTPException(409, "the reference sheet has not been drawn yet")
    c.approved_by, c.approved_at = p.email, utcnow()
    audit.record(s, tenant_id, p.actor, "character.approved", "character", c.id, version=c.version)
    return {"approved_by": c.approved_by}


# ============================================================================================ stories & editorial
@router.get("/stories")
def list_stories(tenant_id: str, state: str | None = None, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Story).where(Story.tenant_id == tenant_id).order_by(Story.updated_at.desc())
    if state:
        stmt = stmt.where(Story.state == state)
    return [{**row_dict(st, "narration_script"), "spent_usd": str(story_spend(s, st.id).quantize(Decimal("0.01")))}
            for st in s.scalars(stmt)]


@router.get("/stories/{sid}")
def get_story(tenant_id: str, sid: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    st = owned(s.get(Story, sid), tenant_id, "story")
    pages = [row_dict(p) for p in s.scalars(select(StoryPage).where(StoryPage.story_id == st.id).order_by(StoryPage.number))]
    qa = pipeline.latest_qa(s, st)
    return {**row_dict(st), "pages": pages,
            "editions": [row_dict(e) for e in s.scalars(select(Edition).where(Edition.story_id == st.id)
                                                        .order_by(Edition.story_version.desc()))],
            "qa": row_dict(qa) if qa else None,
            "approvals": [row_dict(a) for a in s.scalars(select(EditorialApproval).where(EditorialApproval.story_id == st.id)
                                                         .order_by(EditorialApproval.created_at))],
            "spend": [{"agent": a, "purpose": pu, "usd": str(Decimal(str(c)).quantize(Decimal("0.01")))} for a, pu, c in s.execute(
                select(Spend.agent, Spend.purpose, func.sum(Spend.cost_usd)).where(Spend.story_id == st.id)
                .group_by(Spend.agent, Spend.purpose))],
            "spent_usd": str(story_spend(s, st.id).quantize(Decimal("0.01"))),
            "transitions": sorted(pipeline.TRANSITIONS[st.state])}


class StoryPatch(BaseModel):
    human_contribution: str | None = Field(default=None, max_length=4000)
    category: str | None = Field(default=None, max_length=80)


@router.patch("/stories/{sid}")
def patch_story(tenant_id: str, sid: str, body: StoryPatch, p: Principal = Depends(EDITOR), s: Session = Depends(get_session)) -> dict:
    st = owned(s.get(Story, sid), tenant_id, "story")
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(st, k, v)
    audit.record(s, tenant_id, p.actor, "story.updated", "story", st.id, fields=sorted(body.model_dump(exclude_none=True)))
    return {"ok": True}


class PageEdit(BaseModel):
    text: str | None = Field(default=None, max_length=2000)
    alt_text: str | None = Field(default=None, max_length=1000)
    scene: str | None = Field(default=None, max_length=1000)


@router.put("/stories/{sid}/pages/{number}")
def edit_page(tenant_id: str, sid: str, number: int, body: PageEdit, p: Principal = Depends(EDITOR),
              s: Session = Depends(get_session)) -> dict:
    """Editors revise the manuscript before approving it. Edits are the studio's own creative contribution."""
    st = owned(s.get(Story, sid), tenant_id, "story")
    if st.state != "STORY_GENERATED":
        raise HTTPException(409, "edit pages while the manuscript is in review; afterwards, request changes")
    page = s.scalar(select(StoryPage).where(StoryPage.story_id == st.id, StoryPage.number == number))
    if page is None:
        raise HTTPException(404, "page not found")
    changes = body.model_dump(exclude_none=True)
    if content.scan(" ".join(changes.values())).failed:
        raise HTTPException(422, f"content policy: {content.scan(' '.join(changes.values())).as_dict()}")
    for k, v in changes.items():
        setattr(page, k, v)
    st.manuscript_approved_version = None
    audit.record(s, tenant_id, p.actor, "page.edited", "story", st.id, page=number, fields=sorted(changes))
    return {"ok": True}


class ReviewIn(BaseModel):
    notes: str = Field(default="", max_length=4000)
    checklist: dict = Field(default_factory=dict)


@router.post("/stories/{sid}/manuscript/approve")
def approve_manuscript(tenant_id: str, sid: str, body: ReviewIn, p: Principal = Depends(EDITOR),
                       s: Session = Depends(get_session)) -> dict:
    st = owned(s.get(Story, sid), tenant_id, "story")
    if st.state != "STORY_GENERATED":
        raise HTTPException(409, f"story is {st.state}")
    pages = [pg.text for pg in s.scalars(select(StoryPage).where(StoryPage.story_id == st.id))]
    problems = content.reading_issues(pages, st.age_band)
    found = content.scan("\n".join(pages))
    if found.failed:
        problems.append(f"content policy: {found.as_dict()}")
    if problems:
        raise HTTPException(409, {"manuscript_problems": problems})
    chars = [s.get(Character, c) for c in st.character_ids]
    if any(c is None or not c.approved_by for c in chars):
        raise HTTPException(409, "approve the character designs first (illustration uses them)")
    st.manuscript_approved_by, st.manuscript_approved_version = p.email, st.version
    s.add(EditorialApproval(tenant_id=tenant_id, story_id=st.id, story_version=st.version, kind="manuscript",
                            decision="approved", reviewer=p.email, notes=body.notes, checklist=body.checklist))
    audit.record(s, tenant_id, p.actor, "manuscript.approved", "story", st.id, version=st.version)
    job = enqueue(s, tenant_id, "illustrations.generate", "illustrator", f"illustrate:{st.id}:v{st.version}", story_id=st.id)
    return {"job_id": job.id, "version": st.version}


class ChangesIn(BaseModel):
    target: str = Field(pattern="^(text|art)$")
    notes: str = Field(min_length=5, max_length=4000)
    pages: list[int] = Field(default_factory=list)


@router.post("/stories/{sid}/request-changes", status_code=202)
def request_changes(tenant_id: str, sid: str, body: ChangesIn, p: Principal = Depends(EDITOR),
                    s: Session = Depends(get_session)) -> dict:
    st = owned(s.get(Story, sid), tenant_id, "story")
    if st.state in ("IDEA_APPROVED", "PUBLISHED", "MONITORING", "OPTIMIZATION", "ARCHIVED"):
        raise HTTPException(409, f"story is {st.state}; published stories get a new edition through a new idea")
    kind = "manuscript" if body.target == "text" else "book"
    s.add(EditorialApproval(tenant_id=tenant_id, story_id=st.id, story_version=st.version, kind=kind,
                            decision="changes_requested", reviewer=p.email, notes=body.notes))
    if body.target == "text":
        job = enqueue(s, tenant_id, "story.write", "writer", f"write:{st.id}:{st.version}:{utcnow().timestamp()}",
                      story_id=st.id, editor_notes=body.notes)
    else:
        if st.manuscript_approved_version != st.version:
            raise HTTPException(409, "the manuscript is not approved; art changes come after it")
        job = enqueue(s, tenant_id, "illustrations.generate", "illustrator",
                      f"reillustrate:{st.id}:{st.version}:{utcnow().timestamp()}", story_id=st.id, pages=body.pages,
                      editor_notes=body.notes)
    audit.record(s, tenant_id, p.actor, "story.changes_requested", "story", st.id, target=body.target)
    return {"job_id": job.id}


class FinalIn(BaseModel):
    kind: str = Field(pattern="^(book|video)$")
    checklist: dict[str, bool]
    notes: str = Field(default="", max_length=4000)


FINAL_CHECKLIST = {
    "book": ["read_every_page_aloud", "illustrations_match_text", "age_appropriate", "no_unsafe_behaviour",
             "characters_consistent", "alt_text_accurate", "print_proof_or_preview_checked"],
    "video": ["watched_full_video", "narration_matches_text", "captions_accurate", "music_licensed_or_none",
              "promo_clip_appropriate"],
}


@router.post("/stories/{sid}/final-approval")
def final_approval(tenant_id: str, sid: str, body: FinalIn, p: Principal = Depends(EDITOR),
                   s: Session = Depends(get_session)) -> dict:
    """The human sign-off for children's content: every item on the checklist must be confirmed."""
    st = owned(s.get(Story, sid), tenant_id, "story")
    if st.state != "QA_REVIEW":
        raise HTTPException(409, f"story is {st.state}")
    qa = pipeline.latest_qa(s, st)
    if qa is None or not qa.passed:
        raise HTTPException(409, "automated QA has not passed for this version")
    missing = [k for k in FINAL_CHECKLIST[body.kind] if not body.checklist.get(k)]
    if missing:
        raise HTTPException(422, {"confirm": missing})
    s.add(EditorialApproval(tenant_id=tenant_id, story_id=st.id, story_version=st.version, kind=body.kind,
                            decision="approved", reviewer=p.email, checklist=body.checklist, notes=body.notes,
                            qa_report_id=qa.id))
    s.flush()
    audit.record(s, tenant_id, p.actor, f"final.{body.kind}.approved", "story", st.id, version=st.version)
    if pipeline.try_advance(s, st, "HUMAN_APPROVED", p.actor):
        enqueue(s, tenant_id, "listings.prepare", "amazon", f"listings:{st.id}:v{st.version}", story_id=st.id)
    return {"state": st.state}


@router.post("/stories/{sid}/qa", status_code=202)
def rerun_qa(tenant_id: str, sid: str, _: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    st = owned(s.get(Story, sid), tenant_id, "story")
    return {"job_id": enqueue(s, tenant_id, "qa.run", "qa", f"qa:{st.id}:{utcnow().timestamp()}", story_id=st.id).id}


@router.post("/stories/{sid}/archive")
def archive(tenant_id: str, sid: str, p: Principal = Depends(PUBLISHER), s: Session = Depends(get_session)) -> dict:
    st = owned(s.get(Story, sid), tenant_id, "story")
    pipeline.advance(s, st, "ARCHIVED", p.actor)
    return {"state": st.state}


@router.get("/assets/{aid}/file")
def asset_file(tenant_id: str, aid: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> Response:
    a = owned(s.get(Asset, aid), tenant_id, "asset")
    return Response(providers.store_for(get_settings()).get(a.storage_key), media_type=a.mime_type,
                    headers={"Content-Disposition": f'inline; filename="{a.kind}-{a.id[:8]}"'})


@router.get("/assets/{aid}/rights")
def asset_rights(tenant_id: str, aid: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Asset, aid), tenant_id, "asset")
    r = s.scalar(select(AssetRight).where(AssetRight.asset_id == a.id))
    return {"asset": row_dict(a, "storage_key"), "rights": row_dict(r) if r else None}


@router.post("/assets/licensed", status_code=201)
async def upload_licensed(tenant_id: str, kind: str = Form(pattern="^(music|reference)$"),
                          license_ref: str = Form(min_length=5, max_length=300), attribution: str = Form(default=""),
                          commercial_use: bool = Form(...), file: UploadFile = File(...),
                          p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    """Licensed music or reference art. An editor verifies the licence before it can be used."""
    data, ext = await read_upload(file)
    if kind == "music" and ext not in (".mp3", ".wav"):
        raise HTTPException(400, "music must be MP3 or WAV")
    mime = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(ext)
    if mime is None:
        raise HTTPException(400, "unsupported file for this asset kind")
    a = save_asset(s, providers.store_for(get_settings()), tenant_id=tenant_id, story_id=None, kind=kind, data=data,
                   ext=ext, mime=mime, actor=p.actor, rights={"origin": "licensed", "provider": "third party",
                                                              "license_ref": license_ref, "attribution": attribution,
                                                              "commercial_use": commercial_use})
    return {"asset_id": a.id}


@router.post("/assets/{aid}/verify-license")
def verify_license(tenant_id: str, aid: str, p: Principal = Depends(EDITOR), s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Asset, aid), tenant_id, "asset")
    r = s.scalar(select(AssetRight).where(AssetRight.asset_id == a.id))
    if r is None or r.origin != "licensed":
        raise HTTPException(409, "only licensed assets need verification")
    r.verified_by = p.email
    audit.record(s, tenant_id, p.actor, "license.verified", "asset", a.id, license_ref=r.license_ref)
    return {"verified_by": r.verified_by}


# ============================================================================================ catalog & listings
@router.get("/products")
def list_products(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    out = []
    for prod in s.scalars(select(Product).where(Product.tenant_id == tenant_id).order_by(Product.sku)):
        listings = s.scalars(select(MarketplaceListing).where(MarketplaceListing.product_id == prod.id))
        out.append({**row_dict(prod), "listings": [row_dict(ls) for ls in listings]})
    return out


class PriceIn(BaseModel):
    price: Decimal = Field(gt=0, le=Decimal("999"))
    reason: str = Field(min_length=5, max_length=500)


@router.post("/products/{pid}/price", status_code=202)
def request_price_change(tenant_id: str, pid: str, body: PriceIn, p: Principal = Depends(PRODUCER),
                         s: Session = Depends(get_session)) -> dict:
    prod = owned(s.get(Product, pid), tenant_id, "product")
    note = ""
    if prod.format == "ebook":
        from ebookflow.agents.commerce import KDP_EBOOK_70

        lo, hi = KDP_EBOOK_70
        if not lo <= body.price <= hi:
            note = f" — outside KDP's 70% royalty band (${lo}-${hi}): the KDP e-book would earn 35%"
    a = staff_approval(s, tenant_id, p, "price.change", f"Change {prod.sku} from ${prod.price} to ${body.price}: "
                       f"{body.reason}{note}", {"product_id": prod.id, "price": str(body.price)},
                       {"type": "price.apply", "bot": "shopify", "payload": {"product_id": prod.id, "price": str(body.price)}},
                       key=f"price:{prod.id}:{body.price}")
    return {"approval_id": a.id}


class KdpLiveIn(BaseModel):
    asin: str = Field(pattern=r"^[A-Z0-9]{10}$|^97[89]\d{10}$")


@router.post("/listings/{lid}/kdp-live")
def kdp_live(tenant_id: str, lid: str, body: KdpLiveIn, p: Principal = Depends(PUBLISHER), s: Session = Depends(get_session)) -> dict:
    """A person uploaded the package to KDP and it went live: record the ASIN (or ISBN for paperbacks)."""
    ls = owned(s.get(MarketplaceListing, lid), tenant_id, "listing")
    if ls.channel != "kdp" or ls.status not in ("package_ready", "pending_review", "live"):
        raise HTTPException(409, "not a KDP listing ready for publishing")
    ls.external_id, ls.status, ls.published_by, ls.published_at = body.asin, "live", p.email, utcnow()
    prod = s.get(Product, ls.product_id)
    prod.status = "active"
    s.flush()
    for sid in prod.story_ids:
        st = s.get(Story, sid)
        pipeline.try_advance(s, st, "PUBLISHED", p.actor)
        pipeline.try_advance(s, st, "MONITORING", p.actor)
    audit.record(s, tenant_id, p.actor, "kdp.live", "listing", ls.id, asin=body.asin)
    return {"status": ls.status}


@router.post("/listings/{lid}/kdp-select")
def kdp_select(tenant_id: str, lid: str, enroll: bool, p: Principal = Depends(PUBLISHER), s: Session = Depends(get_session)) -> dict:
    ls = owned(s.get(MarketplaceListing, lid), tenant_id, "listing")
    prod = s.get(Product, ls.product_id)
    if enroll:
        if ls.channel != "kdp" or prod.format != "ebook":
            raise HTTPException(409, "KDP Select applies to KDP e-books only")
        for sid in prod.story_ids:
            direct = s.execute(select(Product, MarketplaceListing).join(MarketplaceListing, MarketplaceListing.product_id == Product.id)
                               .where(Product.tenant_id == tenant_id, MarketplaceListing.channel == "shopify",
                                      MarketplaceListing.status == "live")).all()
            if any(sid in pr.story_ids and set(pr.components) & {"epub", "pdf", "bundle"} for pr, _ in direct):
                raise HTTPException(409, "KDP Select requires digital exclusivity, but this story's e-book is on sale in "
                                    "your Shopify store. Unpublish the digital Shopify products first.")
    ls.kdp_select = enroll
    audit.record(s, tenant_id, p.actor, "kdp.select", "listing", ls.id, enroll=enroll)
    return {"kdp_select": enroll}


@router.post("/products/{pid}/unpublish")
def unpublish(tenant_id: str, pid: str, p: Principal = Depends(PUBLISHER), s: Session = Depends(get_session)) -> dict:
    prod = owned(s.get(Product, pid), tenant_id, "product")
    for ls in s.scalars(select(MarketplaceListing).where(MarketplaceListing.product_id == prod.id,
                                                         MarketplaceListing.channel == "shopify", MarketplaceListing.status == "live")):
        providers.shopify_for(get_settings()).unpublish(ls.external_id)
        for other in s.scalars(select(MarketplaceListing).where(MarketplaceListing.external_id == ls.external_id,
                                                                MarketplaceListing.channel == "shopify")):
            other.status = "paused"
            s.get(Product, other.product_id).status = "paused"
    audit.record(s, tenant_id, p.actor, "product.unpublished", "product", prod.id)
    return {"status": "paused"}


# ============================================================================================ orders, refunds, support
@router.get("/orders")
def list_orders(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    out = []
    for o in s.scalars(select(Order).where(Order.tenant_id == tenant_id).order_by(Order.placed_at.desc()).limit(300)):
        lines = s.scalars(select(OrderLine).where(OrderLine.order_id == o.id))
        out.append({**row_dict(o, "shipping"), "lines": [row_dict(ln) for ln in lines]})
    return out


class RefundIn(BaseModel):
    amount: Decimal = Field(gt=0)
    reason: str = Field(min_length=3, max_length=300)


@router.post("/orders/{oid}/refunds", status_code=202)
def request_refund(tenant_id: str, oid: str, body: RefundIn, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    o = owned(s.get(Order, oid), tenant_id, "order")
    paid = o.subtotal - o.discounts
    already = sum((r.amount for r in s.scalars(select(Refund).where(Refund.order_id == o.id, Refund.status.in_(["issued", "recorded"])))),
                  Decimal(0))
    if body.amount > paid - already:
        raise HTTPException(422, f"at most {paid - already} can still be refunded")
    r = Refund(tenant_id=tenant_id, order_id=o.id, amount=body.amount, reason=body.reason, requested_by=p.email)
    s.add(r)
    s.flush()
    d = policy.decide("refund.issue", get_settings(), amount_usd=body.amount)
    if d.agent_may_execute:
        job = enqueue(s, tenant_id, "refund.issue", "shopify", f"refund:{r.id}", refund_id=r.id)
        return {"refund_id": r.id, "job_id": job.id}
    a = staff_approval(s, tenant_id, p, "refund.issue", f"Refund ${body.amount} on order {o.name}: {body.reason}",
                       {"refund_id": r.id}, {"type": "refund.issue", "bot": "shopify", "payload": {"refund_id": r.id}},
                       amount=body.amount)
    return {"refund_id": r.id, "approval_id": a.id}


@router.post("/orders/{oid}/resend-downloads", status_code=202)
def resend(tenant_id: str, oid: str, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    o = owned(s.get(Order, oid), tenant_id, "order")
    if o.status == "refunded":
        raise HTTPException(409, "order was refunded")
    for ln in s.scalars(select(OrderLine).where(OrderLine.order_id == o.id)):
        if ln.fulfillment == "delivered":
            ln.fulfillment = "pending"
    job = enqueue(s, tenant_id, "order.fulfill", "shopify", f"refulfill:{o.id}:{utcnow().timestamp()}", order_id=o.id)
    audit.record(s, tenant_id, p.actor, "downloads.resent", "order", o.id)
    return {"job_id": job.id}


class InboundIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    subject: str = Field(max_length=300)
    body: str = Field(max_length=10000)
    order_name: str | None = None


@router.post("/support/inbound", status_code=202)
def support_inbound(tenant_id: str, body: InboundIn, _: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    order = s.scalar(select(Order).where(Order.tenant_id == tenant_id, Order.name == body.order_name)) if body.order_name else None
    m = CustomerMessage(tenant_id=tenant_id, order_id=order.id if order else None, direction="in", email=body.email.lower(),
                        subject=body.subject, body=body.body)
    s.add(m)
    s.flush()
    return {"job_id": enqueue(s, tenant_id, "support.ingest", "shopify", f"support:{m.id}", message_id=m.id).id}


# ============================================================================================ inventory
class SupplierIn(BaseModel):
    name: str
    kind: str = Field(pattern="^(print_on_demand|offset|merchandise)$")
    lead_time_days: int = Field(ge=1, le=180)
    contact_email: str | None = None


@router.post("/suppliers", status_code=201)
def add_supplier(tenant_id: str, body: SupplierIn, _: Principal = Depends(PUBLISHER), s: Session = Depends(get_session)) -> dict:
    sup = Supplier(tenant_id=tenant_id, **body.model_dump())
    s.add(sup)
    s.flush()
    return {"id": sup.id}


class StockIn(BaseModel):
    product_id: str
    supplier_id: str
    on_hand: int = Field(ge=0)
    safety_stock: int = Field(default=25, ge=0)
    unit_cost: Decimal = Field(ge=0)
    lead_time_days: int | None = Field(default=None, ge=1, le=180)
    min_order_qty: int = Field(default=1, ge=1)


@router.put("/inventory")
def set_stock(tenant_id: str, body: StockIn, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    owned(s.get(Product, body.product_id), tenant_id, "product")
    owned(s.get(Supplier, body.supplier_id), tenant_id, "supplier")
    item = s.scalar(select(InventoryItem).where(InventoryItem.tenant_id == tenant_id, InventoryItem.product_id == body.product_id))
    if item is None:
        item = InventoryItem(tenant_id=tenant_id, product_id=body.product_id, supplier_id=body.supplier_id)
        s.add(item)
    for k, v in body.model_dump().items():
        setattr(item, k, v)
    audit.record(s, tenant_id, p.actor, "inventory.counted", "product", body.product_id, on_hand=body.on_hand)
    return {"ok": True}


@router.get("/inventory")
def get_stock(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    return {"items": [row_dict(i) for i in s.scalars(select(InventoryItem).where(InventoryItem.tenant_id == tenant_id))],
            "purchase_orders": [row_dict(po) for po in s.scalars(select(PurchaseOrder).where(PurchaseOrder.tenant_id == tenant_id)
                                                                 .order_by(PurchaseOrder.created_at.desc()).limit(100))]}


@router.post("/inventory/review", status_code=202)
def review_now(tenant_id: str, _: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    return {"job_id": enqueue(s, tenant_id, "inventory.review", "inventory").id}


@router.post("/purchase-orders/{poid}/received")
def po_received(tenant_id: str, poid: str, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    po = owned(s.get(PurchaseOrder, poid), tenant_id, "purchase order")
    if po.status != "sent":
        raise HTTPException(409, f"purchase order is {po.status}")
    for ln in po.lines:
        item = s.scalar(select(InventoryItem).where(InventoryItem.tenant_id == tenant_id, InventoryItem.product_id == ln["product_id"]))
        item.on_order = max(0, item.on_order - int(ln["quantity"]))
        item.on_hand += int(ln["quantity"])
    po.status = "received"
    audit.record(s, tenant_id, p.actor, "po.received", "purchase_order", po.id)
    return {"status": po.status}


# ============================================================================================ marketing & finance
class CampaignIn(BaseModel):
    channel: str = Field(pattern="^(amazon_ads|instagram|facebook|pinterest|tiktok|youtube|google_ads|email)$")
    name: str = Field(min_length=3, max_length=200)
    product_ids: list[str] = Field(min_length=1)
    audience: dict
    daily_budget: Decimal = Field(gt=0)
    total_budget: Decimal = Field(gt=0)
    starts_on: date | None = None
    ends_on: date | None = None


def committed_this_month(s: Session, tenant_id: str) -> Decimal:
    active = s.scalars(select(MarketingCampaign).where(MarketingCampaign.tenant_id == tenant_id,
                                                       MarketingCampaign.status.in_(["active", "pending_approval"])))
    today = date.today()
    days_left = (date(today.year + (today.month == 12), today.month % 12 + 1, 1) - today).days
    return sum((min(c.daily_budget * days_left, c.total_budget - c.spend_to_date) for c in active), Decimal(0))


@router.post("/campaigns", status_code=202)
def create_campaign(tenant_id: str, body: CampaignIn, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    settings = get_settings()
    problem = audience_problem(body.audience)
    if problem:
        raise HTTPException(422, problem)
    if body.daily_budget > Decimal(str(settings.ad_daily_cap_usd)):
        raise HTTPException(422, f"daily budget above the cap ({settings.ad_daily_cap_usd} USD)")
    if body.total_budget < body.daily_budget:
        raise HTTPException(422, "total budget must cover at least one day")
    for pid in body.product_ids:
        owned(s.get(Product, pid), tenant_id, "product")
    today = date.today()
    days_left = (date(today.year + (today.month == 12), today.month % 12 + 1, 1) - today).days
    new = min(body.daily_budget * days_left, body.total_budget)
    if committed_this_month(s, tenant_id) + new > Decimal(str(settings.ad_monthly_cap_usd)):
        raise HTTPException(422, f"this would commit more than the monthly ad cap ({settings.ad_monthly_cap_usd} USD)")
    c = MarketingCampaign(tenant_id=tenant_id, **body.model_dump())
    s.add(c)
    s.flush()
    return {"campaign_id": c.id, "job_id": enqueue(s, tenant_id, "campaign.draft", "marketing", f"camp:{c.id}", campaign_id=c.id).id}


class SpendIn(BaseModel):
    day: date
    amount: Decimal = Field(ge=0)
    attributed_revenue: Decimal = Field(default=Decimal(0), ge=0)


@router.post("/campaigns/{cid}/spend")
def record_spend(tenant_id: str, cid: str, body: SpendIn, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(MarketingCampaign, cid), tenant_id, "campaign")
    c.spend_to_date += body.amount
    c.attributed_revenue += body.attributed_revenue
    s.add(Spend(tenant_id=tenant_id, agent="marketing", provider=c.channel, purpose="ads", units=1, cost_usd=body.amount))
    if c.spend_to_date >= c.total_budget and c.status == "active":
        c.status = "ended"
        s.add(Task(tenant_id=tenant_id, kind="pause_campaign", title=f"Stop '{c.name}' in {c.channel}: total budget reached"))
        providers.alerts_for(get_settings()).notify("Ad budget reached", f"{c.name} on {c.channel} reached ${c.total_budget}")
    audit.record(s, tenant_id, p.actor, "campaign.spend", "campaign", c.id, amount=str(body.amount), day=str(body.day))
    return {"spend_to_date": str(c.spend_to_date), "status": c.status}


@router.get("/campaigns")
def list_campaigns(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(c) for c in s.scalars(select(MarketingCampaign).where(MarketingCampaign.tenant_id == tenant_id)
                                           .order_by(MarketingCampaign.created_at.desc()))]


@router.post("/royalties/imports", status_code=202)
async def upload_royalties(tenant_id: str, period: str = Form(pattern=r"^\d{4}-\d{2}$"), file: UploadFile = File(...),
                           p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    data, ext = await read_upload(file)
    if ext not in (".csv", ".tsv", ".xlsx"):
        raise HTTPException(400, "royalty reports must be CSV, TSV or XLSX")
    digest = sha256(data)
    if s.scalar(select(RoyaltyImport.id).where(RoyaltyImport.tenant_id == tenant_id, RoyaltyImport.sha256 == digest)):
        raise HTTPException(409, "this report was already imported")
    imp = RoyaltyImport(tenant_id=tenant_id, filename=safe_name(file.filename or "report"), sha256=digest, period=period,
                        imported_by=p.email)
    s.add(imp)
    s.flush()
    key = f"{tenant_id}/imports/royalties-{imp.id}{ext}"
    providers.store_for(get_settings()).put(key, data)
    return {"import_id": imp.id, "job_id": enqueue(s, tenant_id, "royalty.import", "analytics", f"royalty:{imp.id}",
                                                   import_id=imp.id, storage_key=key, ext=ext).id}


@router.post("/reconcile", status_code=202)
def reconcile_now(tenant_id: str, _: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    return {"job_id": enqueue(s, tenant_id, "sales.reconcile", "analytics").id}


@router.post("/reports/weekly", status_code=202)
def weekly_now(tenant_id: str, _: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    return {"job_id": enqueue(s, tenant_id, "report.weekly", "analytics", f"weekly:{utcnow().timestamp()}").id}


@router.get("/dashboard")
def kpis(tenant_id: str, days: int = Query(30, ge=7, le=366), _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    since = date.today() - timedelta(days=days)
    metrics = list(s.scalars(select(SalesMetric).where(SalesMetric.tenant_id == tenant_id, SalesMetric.day >= since)))
    by_channel, by_format = {}, {}
    for m in metrics:
        by_channel[m.channel] = by_channel.get(m.channel, Decimal(0)) + m.gross
        prod = s.get(Product, m.product_id) if m.product_id else None
        fmt = prod.format if prod else "unknown"
        by_format[fmt] = by_format.get(fmt, Decimal(0)) + m.gross
    jobs = s.execute(select(Job.bot, Job.status, func.count()).where(Job.tenant_id == tenant_id,
                                                                     Job.created_at >= utcnow() - timedelta(days=7))
                     .group_by(Job.bot, Job.status)).all()
    agents: dict[str, dict] = {}
    for bot, status, n in jobs:
        agents.setdefault(bot, {})[status.value if hasattr(status, "value") else status] = n
    perf = performance_safe(s, tenant_id)
    return {"days": days, "gross_revenue": str(sum(by_channel.values(), Decimal(0))),
            "revenue_by_channel": {k: str(v) for k, v in by_channel.items()},
            "revenue_by_format": {k: str(v) for k, v in by_format.items()},
            "units": sum(m.units for m in metrics), "net": str(sum((m.net for m in metrics), Decimal(0))),
            "published_books": s.scalar(select(func.count(Story.id)).where(Story.tenant_id == tenant_id,
                                                                            Story.published_at.is_not(None))) or 0,
            "stories_in_production": dict(s.execute(select(Story.state, func.count()).where(Story.tenant_id == tenant_id)
                                                    .group_by(Story.state)).all()),
            "pending_approvals": s.scalar(select(func.count(Approval.id)).where(Approval.tenant_id == tenant_id,
                                                                                Approval.status == ApprovalStatus.pending)) or 0,
            "open_tasks": s.scalar(select(func.count(Task.id)).where(Task.tenant_id == tenant_id, Task.status == "open")) or 0,
            "dead_jobs": s.scalar(select(func.count(Job.id)).where(Job.tenant_id == tenant_id, Job.status == JobStatus.dead)) or 0,
            "agents": agents, "categories": perf["categories"], "top_stories": perf["stories"][:10]}


def performance_safe(s: Session, tenant_id: str) -> dict:
    from types import SimpleNamespace

    return performance(SimpleNamespace(session=s, tenant_id=tenant_id))  # performance() needs only these two


@router.get("/budgets")
def budgets(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    settings = get_settings()
    import json as _json

    caps = _json.loads(settings.agent_budgets_usd)
    return {"agents": {a: {"cap_usd": cap, "spent_usd": str(agent_month_spend(s, tenant_id, a).quantize(Decimal("0.01")))}
                       for a, cap in caps.items()},
            "story_budget_cap_usd": settings.story_budget_usd,
            "ads": {"daily_cap_usd": settings.ad_daily_cap_usd, "monthly_cap_usd": settings.ad_monthly_cap_usd,
                    "committed_this_month_usd": str(committed_this_month(s, tenant_id))}}


# ============================================================================================ approvals, tasks, jobs, audit
class DecisionIn(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=2000)


@router.get("/approvals")
def list_approvals(tenant_id: str, status: str = "pending", _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(a) for a in s.scalars(select(Approval).where(Approval.tenant_id == tenant_id,
                                                                  Approval.status == ApprovalStatus(status))
                                           .order_by(Approval.created_at))]


@router.post("/approvals/{aid}/decision")
def decide(tenant_id: str, aid: str, body: DecisionIn, p: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Approval, aid), tenant_id, "approval")
    check_role(s, tenant_id, p, a.required_role if a.required_role in ROLES else "owner")
    if a.requested_by == p.email:
        raise HTTPException(403, "you cannot approve your own request")
    if body.approve and a.action == "campaign.launch":
        # Re-check at decision time: other campaigns may have been approved since this one was drafted.
        if committed_this_month(s, tenant_id) > Decimal(str(get_settings().ad_monthly_cap_usd)):
            raise HTTPException(409, "approving this would exceed the monthly ad cap; lower a budget first")
    if body.approve and a.action == "shopify.publish":
        st = s.get(Story, a.payload.get("story_id"))
        if st is None or st.state != "HUMAN_APPROVED":
            raise HTTPException(409, "the story is no longer editor-approved in this version")
    try:
        approvals_mod.decide(s, a, approve=body.approve, decided_by=p.email, note=body.note)
    except approvals_mod.ApprovalError as e:
        raise HTTPException(409, str(e)) from e
    if not body.approve:
        if a.action == "refund.issue":
            s.get(Refund, a.payload["refund_id"]).status = "declined"
        if a.action == "campaign.launch":
            s.get(MarketingCampaign, a.payload["campaign_id"]).status = "draft"
        if a.action == "purchase_order.send":
            s.get(PurchaseOrder, a.payload["po_id"]).status = "cancelled"
    return {"status": a.status.value}


@router.get("/tasks")
def list_tasks(tenant_id: str, status: str = "open", _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(t) for t in s.scalars(select(Task).where(Task.tenant_id == tenant_id, Task.status == status)
                                           .order_by(Task.created_at.desc()).limit(300))]


@router.post("/tasks/{tid}/close")
def close_task(tenant_id: str, tid: str, p: Principal = Depends(PRODUCER), s: Session = Depends(get_session)) -> dict:
    t = owned(s.get(Task, tid), tenant_id, "task")
    t.status, t.closed_by, t.closed_at = "done", p.email, utcnow()
    return {"status": "done"}


@router.get("/jobs")
def list_jobs(tenant_id: str, status: str | None = None, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Job).where(Job.tenant_id == tenant_id).order_by(Job.created_at.desc()).limit(300)
    if status:
        stmt = stmt.where(Job.status == JobStatus(status))
    return [{k: getattr(j, k) for k in ("id", "type", "bot", "status", "attempts", "last_error", "story_id", "created_at")}
            for j in s.scalars(stmt)]


@router.post("/jobs/{jid}/replay")
def replay(tenant_id: str, jid: str, p: Principal = Depends(PUBLISHER), s: Session = Depends(get_session)) -> dict:
    job = owned(s.get(Job, jid), tenant_id, "job")
    if job.status != JobStatus.dead:
        raise HTTPException(409, "only dead-letter jobs can be replayed")
    q.requeue_dead(s, job, p.actor)
    return {"status": job.status.value}


@router.get("/audit")
def audit_log(tenant_id: str, entity_id: str | None = None, limit: int = Query(200, le=2000),
              p: Principal = Depends(PUBLISHER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(AuditEvent).where(AuditEvent.tenant_id == tenant_id).order_by(AuditEvent.id.desc()).limit(limit)
    if entity_id:
        stmt = stmt.where(AuditEvent.entity_id == entity_id)
    return [row_dict(e) for e in s.scalars(stmt)]


from ebookflow.storefront import public_router  # noqa: E402

app.include_router(router)
app.include_router(public_router)
