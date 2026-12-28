"""HTTP API for flooring companies (contractor journey, overview section 06) and the app's pages.

Every route is scoped to a company and checks the caller's role (installer < estimator < manager < owner). A
company works on its own projects, and on homeowner projects only through the homeowner's share, within its scopes.
Quantities and prices come from the estimating engine; proposals reach customers only after a manager approves;
final proposals need verified measurements and a manager's sign-off.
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

from floorflow import approvals as approvals_mod
from floorflow import audit, checks, plans, providers, web
from floorflow.apiutil import ESTIMATOR, INSTALLER, MANAGER, OWNER, enqueue, human_approval, owned, row_dict, tenant
from floorflow.auth import (
    ROLES,
    Principal,
    check_role,
    current_principal,
    has_scope,
    platform_admin,
    rank,
    require_project,
    role_in,
)
from floorflow.config import get_settings
from floorflow.db import get_session, init_db
from floorflow.models import (
    Approval,
    ApprovalStatus,
    AuditEvent,
    BillingEvent,
    Capture,
    Communication,
    Crew,
    DesignOption,
    Estimate,
    Feedback,
    Homeowner,
    Installation,
    Invoice,
    JobCost,
    Lead,
    MaterialOrder,
    MeasurementVerification,
    Membership,
    Notification,
    Product,
    ProductRevision,
    Project,
    ProjectShare,
    Proposal,
    RateCard,
    RoomModel,
    Tenant,
    utcnow,
)
from floorflow.services import catalog, crm, estimating, geometry, model3d, pilot
from floorflow.workflows import add_capture, create_design, read_upload, save_rooms

APPS = Path(get_settings().apps_dir) if get_settings().apps_dir else Path(__file__).resolve().parents[1] / "apps"
EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


@asynccontextmanager
async def lifespan(_: FastAPI):
    from floorflow import telemetry
    from floorflow.logs import setup_logging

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
app = FastAPI(title="FloorFlow", version="0.1.0", lifespan=lifespan, docs_url=None if _settings.is_production else "/docs",
              redoc_url=None, openapi_url=None if _settings.is_production else "/openapi.json")
web.install(app)
router = APIRouter(prefix="/tenants/{tenant_id}", dependencies=[Depends(current_principal)])


def project_for(s: Session, p: Principal, tenant_id: str, project_id: str, scope: str = "design") -> Project:
    return require_project(s, p, tenant_id, project_id, scope)


def in_project(s: Session, p: Principal, tenant_id: str, model, row_id: str, what: str, scope: str = "design"):
    row = s.get(model, row_id)
    if row is None:
        raise HTTPException(404, f"{what} not found")
    project_for(s, p, tenant_id, row.project_id, scope)
    if row.tenant_id not in (tenant_id, s.get(Project, row.project_id).tenant_id):
        raise HTTPException(404, f"{what} not found")  # another company's work on a shared project
    return row


def project_view(s: Session, tenant_id: str, project: Project) -> dict:
    d = row_dict(project, "address", "customer_email", "customer_phone", "customer_name")
    d.update(customer_name=None, customer_email=None, customer_phone=None, address=None)
    own = project.tenant_id == tenant_id
    if own or has_scope(s, tenant_id, project, "contact"):
        if own:
            d.update(customer_name=project.customer_name, customer_email=project.customer_email, customer_phone=project.customer_phone)
        elif project.homeowner_id:
            h = s.get(Homeowner, project.homeowner_id)
            d.update(customer_name=h.name, customer_email=h.email, customer_phone=h.phone)
    if own or has_scope(s, tenant_id, project, "address"):
        d["address"] = project.address
    d["shared"] = not own
    if not own:
        share = s.scalar(select(ProjectShare).where(ProjectShare.project_id == project.id, ProjectShare.company_id == tenant_id))
        d["scopes"] = share.scopes if share else []
    return d


# ============================================================================================ public pages
@app.get("/health", include_in_schema=False)
def health() -> dict:
    return {"ok": True}


@app.get("/ready", include_in_schema=False)
def ready() -> dict:
    problems = checks.readiness(get_settings())
    if problems:
        raise HTTPException(503, {"ready": False, "problems": problems})
    return {"ready": True}


def _page(name: str) -> str:
    return (APPS / name / "index.html").read_text()


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def contractor_app() -> str:
    return _page("contractor")


@app.get("/home", response_class=HTMLResponse, include_in_schema=False)
def homeowner_app() -> str:
    return _page("homeowner")


@app.get("/p", response_class=HTMLResponse, include_in_schema=False)
def proposal_page() -> str:
    return (APPS / "homeowner" / "proposal.html").read_text()


_VENDOR = {"three.module.min.js", "three.core.min.js", "OrbitControls.js", "viewer.js", "LICENSE-three.txt"}


@app.get("/static/{name}", include_in_schema=False)
def static(name: str) -> FileResponse:
    if name not in _VENDOR:
        raise HTTPException(404, "not found")
    media = "text/javascript" if name.endswith(".js") else "text/plain"
    return FileResponse(APPS / "vendor" / name, media_type=media, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/me")
def me(p: Principal = Depends(current_principal), s: Session = Depends(get_session)) -> dict:
    out = []
    for m in s.scalars(select(Membership).where(Membership.email == p.email)):
        t = s.get(Tenant, m.tenant_id)
        out.append({"tenant_id": t.id, "name": t.name, "kind": t.kind, "role": m.role, "modules": t.modules, "branding": t.branding})
    return {"email": p.email, "platform_admin": p.platform_admin, "auth": p.via, "memberships": out}


# ============================================================================================ companies
class CompanyIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str = Field(pattern=r"^[a-z0-9-]{3,80}$")
    kind: str = Field(default="contractor", pattern="^(contractor|retailer|designer)$")
    modules: list[str] = Field(default_factory=list)
    owner_email: str = Field(pattern=EMAIL)
    branding: dict = Field(default_factory=dict)
    service_area: dict = Field(default_factory=dict)
    flooring_types: list[str] = Field(default_factory=list)


@app.post("/tenants", status_code=201)
def create_company(body: CompanyIn, p: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> dict:
    if s.scalar(select(Tenant).where(Tenant.slug == body.slug)) or body.slug == "homeowners":
        raise HTTPException(409, "slug taken")
    if set(body.modules) - set(plans.MODULES):
        raise HTTPException(422, f"modules must be among {sorted(plans.MODULES)}")
    if set(body.flooring_types) - set(estimating.CATEGORIES):
        raise HTTPException(422, f"flooring types must be among {sorted(estimating.CATEGORIES)}")
    t = Tenant(name=body.name, slug=body.slug, kind=body.kind, modules=body.modules, branding={"display_name": body.name, **body.branding},
               service_area=body.service_area, flooring_types=body.flooring_types)
    s.add(t)
    s.flush()
    s.add(Membership(tenant_id=t.id, email=body.owner_email.lower(), role="owner", created_by=p.email))
    audit.record(s, t.id, p.actor, "tenant.created", "tenant", t.id, kind=body.kind, modules=body.modules)
    return {"id": t.id, "slug": t.slug}


@app.post("/tenants/{tenant_id}/verify")
def verify_company(tenant_id: str, note: str = Query(min_length=3, max_length=300), p: Principal = Depends(platform_admin),
                   s: Session = Depends(get_session)) -> dict:
    """Platform check of licence and insurance; shown to homeowners as 'verified'."""
    t = tenant(s, tenant_id)
    t.verified_at = utcnow()
    audit.record(s, t.id, p.actor, "company.verified", "tenant", t.id, note=note)
    return {"verified_at": t.verified_at}


@router.get("")
def get_company(tenant_id: str, _: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    return {**row_dict(t, "stripe_customer_id", "stripe_subscription_id"), "module_catalog": plans.MODULES}


class ProfileIn(BaseModel):
    branding: dict | None = None  # display_name, primary_color, phone, website, license
    service_area: dict | None = None  # {"zips": [...], "zip3": [...]}
    flooring_types: list[str] | None = None
    settings: dict | None = None  # warranty, price_change_approval, lead_fee_accepted


@router.patch("/profile")
def update_profile(tenant_id: str, body: ProfileIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    if body.branding is not None:
        allowed = {"display_name", "primary_color", "phone", "website", "license"}
        t.branding = {**(t.branding or {}), **{k: str(v)[:200] for k, v in body.branding.items() if k in allowed}}
    if body.service_area is not None:
        t.service_area = {"zips": [str(z)[:5] for z in body.service_area.get("zips", [])][:500],
                          "zip3": [str(z)[:3] for z in body.service_area.get("zip3", [])][:100]}
    if body.flooring_types is not None:
        if set(body.flooring_types) - set(estimating.CATEGORIES):
            raise HTTPException(422, "unknown flooring type")
        t.flooring_types = body.flooring_types
    if body.settings is not None:
        allowed = {"warranty", "price_change_approval", "lead_fee_accepted"}
        fee = body.settings.get("lead_fee_accepted")
        if fee not in (None, False, ""):
            try:  # the per-lead fee the company agreed to, as disclosed in its marketplace agreement
                if not 0 < Decimal(str(fee)) <= 500:
                    raise ValueError
            except (ArithmeticError, ValueError) as e:
                raise HTTPException(422, "lead_fee_accepted is the agreed fee per lead in dollars (0-500), or false") from e
        t.settings = {**(t.settings or {}), **{k: v for k, v in body.settings.items() if k in allowed}}
    audit.record(s, tenant_id, p.actor, "company.profile_updated", "tenant", tenant_id)
    return row_dict(t, "stripe_customer_id", "stripe_subscription_id")


class MemberIn(BaseModel):
    email: str = Field(pattern=EMAIL, max_length=320)
    name: str | None = Field(default=None, max_length=200)
    role: str = Field(pattern="^(" + "|".join(ROLES) + ")$")


@router.get("/members")
def list_members(tenant_id: str, _: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(m) for m in s.scalars(select(Membership).where(Membership.tenant_id == tenant_id).order_by(Membership.email))]


@router.put("/members")
def put_member(tenant_id: str, body: MemberIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    if rank(body.role) > rank(role_in(s, tenant_id, p)):
        raise HTTPException(403, "you cannot grant a role above your own")
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == body.email.lower()))
    if m is None:
        m = Membership(tenant_id=tenant_id, email=body.email.lower(), created_by=p.email)
        s.add(m)
    m.role, m.name = body.role, body.name
    s.flush()
    audit.record(s, tenant_id, p.actor, "member.updated", "membership", m.id, role=body.role)
    return row_dict(m)


@router.delete("/members/{email}")
def remove_member(tenant_id: str, email: str, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == email.lower()))
    if m is None:
        raise HTTPException(404, "member not found")
    if m.role == "owner" and s.scalar(select(func.count(Membership.id)).where(Membership.tenant_id == tenant_id, Membership.role == "owner")) == 1:
        raise HTTPException(409, "the company needs at least one owner")
    s.delete(m)
    audit.record(s, tenant_id, p.actor, "member.removed", "membership", m.id)
    return {"removed": email}


# ============================================================================================ catalog & rates
@router.post("/catalog/import", status_code=202)
async def import_catalog(tenant_id: str, file: UploadFile = File(...), p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    ext, data = await read_upload(file)
    if ext != ".csv":
        raise HTTPException(422, "upload a CSV catalog")
    key = providers.store_for(get_settings()).put(f"{tenant_id}/catalog/{secrets.token_hex(8)}.csv", data)
    job = enqueue(s, tenant_id, "catalog.import", "materials", key=f"catalog:{key}", document_key=key)
    return {"job_id": job.id}


@router.get("/catalog")
def list_catalog(tenant_id: str, category: str | None = None, _: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Product).where(Product.tenant_id == tenant_id)
    if category:
        stmt = stmt.where(Product.category == category)
    out = []
    for prod in s.scalars(stmt.order_by(Product.category, Product.name)):
        rev = catalog.current_revision(s, prod.id)
        out.append({**row_dict(prod), "price": row_dict(rev) if rev else None})
    return out


@router.get("/catalog/{product_id}/revisions")
def revisions(tenant_id: str, product_id: str, _: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> list[dict]:
    owned(s.get(Product, product_id), tenant_id, "product")
    return [row_dict(r) for r in s.scalars(select(ProductRevision).where(ProductRevision.product_id == product_id)
                                           .order_by(ProductRevision.created_at.desc()))]


@router.post("/catalog/{product_id}/texture")
async def upload_texture(tenant_id: str, product_id: str, authorized: bool = Form(...), source: str = Form(..., min_length=3, max_length=200),
                         tile_ft: float = Form(..., gt=0, le=20), file: UploadFile = File(...), p: Principal = Depends(MANAGER),
                         s: Session = Depends(get_session)) -> dict:
    """A product texture (albedo) with the manufacturer's permission recorded. Without authorization it is stored
    but never shown; the visualizer uses a neutral stand-in at the product's real size."""
    prod = owned(s.get(Product, product_id), tenant_id, "product")
    ext, data = await read_upload(file)
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        raise HTTPException(422, "upload an image")
    key = providers.store_for(get_settings()).put(f"{tenant_id}/textures/{prod.id}/albedo{ext}", data)
    prod.textures = {**(prod.textures or {}), "albedo": key, "tile_ft": tile_ft}
    prod.texture_authorized, prod.texture_source = authorized, source
    audit.record(s, tenant_id, p.actor, "product.texture", "product", prod.id, authorized=authorized)
    return {"textures": prod.textures, "authorized": authorized}


class RateCardIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    market: str | None = Field(default=None, max_length=40)
    rates: dict


@router.post("/rate-cards", status_code=201)
def create_rate_card(tenant_id: str, body: RateCardIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    """A new version of the named rate card; older versions stay with the estimates that used them."""
    try:
        merged = estimating.merged_rates(body.rates)
        for cat, v in merged["categories"].items():
            if v.get("labor_sqft") not in (None, ""):
                Decimal(str(v["labor_sqft"]))
            if not 0 <= float(v.get("waste", 0.1)) <= 0.5:
                raise ValueError(f"{cat}: waste must be 0-50%")
        for k in ("markup_pct", "overhead_pct", "discount_limit_pct"):
            if not 0 <= Decimal(str(merged.get(k) or 0)) <= 2:
                raise ValueError(f"{k} out of range")
    except (ValueError, ArithmeticError) as e:
        raise HTTPException(422, f"invalid rates: {e}") from e
    prev = s.scalar(select(RateCard).where(RateCard.tenant_id == tenant_id, RateCard.name == body.name, RateCard.active.is_(True)))
    version = 1
    if prev is not None:
        prev.active, version = False, prev.version + 1
    card = RateCard(tenant_id=tenant_id, name=body.name, market=body.market, rates=body.rates, version=version, created_by=p.email)
    s.add(card)
    s.flush()
    audit.record(s, tenant_id, p.actor, "rate_card.saved", "rate_card", card.id, version=version)
    return row_dict(card)


@router.get("/rate-cards")
def list_rate_cards(tenant_id: str, _: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    cards = [row_dict(c) for c in s.scalars(select(RateCard).where(RateCard.tenant_id == tenant_id, RateCard.active.is_(True)))]
    return {"cards": cards, "defaults": estimating.DEFAULT_RATES, "categories": estimating.CATEGORIES,
            "note": "The defaults are the overview's illustrative rates; replace them with your own."}


# ============================================================================================ projects
class ProjectIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    customer_name: str | None = Field(default=None, max_length=200)
    customer_email: str | None = Field(default=None, pattern=EMAIL)
    customer_phone: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=300)
    zip: str | None = Field(default=None, pattern=r"^\d{5}$")
    property_type: str = Field(default="residential", pattern="^(residential|commercial)$")
    scope: str | None = Field(default=None, max_length=4000)
    budget_min: Decimal | None = Field(default=None, ge=0)
    budget_max: Decimal | None = Field(default=None, ge=0)


@router.post("/projects", status_code=201)
def create_project(tenant_id: str, body: ProjectIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    pr = Project(tenant_id=tenant_id, source="contractor", created_by=p.email, **body.model_dump())
    s.add(pr)
    s.flush()
    audit.record(s, tenant_id, p.actor, "project.created", "project", pr.id)
    return {"id": pr.id}


@router.get("/projects")
def list_projects(tenant_id: str, _: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> list[dict]:
    return crm.project_rows(s, tenant_id, limit=200)


@router.get("/projects/{project_id}")
def get_project(tenant_id: str, project_id: str, p: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> dict:
    pr = project_for(s, p, tenant_id, project_id)
    d = project_view(s, tenant_id, pr)
    d["models"] = [{"id": m.id, "version": m.version, "source": m.source, "scale_status": m.scale_status, "area": m.total_area_sqft,
                    "reviewed": bool(m.reviewed_at)} for m in s.scalars(select(RoomModel).where(RoomModel.project_id == pr.id)
                                                                         .order_by(RoomModel.version.desc()))]
    d["captures"] = [capture_view(c) for c in visible_captures(s, tenant_id, pr)]
    d["designs"] = [row_dict(o) for o in s.scalars(select(DesignOption).where(DesignOption.project_id == pr.id,
                                                                            DesignOption.tenant_id.in_([tenant_id, pr.tenant_id])))]
    d["estimates"] = [{k: v for k, v in row_dict(e).items() if k not in ("inputs",)}
                      for e in s.scalars(select(Estimate).where(Estimate.project_id == pr.id, Estimate.tenant_id == tenant_id))]
    d["proposals"] = [row_dict(x, "pdf_key") for x in s.scalars(select(Proposal).where(Proposal.project_id == pr.id, Proposal.tenant_id == tenant_id))]
    return d


class StageIn(BaseModel):
    stage: str = Field(pattern="^(inquiry|measuring|designing|estimating|proposal|accepted|scheduled|installing|completed|lost)$")
    lost_reason: str | None = Field(default=None, max_length=200)


@router.patch("/projects/{project_id}/stage")
def set_stage(tenant_id: str, project_id: str, body: StageIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    pr = owned(s.get(Project, project_id), tenant_id, "project")
    pr.stage, pr.lost_reason = body.stage, body.lost_reason
    return {"stage": pr.stage}


# ---------------------------------------------------------------------------------------------- captures
def visible_captures(s: Session, tenant_id: str, pr: Project) -> list[Capture]:
    rows = list(s.scalars(select(Capture).where(Capture.project_id == pr.id).order_by(Capture.created_at)))
    out = []
    for c in rows:
        if c.tenant_id == tenant_id:
            out.append(c)
        elif c.kind == "floor_plan" and has_scope(s, tenant_id, pr, "plans"):
            out.append(c)
        elif c.kind != "floor_plan" and has_scope(s, tenant_id, pr, "photos"):
            out.append(c)
    return out


def capture_view(c: Capture) -> dict:
    return {"id": c.id, "kind": c.kind, "room_name": c.room_name, "status": c.status, "width": c.width, "height": c.height,
            "analysis": {k: v for k, v in (c.analysis or {}).items() if k not in ("mask_key", "plan_png")},
            "calibration": c.calibration, "created_at": c.created_at}


@router.post("/projects/{project_id}/captures", status_code=202)
async def upload_capture(tenant_id: str, project_id: str, file: UploadFile = File(...), kind: str | None = Form(None),
                         room_name: str | None = Form(None), p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    pr = project_for(s, p, tenant_id, project_id)
    ext, data = await read_upload(file)
    if kind not in (None, "photo", "floor_plan", "video", "roomplan", "point_cloud"):
        raise HTTPException(422, "unknown capture kind")
    if kind in ("floor_plan", "roomplan", "point_cloud"):
        plans.require(tenant(s, tenant_id), "measure")
    cap = add_capture(s, tenant_id, pr, ext, data, p.actor, kind=kind, room_name=room_name)
    return capture_view(cap)


def _capture_for(s, p, tenant_id, capture_id) -> Capture:
    c = s.get(Capture, capture_id)
    if c is None:
        raise HTTPException(404, "capture not found")
    pr = project_for(s, p, tenant_id, c.project_id)
    if c not in visible_captures(s, tenant_id, pr):
        raise HTTPException(404, "capture not found")
    return c


@router.get("/captures/{capture_id}/image")
def capture_image(tenant_id: str, capture_id: str, variant: str = Query("original", pattern="^(original|mask|plan)$"),
                  p: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> Response:
    c = _capture_for(s, p, tenant_id, capture_id)
    key = {"original": c.storage_key if c.kind == "photo" else None, "mask": c.analysis.get("mask_key"),
           "plan": c.analysis.get("plan_png")}[variant]
    if not key:
        raise HTTPException(404, "no image")
    return Response(providers.store_for(get_settings()).get(key), media_type="image/png" if key.endswith(".png") else "image/jpeg")


class CalibrationIn(BaseModel):
    p1: list[float] = Field(min_length=2, max_length=2)
    p2: list[float] = Field(min_length=2, max_length=2)
    length_ft: float = Field(gt=0, le=500)


@router.post("/captures/{capture_id}/calibration", status_code=202)
def calibrate(tenant_id: str, capture_id: str, body: CalibrationIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    c = _capture_for(s, p, tenant_id, capture_id)
    if c.kind != "floor_plan":
        raise HTTPException(409, "only floor plans are calibrated")
    plans.require(tenant(s, tenant_id), "measure")
    try:
        fpp = geometry.feet_per_pixel(tuple(body.p1), tuple(body.p2), body.length_ft)
    except geometry.GeometryError as e:
        raise HTTPException(422, str(e)) from e
    c.calibration = {**body.model_dump(), "ft_per_px": fpp, "by": p.email, "at": utcnow().isoformat()}
    job = enqueue(s, c.tenant_id, "plan.trace", "measurement", key=f"trace:{c.id}:{c.calibration['at']}", project_id=c.project_id, capture_id=c.id)
    return {"job_id": job.id, "ft_per_px": round(fpp, 5)}


class FloorIn(BaseModel):
    quad: list[list[float]] = Field(min_length=4, max_length=4)
    floor_size_ft: list[float] | None = Field(default=None, min_length=2, max_length=2)


@router.put("/captures/{capture_id}/floor")
def confirm_floor(tenant_id: str, capture_id: str, body: FloorIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    c = _capture_for(s, p, tenant_id, capture_id)
    c.analysis = {**c.analysis, "floor_quad_confirmed": body.quad, **({"floor_size_ft": body.floor_size_ft} if body.floor_size_ft else {})}
    return capture_view(c)


# ---------------------------------------------------------------------------------------------- room models
class RoomsIn(BaseModel):
    rooms: list[dict] = Field(min_length=1, max_length=60)
    note: str | None = Field(default=None, max_length=300)


@router.post("/projects/{project_id}/models", status_code=201)
def save_model(tenant_id: str, project_id: str, body: RoomsIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    """Corrected geometry (rooms, zones, exclusions, doorways, stairs) as a new version."""
    pr = project_for(s, p, tenant_id, project_id)
    prev = s.scalar(select(RoomModel).where(RoomModel.project_id == pr.id).order_by(RoomModel.version.desc()))
    scale = prev.scale_status if prev is not None and prev.scale_status in ("calibrated", "scanned", "verified") else "approximate"
    m = save_rooms(s, pr, body.rooms, "manual", p.actor, tenant_id if pr.tenant_id != tenant_id else None, scale)
    enqueue(s, tenant_id, "model.build", "modeling", key=f"build:{m.id}", project_id=pr.id, room_model_id=m.id)
    return {"id": m.id, "version": m.version, "area": m.total_area_sqft, "flags": m.flags, "scale_status": m.scale_status}


def _model(s, p, tenant_id, model_id) -> RoomModel:
    return in_project(s, p, tenant_id, RoomModel, model_id, "room model")


@router.get("/models/{model_id}")
def get_model(tenant_id: str, model_id: str, p: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> dict:
    m = _model(s, p, tenant_id, model_id)
    return {**row_dict(m), "metrics": geometry.model_metrics(m.rooms)}


@router.get("/models/{model_id}/takeoff.svg")
def takeoff_svg(tenant_id: str, model_id: str, p: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> Response:
    m = _model(s, p, tenant_id, model_id)
    pr = s.get(Project, m.project_id)
    return Response(geometry.takeoff_svg(m.rooms, f"{pr.title}: takeoff v{m.version}"), media_type="image/svg+xml",
                    headers={"Content-Disposition": f'attachment; filename="takeoff-v{m.version}.svg"'})


@router.get("/models/{model_id}/model.gltf")
def model_gltf(tenant_id: str, model_id: str, design_option_id: str | None = None, p: Principal = Depends(INSTALLER),
               s: Session = Depends(get_session)) -> Response:
    m = _model(s, p, tenant_id, model_id)
    finishes = {}
    if design_option_id:
        opt = in_project(s, p, tenant_id, DesignOption, design_option_id, "design")
        for sel in opt.selections:
            prod = s.get(Product, sel["product_id"])
            if prod and not sel.get("zone_id"):
                finishes[sel["room_id"]] = {"color": prod.color_hex, "uv_ft": (prod.length_in or 48) / 12}
    return Response(model3d.gltf_bytes(m.rooms, finishes), media_type="model/gltf+json",
                    headers={"Content-Disposition": f'attachment; filename="room-model-v{m.version}.gltf"'})


@router.get("/models/{model_id}/waste")
def cut_waste(tenant_id: str, model_id: str, room_id: str, product_id: str, direction_deg: float = 0, p: Principal = Depends(ESTIMATOR),
              s: Session = Depends(get_session)) -> dict:
    """Cut-layout waste suggestion for one room and product (contractor decides the waste factor)."""
    m = _model(s, p, tenant_id, model_id)
    prod = s.get(Product, product_id)
    if prod is None or prod.tenant_id != tenant_id or not (prod.length_in and prod.width_in):
        raise HTTPException(404, "product with plank dimensions not found")
    room = next((r for r in m.rooms if str(r.get("id")) == room_id), None)
    if room is None:
        raise HTTPException(404, "room not found")
    return geometry.suggested_waste(room, prod.length_in, prod.width_in, direction_deg)


@router.post("/models/{model_id}/review")
def review_model(tenant_id: str, model_id: str, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    m = _model(s, p, tenant_id, model_id)
    m.reviewed_by, m.reviewed_at = p.email, utcnow()
    audit.record(s, tenant_id, p.actor, "model.reviewed", "room_model", m.id)
    return {"reviewed_at": m.reviewed_at}


class VerifyIn(BaseModel):
    method: str = Field(pattern="^(laser|tape|site_scan)$")
    rooms: dict[str, float]  # room id -> verified floor area (sq ft)
    conditions: dict = Field(default_factory=dict)  # moisture_pct, subfloor, leveling, existing_floor, notes


@router.post("/models/{model_id}/verify", status_code=201)
def verify_model(tenant_id: str, model_id: str, body: VerifyIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    """Site verification (human only): measured areas and conditions. Beyond the tolerance, correct the model
    and verify the new version before a final proposal."""
    plans.require(tenant(s, tenant_id), "measure")
    m = _model(s, p, tenant_id, model_id)
    ids = {str(r.get("id")) for r in m.rooms if r.get("include", True)}
    if set(body.rooms) != ids:
        raise HTTPException(422, f"give a verified area for each included room: {sorted(ids)}")
    if any(not 1 <= v <= 100_000 for v in body.rooms.values()):
        raise HTTPException(422, "verified areas must be between 1 and 100,000 sq ft")
    dev = geometry.verification_deviation(m.rooms, body.rooms)
    v = MeasurementVerification(tenant_id=tenant_id, project_id=m.project_id, room_model_id=m.id, method=body.method, rooms=body.rooms,
                                conditions=body.conditions, deviation=dev["deviation"], verified_by=p.email)
    s.add(v)
    s.flush()
    within = dev["deviation"] is not None and abs(dev["deviation"]) <= get_settings().measurement_tolerance
    if within:
        m.scale_status = "verified"
    audit.record(s, tenant_id, p.actor, "measurement.verified", "room_model", m.id, deviation=dev["deviation"], method=body.method)
    return {"id": v.id, "deviation": dev, "within_tolerance": within,
            "next": None if within else "correct the room model to the verified dimensions, then verify the new version"}


# ---------------------------------------------------------------------------------------------- designs
class DesignIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    selections: list[dict] = Field(min_length=1, max_length=60)  # {room_id, zone_id?, product_id, pattern, direction_deg}


@router.post("/projects/{project_id}/designs", status_code=202)
def design(tenant_id: str, project_id: str, body: DesignIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    pr = project_for(s, p, tenant_id, project_id)
    opt = create_design(s, tenant_id, pr, body.name, body.selections, p.actor, {tenant_id})
    return row_dict(opt)


@router.get("/designs/{design_id}/previews/{capture_id}")
def design_preview(tenant_id: str, design_id: str, capture_id: str, p: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> Response:
    opt = in_project(s, p, tenant_id, DesignOption, design_id, "design")
    _capture_for(s, p, tenant_id, capture_id)
    key = (opt.previews or {}).get(capture_id)
    if not key:
        raise HTTPException(404, "no preview yet")
    return Response(providers.store_for(get_settings()).get(key), media_type="image/jpeg")


# ---------------------------------------------------------------------------------------------- estimates
class EstimateIn(BaseModel):
    room_model_id: str
    design_option_id: str
    rate_card_id: str | None = None
    # removal, prep, underlayment, baseboard, baseboard_lf, accessories_allowance, fixed_costs, discount_pct, install_method
    options: dict = Field(default_factory=dict)


@router.post("/projects/{project_id}/estimates", status_code=202)
def request_estimate(tenant_id: str, project_id: str, body: EstimateIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    plans.require(tenant(s, tenant_id), "estimate")
    pr = project_for(s, p, tenant_id, project_id)
    m = in_project(s, p, tenant_id, RoomModel, body.room_model_id, "room model")
    opt = in_project(s, p, tenant_id, DesignOption, body.design_option_id, "design")
    if m.project_id != pr.id or opt.project_id != pr.id:
        raise HTTPException(422, "the model and design must belong to this project")
    if body.rate_card_id:
        owned(s.get(RateCard, body.rate_card_id), tenant_id, "rate card")
    job = enqueue(s, tenant_id, "estimate.compute", "cost_estimation", key=f"estimate:{m.id}:{opt.id}:{utcnow().timestamp()}",
                  project_id=pr.id, room_model_id=m.id, design_option_id=opt.id, rate_card_id=body.rate_card_id,
                  options=body.options, created_by=p.email)
    return {"job_id": job.id}


def _estimate(s, p, tenant_id, estimate_id) -> Estimate:
    e = owned(s.get(Estimate, estimate_id), tenant_id, "estimate")
    project_for(s, p, tenant_id, e.project_id)
    return e


@router.get("/estimates/{estimate_id}")
def get_estimate(tenant_id: str, estimate_id: str, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    return row_dict(_estimate(s, p, tenant_id, estimate_id))


@router.post("/estimates/{estimate_id}/review")
def review_estimate(tenant_id: str, estimate_id: str, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    """The contractor reviewed geometry and pricing (human only)."""
    e = _estimate(s, p, tenant_id, estimate_id)
    m = s.get(RoomModel, e.room_model_id)
    if m.reviewed_at is None:
        raise HTTPException(409, "review the room model first")
    if e.rate_card_id is None:
        raise HTTPException(409, "price with your own rate card before review")
    e.reviewed_by, e.reviewed_at = p.email, utcnow()
    if e.status in ("preliminary", "conceptual") and m.scale_status != "unscaled":
        e.status = "reviewed"
    audit.record(s, tenant_id, p.actor, "estimate.reviewed", "estimate", e.id)
    return {"status": e.status}


@router.post("/estimates/{estimate_id}/signoff")
def signoff(tenant_id: str, estimate_id: str, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    """Final estimate: reviewed, measurements verified within tolerance on this model version, manager sign-off.
    Discounts beyond the company's limit need the owner."""
    e = _estimate(s, p, tenant_id, estimate_id)
    if e.reviewed_at is None:
        raise HTTPException(409, "the estimate must be reviewed first")
    m = s.get(RoomModel, e.room_model_id)
    v = s.scalar(select(MeasurementVerification).where(MeasurementVerification.room_model_id == m.id, MeasurementVerification.tenant_id == tenant_id)
                 .order_by(MeasurementVerification.created_at.desc()))
    if v is None or v.deviation is None or abs(v.deviation) > get_settings().measurement_tolerance:
        raise HTTPException(409, "verify the measurements of this room model on site (within tolerance) first")
    if not v.conditions:
        raise HTTPException(409, "record the site conditions (moisture, subfloor, leveling) with the verification")
    if e.totals.get("unpriced"):
        raise HTTPException(409, "price every counted item in the rate card first: " + "; ".join(e.totals["unpriced"]))
    if e.totals.get("discount_needs_owner") and role_in(s, tenant_id, p) != "owner":
        raise HTTPException(403, "this discount is above the company's limit: the owner signs off")
    e.signed_off_by, e.signed_off_at, e.status = p.email, utcnow(), "final"
    audit.record(s, tenant_id, p.actor, "estimate.signed_off", "estimate", e.id, total=str(e.total))
    return {"status": e.status}


# ---------------------------------------------------------------------------------------------- proposals
class ProposalIn(BaseModel):
    kind: str = Field(default="preliminary", pattern="^(preliminary|final)$")
    milestones: list[dict] | None = None
    warranty: str | None = Field(default=None, max_length=2000)
    schedule: str | None = Field(default=None, max_length=1000)


@router.post("/estimates/{estimate_id}/proposals", status_code=202)
def draft_proposal(tenant_id: str, estimate_id: str, body: ProposalIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    plans.require(tenant(s, tenant_id), "estimate")
    e = _estimate(s, p, tenant_id, estimate_id)
    if body.kind == "final" and not (e.status == "final" and e.signed_off_at):
        raise HTTPException(409, "a final proposal needs a verified, reviewed and signed-off estimate")
    job = enqueue(s, tenant_id, "proposal.draft", "proposal", key=f"draft:{e.id}:{utcnow().timestamp()}", project_id=e.project_id,
                  estimate_id=e.id, created_by=p.email, **body.model_dump(exclude_none=True))
    return {"job_id": job.id}


def _proposal(s, p, tenant_id, proposal_id) -> Proposal:
    prop = owned(s.get(Proposal, proposal_id), tenant_id, "proposal")
    project_for(s, p, tenant_id, prop.project_id)
    return prop


@router.get("/proposals/{proposal_id}/pdf")
def proposal_pdf(tenant_id: str, proposal_id: str, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> Response:
    prop = _proposal(s, p, tenant_id, proposal_id)
    if not prop.pdf_key:
        raise HTTPException(404, "not rendered yet")
    return Response(providers.store_for(get_settings()).get(prop.pdf_key), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{prop.number}.pdf"'})


@router.post("/proposals/{proposal_id}/send", status_code=202)
def send_proposal(tenant_id: str, proposal_id: str, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    """A manager's send is the approval; an estimator's request waits for a manager."""
    prop = _proposal(s, p, tenant_id, proposal_id)
    if prop.status not in ("draft", "pending_approval"):
        raise HTTPException(409, f"the proposal is {prop.status}")
    summary = f"Send {prop.kind} proposal {prop.number}"
    if rank(role_in(s, tenant_id, p)) >= rank("manager"):
        appr = human_approval(s, tenant_id, "proposal.send", summary, p, {"proposal_id": prop.id}, project_id=prop.project_id)
        enqueue(s, tenant_id, "proposal.send", "proposal", key=f"send:{prop.id}", project_id=prop.project_id, proposal_id=prop.id,
                approval_id=appr.id)
        return {"status": "sending", "approval_id": appr.id}
    appr = Approval(tenant_id=tenant_id, action="proposal.send", summary=summary, project_id=prop.project_id, requested_by=p.email,
                    required_role="manager", dedupe_key=f"send:{prop.id}",
                    payload={"proposal_id": prop.id, "on_approve": {"type": "proposal.send", "bot": "proposal",
                                                                    "payload": {"proposal_id": prop.id}}})
    s.add(appr)
    prop.status = "pending_approval"
    s.flush()
    return {"status": "pending_approval", "approval_id": appr.id}


# ============================================================================================ CRM
@router.get("/leads")
def leads(tenant_id: str, status: str | None = None, _: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Lead).where(Lead.tenant_id == tenant_id)
    if status:
        stmt = stmt.where(Lead.status == status)
    out = []
    for lead in s.scalars(stmt.order_by(Lead.created_at.desc()).limit(300)):
        pr = s.get(Project, lead.project_id)
        out.append({**row_dict(lead), "project": {"id": pr.id, "title": pr.title, "zip3": (pr.zip or "")[:3],
                                                  "budget_min": pr.budget_min, "budget_max": pr.budget_max,
                                                  "preferences": pr.preferences}})
    return out


class LeadPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(new|contacted|site_visit|proposal|won|lost|declined)$")
    assigned_to: str | None = Field(default=None, pattern=EMAIL)


@router.patch("/leads/{lead_id}")
def update_lead(tenant_id: str, lead_id: str, body: LeadPatch, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    lead = owned(s.get(Lead, lead_id), tenant_id, "lead")
    if body.status:
        lead.status = body.status
        if lead.responded_at is None and body.status != "new":
            lead.responded_at = utcnow()
    if body.assigned_to:
        lead.assigned_to = body.assigned_to.lower()
    return row_dict(lead)


class NoteIn(BaseModel):
    channel: str = Field(default="note", pattern="^(note|phone|email|sms)$")
    direction: str = Field(default="note", pattern="^(in|out|note)$")
    subject: str | None = Field(default=None, max_length=300)
    body: str = Field(min_length=1, max_length=5000)


@router.post("/projects/{project_id}/communications", status_code=201)
def log_communication(tenant_id: str, project_id: str, body: NoteIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    pr = project_for(s, p, tenant_id, project_id)
    c = Communication(tenant_id=tenant_id, project_id=pr.id, status="logged", created_by=p.email, **body.model_dump())
    s.add(c)
    s.flush()
    return row_dict(c)


@router.get("/projects/{project_id}/communications")
def communications(tenant_id: str, project_id: str, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> list[dict]:
    pr = project_for(s, p, tenant_id, project_id)
    return [row_dict(c) for c in s.scalars(select(Communication).where(Communication.tenant_id == tenant_id, Communication.project_id == pr.id)
                                           .order_by(Communication.created_at))]


class DraftMessageIn(BaseModel):
    purpose: str = Field(default="follow_up", pattern="^(follow_up|site_visit|thank_you)$")
    customer_text: str = Field(default="", max_length=4000)


@router.post("/projects/{project_id}/messages/draft", status_code=202)
def draft_message(tenant_id: str, project_id: str, body: DraftMessageIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    pr = project_for(s, p, tenant_id, project_id)
    job = enqueue(s, tenant_id, "message.draft", "contractor_matching", key=f"msg:{pr.id}:{utcnow().timestamp()}", project_id=pr.id,
                  **body.model_dump())
    return {"job_id": job.id}


class CrewIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    sqft_per_day: float = Field(default=500, gt=0, le=10000)


@router.post("/crews", status_code=201)
def add_crew(tenant_id: str, body: CrewIn, _: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    plans.require(tenant(s, tenant_id), "crm")
    c = Crew(tenant_id=tenant_id, **body.model_dump())
    s.add(c)
    s.flush()
    return row_dict(c)


class InstallIn(BaseModel):
    crew_id: str
    start_date: date


@router.post("/projects/{project_id}/installations", status_code=201)
def schedule(tenant_id: str, project_id: str, body: InstallIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    plans.require(tenant(s, tenant_id), "crm")
    pr = project_for(s, p, tenant_id, project_id)
    crew = owned(s.get(Crew, body.crew_id), tenant_id, "crew")
    prop = s.scalar(select(Proposal).where(Proposal.tenant_id == tenant_id, Proposal.project_id == pr.id, Proposal.status == "accepted"))
    if prop is None:
        raise HTTPException(409, "schedule after the customer accepts a proposal")
    est = s.get(Estimate, prop.estimate_id)
    days = max(1, -(-int(est.totals.get("installed_sqft", 0)) // int(crew.sqft_per_day)))
    end = body.start_date + timedelta(days=days - 1)
    clash = s.scalar(select(Installation).where(Installation.crew_id == crew.id, Installation.status != "cancelled",
                                                Installation.start_date <= end, Installation.end_date >= body.start_date))
    if clash:
        raise HTTPException(409, "the crew is booked in that window")
    inst = Installation(tenant_id=tenant_id, project_id=pr.id, crew_id=crew.id, start_date=body.start_date, end_date=end, created_by=p.email)
    s.add(inst)
    if pr.tenant_id == tenant_id:
        pr.stage = "scheduled"
    s.flush()
    return row_dict(inst)


@router.post("/projects/{project_id}/orders", status_code=201)
def reserve_materials(tenant_id: str, project_id: str, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> list[dict]:
    """Reserve the accepted proposal's material quantities, at the pinned revisions."""
    plans.require(tenant(s, tenant_id), "crm")
    pr = project_for(s, p, tenant_id, project_id)
    prop = s.scalar(select(Proposal).where(Proposal.tenant_id == tenant_id, Proposal.project_id == pr.id, Proposal.status == "accepted"))
    if prop is None:
        raise HTTPException(409, "order materials after the customer accepts a proposal")
    if s.scalar(select(MaterialOrder.id).where(MaterialOrder.project_id == pr.id, MaterialOrder.tenant_id == tenant_id)):
        raise HTTPException(409, "materials already reserved")
    est = s.get(Estimate, prop.estimate_id)
    out = []
    for qline in est.quantities:
        rev = s.get(ProductRevision, qline["revision_id"])
        o = MaterialOrder(tenant_id=tenant_id, project_id=pr.id, product_id=qline["product_id"], revision_id=rev.id, units=qline["units"],
                          supplier=rev.supplier, cost=(Decimal(str(qline["purchased_sqft"])) * rev.material_cost_sqft).quantize(Decimal("0.01")),
                          created_by=p.email)
        s.add(o)
        s.flush()
        out.append(row_dict(o))
    return out


class OrderPatch(BaseModel):
    status: str = Field(pattern="^(reserved|ordered|delivered|cancelled)$")


@router.patch("/orders/{order_id}")
def update_order(tenant_id: str, order_id: str, body: OrderPatch, _: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    o = owned(s.get(MaterialOrder, order_id), tenant_id, "order")
    o.status = body.status
    return row_dict(o)


@router.get("/projects/{project_id}/invoices")
def invoices(tenant_id: str, project_id: str, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> list[dict]:
    pr = project_for(s, p, tenant_id, project_id)
    return [row_dict(i) for i in s.scalars(select(Invoice).where(Invoice.tenant_id == tenant_id, Invoice.project_id == pr.id))]


class InvoicePatch(BaseModel):
    status: str = Field(pattern="^(draft|sent|paid|void)$")
    due_date: date | None = None


@router.patch("/invoices/{invoice_id}")
def update_invoice(tenant_id: str, invoice_id: str, body: InvoicePatch, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    inv = owned(s.get(Invoice, invoice_id), tenant_id, "invoice")
    inv.status = body.status
    inv.due_date = body.due_date or inv.due_date
    if body.status == "paid":
        inv.paid_at = utcnow()
    audit.record(s, tenant_id, p.actor, "invoice.updated", "invoice", inv.id, status=body.status)
    return row_dict(inv)


class CostIn(BaseModel):
    category: str = Field(pattern="^(material|labor|subcontract|disposal|other)$")
    amount: Decimal = Field(ge=0, le=1_000_000)
    quantity_sqft: float | None = Field(default=None, ge=0)
    note: str | None = Field(default=None, max_length=300)


@router.post("/projects/{project_id}/costs", status_code=201)
def add_cost(tenant_id: str, project_id: str, body: CostIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    plans.require(tenant(s, tenant_id), "crm")
    pr = project_for(s, p, tenant_id, project_id)
    c = JobCost(tenant_id=tenant_id, project_id=pr.id, created_by=p.email, **body.model_dump())
    s.add(c)
    s.flush()
    return row_dict(c)


@router.get("/command-center")
def command_center(tenant_id: str, start: datetime | None = None, end: datetime | None = None, _: Principal = Depends(ESTIMATOR),
                   s: Session = Depends(get_session)) -> dict:
    end = end or utcnow()
    start = start or end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    from floorflow.management import agent_status

    t = tenant(s, tenant_id)
    out = {"company": (t.branding or {}).get("display_name", t.name),
           "projects": crm.project_rows(s, tenant_id, 20),
           "approvals": [row_dict(a) for a in s.scalars(select(Approval).where(Approval.tenant_id == tenant_id,
                                                                              Approval.status == ApprovalStatus.pending))],
           "notifications": [row_dict(n) for n in s.scalars(select(Notification).where(Notification.tenant_id == tenant_id,
                                                                                      Notification.status == "open")
                                                           .order_by(Notification.created_at.desc()).limit(30))],
           "agents": agent_status(s, tenant_id)}
    if plans.has(t, "crm"):
        out["kpis"] = crm.kpis(s, tenant_id, start, end)
    return out


# ============================================================================================ approvals & notifications
@router.get("/approvals")
def list_approvals(tenant_id: str, _: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> list[dict]:
    out = []
    for a in s.scalars(select(Approval).where(Approval.tenant_id == tenant_id, Approval.status == ApprovalStatus.pending).order_by(Approval.created_at)):
        d = row_dict(a)
        d["payload"] = {k: v for k, v in (a.payload or {}).items() if k not in ("on_approve", "on_reject")}
        if a.payload.get("communication_id"):
            c = s.get(Communication, a.payload["communication_id"])
            d["preview"] = {"subject": c.subject, "body": c.body} if c else None
        out.append(d)
    return out


class DecideIn(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=1000)


@router.post("/approvals/{approval_id}")
def decide(tenant_id: str, approval_id: str, body: DecideIn, p: Principal = Depends(ESTIMATOR), s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Approval, approval_id), tenant_id, "approval")
    check_role(s, tenant_id, p, a.required_role if a.required_role in ROLES else "owner")
    try:
        approvals_mod.decide(s, a, approve=body.approve, decided_by=p.email, note=body.note)
    except approvals_mod.ApprovalError as e:
        raise HTTPException(409, str(e)) from e
    if not body.approve and a.action == "proposal.send":
        prop = s.get(Proposal, a.payload.get("proposal_id"))
        if prop is not None and prop.status == "pending_approval":
            prop.status = "draft"
    return {"id": a.id, "status": a.status.value}


@router.get("/notifications")
def notifications(tenant_id: str, _: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(n) for n in s.scalars(select(Notification).where(Notification.tenant_id == tenant_id, Notification.status == "open")
                                           .order_by(Notification.created_at.desc()).limit(200))]


@router.post("/notifications/{notification_id}/dismiss")
def dismiss(tenant_id: str, notification_id: str, _: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> dict:
    n = owned(s.get(Notification, notification_id), tenant_id, "notification")
    n.status = "dismissed"
    return {"id": n.id}


# ============================================================================================ white label, billing, pilot
class WidgetIn(BaseModel):
    allowed_origins: list[str] = Field(default_factory=list, max_length=10)


@router.put("/widget")
def configure_widget(tenant_id: str, body: WidgetIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    plans.require(t, "white_label")
    for o in body.allowed_origins:
        if not o.startswith("https://") or "/" in o[8:] or "*" in o or " " in o:
            raise HTTPException(422, f"origins look like https://www.example.com (got {o})")
    t.allowed_origins = body.allowed_origins
    t.widget_key = t.widget_key or secrets.token_urlsafe(16)
    audit.record(s, tenant_id, p.actor, "widget.configured", "tenant", tenant_id, origins=len(body.allowed_origins))
    base = get_settings().public_base_url.rstrip("/")
    return {"widget_key": t.widget_key, "embed": f'<iframe src="{base}/v/{t.widget_key}" title="Floor visualizer" '
                                                 'style="width:100%;height:720px;border:0" allow="camera"></iframe>'}


@router.get("/billing")
def billing(tenant_id: str, _: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    since = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    from floorflow.models import LlmUsage

    spend = s.scalar(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= since))
    fees = s.scalar(select(func.coalesce(func.sum(Lead.fee), 0)).where(Lead.tenant_id == tenant_id, Lead.created_at >= since))
    return {"modules": t.modules, "status": t.subscription_status, "catalog": plans.catalog(), "ai_spend_this_month": str(spend),
            "lead_fees_this_month": str(fees)}


@router.post("/billing/checkout")
def checkout(tenant_id: str, module: str = Query(pattern="^(measure|estimate|crm|white_label|visualizer_premium)$"),
             p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    settings = get_settings()
    t = tenant(s, tenant_id)
    price = settings.stripe_price_ids.get(module)
    if not price and settings.billing_provider == "stripe":
        raise HTTPException(503, "this module is not configured for online checkout")
    b = providers.billing_for(settings)
    t.stripe_customer_id = b.ensure_customer(t.name, p.email, {"tenant_id": t.id}, t.stripe_customer_id)
    base = settings.public_base_url.rstrip("/")
    return {"url": b.subscription_checkout(t.stripe_customer_id, price or f"price_{module}", f"{base}/?billing=ok", f"{base}/?billing=cancel",
                                           {"tenant_id": t.id, "module": module})}


@app.post("/billing/webhook", include_in_schema=False)
async def stripe_webhook(request: Request, s: Session = Depends(get_session)) -> dict:
    import json

    from floorflow.integrations.billing import verify_webhook

    secret = get_settings().stripe_webhook_secret
    payload = await request.body()
    if not secret or not verify_webhook(payload, request.headers.get("stripe-signature", ""), secret):
        raise HTTPException(400, "invalid signature")
    event = json.loads(payload)
    if s.get(BillingEvent, event["id"]):
        return {"duplicate": True}
    obj = event.get("data", {}).get("object", {})
    meta = obj.get("metadata") or {}
    t = s.get(Tenant, meta.get("tenant_id")) if meta.get("tenant_id") else None
    if t is None and obj.get("customer"):
        t = s.scalar(select(Tenant).where(Tenant.stripe_customer_id == obj["customer"]))
    if t is not None:
        if event["type"] == "checkout.session.completed" and meta.get("module") in plans.MODULES:
            t.modules = sorted(set(t.modules or []) | {meta["module"]})
            t.subscription_status = "active"
        elif event["type"] in ("customer.subscription.updated", "customer.subscription.deleted"):
            t.subscription_status = "canceled" if event["type"].endswith("deleted") else obj.get("status", t.subscription_status)
        elif event["type"] == "invoice.payment_failed":
            t.subscription_status = "past_due"
    s.add(BillingEvent(id=event["id"], tenant_id=t.id if t else None, type=event["type"], detail={"object": obj.get("id")}))
    return {"ok": True}


@router.get("/pilot/launch-gates")
def launch_gates(tenant_id: str, _: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    return pilot.launch_gates(s, tenant(s, tenant_id), get_settings().measurement_tolerance)


class ReviewIn(BaseModel):
    area: str = Field(pattern="^(privacy_security|legal)$")
    reviewer: str = Field(min_length=2, max_length=200)
    reference: str = Field(min_length=2, max_length=300)


@router.put("/pilot/reviews")
def record_review(tenant_id: str, body: ReviewIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    st = dict(t.settings or {})
    st.setdefault("launch_review", {})[body.area] = {"reviewer": body.reviewer, "reference": body.reference, "by": p.email,
                                                     "at": utcnow().isoformat()}
    t.settings = st
    return st["launch_review"]


class FeedbackIn(BaseModel):
    subject: str = Field(pattern="^(visualizer|estimate|product)$")
    reference_id: str | None = None
    score: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=2000)


@router.post("/feedback", status_code=201)
def feedback(tenant_id: str, body: FeedbackIn, p: Principal = Depends(INSTALLER), s: Session = Depends(get_session)) -> dict:
    s.add(Feedback(tenant_id=tenant_id, by=p.email, **body.model_dump()))
    return {"thanks": True}


@router.get("/audit")
def audit_log(tenant_id: str, limit: int = Query(200, le=1000), _: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(e) for e in s.scalars(select(AuditEvent).where(AuditEvent.tenant_id == tenant_id).order_by(AuditEvent.id.desc()).limit(limit))]


@app.get("/platform/plans")
def platform_plans() -> dict:
    return plans.catalog()


@app.get("/metrics", include_in_schema=False)
def metrics(request: Request):
    import hmac as _hmac

    from floorflow import telemetry
    from floorflow.db import session_scope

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
from floorflow import homeowner, widget  # noqa: E402

app.include_router(router)
app.include_router(homeowner.router)
app.include_router(homeowner.links)
app.include_router(widget.router)
