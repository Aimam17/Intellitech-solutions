"""Homeowner portal API (overview section 06, homeowner journey) and the customer proposal link.

A homeowner signs in with an emailed link, creates a project, uploads photos, video, a room scan or a plan, reviews
and confirms dimensions, compares materials, colors and patterns, sees a preliminary budget range, chooses which
contractors may see the project (and which parts), compares proposals and accepts one. Nothing is shared with a
contractor until the homeowner says so; photos are stored without location metadata.
"""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from floorflow import audit, plans, providers
from floorflow.apiutil import consumer_tenant, enqueue, row_dict
from floorflow.auth import homeowner_portal, issue_homeowner_link, proposal_link
from floorflow.config import get_settings
from floorflow.db import get_session
from floorflow.models import (
    Capture,
    DesignOption,
    Estimate,
    Feedback,
    Homeowner,
    Product,
    Project,
    ProjectShare,
    Proposal,
    RoomModel,
    Tenant,
    utcnow,
)
from floorflow.services import catalog, estimating, geometry, matching, privacy
from floorflow.workflows import accept_proposal, add_capture, create_design, decline_proposal, proposal_view, read_upload, save_rooms

router = APIRouter(prefix="/homeowner")
links = APIRouter(prefix="/proposal-link")
EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class SignInIn(BaseModel):
    email: str = Field(pattern=EMAIL, max_length=320)
    name: str | None = Field(default=None, max_length=200)


@router.post("/signin", status_code=202)
def signin(body: SignInIn, s: Session = Depends(get_session)) -> dict:
    """Emails a sign-in link. The answer is the same whether or not the address has an account."""
    settings = get_settings()
    ct = consumer_tenant(s)
    h = s.scalar(select(Homeowner).where(Homeowner.email == body.email.lower()))
    if h is None:
        h = Homeowner(tenant_id=ct.id, email=body.email.lower(), name=body.name)
        s.add(h)
        s.flush()
    if h.deleted_at is not None:
        return {"sent": True}
    link = issue_homeowner_link(s, h)
    providers.mail_for(ct.id, settings).send(h.email, "Your FloorFlow sign-in link",
                                             f"Open your flooring projects: {link}\n\nThe link works for {settings.portal_link_days} days. "
                                             "If you did not ask for it, ignore this email.", key=f"signin:{h.id}:{utcnow().timestamp()}")
    return {"sent": True, **({"dev_link": link} if not settings.is_production else {})}


def _project(s: Session, h: Homeowner, project_id: str) -> Project:
    pr = s.get(Project, project_id)
    if pr is None or pr.homeowner_id != h.id or pr.stage == "deleted":
        raise HTTPException(404, "project not found")
    return pr


@router.get("/me")
def me(h: Homeowner = Depends(homeowner_portal)) -> dict:
    return {"name": h.name, "email": h.email, "locale": h.locale}


@router.get("/me/export")
def export(h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    audit.record(s, h.tenant_id, f"homeowner:{h.id}", "homeowner.exported", "homeowner", h.id)
    return privacy.export_homeowner(s, h)


@router.delete("/me")
def delete_me(h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    return privacy.delete_homeowner(s, h, providers.store_for(get_settings()), f"homeowner:{h.id}", "requested by the homeowner")


# ---------------------------------------------------------------------------------------------- projects
class ProjectIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    zip: str = Field(pattern=r"^\d{5}$")
    address: str | None = Field(default=None, max_length=300)
    property_type: str = Field(default="residential", pattern="^(residential|commercial)$")
    scope: str | None = Field(default=None, max_length=4000)
    budget_min: Decimal | None = Field(default=None, ge=0)
    budget_max: Decimal | None = Field(default=None, ge=0)
    preferences: dict = Field(default_factory=dict)  # categories, colors, timing


@router.post("/projects", status_code=201)
def create_project(body: ProjectIn, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    n = s.scalar(select(func.count(Project.id)).where(Project.homeowner_id == h.id, Project.stage != "deleted")) or 0
    if n >= plans.HOMEOWNER_LIMITS["projects"]:
        raise HTTPException(409, f"up to {plans.HOMEOWNER_LIMITS['projects']} active projects")
    cats = (body.preferences or {}).get("categories") or []
    if set(cats) - set(estimating.CATEGORIES):
        raise HTTPException(422, "unknown flooring category")
    pr = Project(tenant_id=h.tenant_id, homeowner_id=h.id, source="homeowner", created_by=f"homeowner:{h.id}", **body.model_dump())
    s.add(pr)
    s.flush()
    return {"id": pr.id}


@router.get("/projects")
def projects(h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> list[dict]:
    return [{"id": p.id, "title": p.title, "stage": p.stage, "created_at": p.created_at}
            for p in s.scalars(select(Project).where(Project.homeowner_id == h.id, Project.stage != "deleted").order_by(Project.created_at.desc()))]


@router.get("/projects/{project_id}")
def project(project_id: str, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    pr = _project(s, h, project_id)
    models = list(s.scalars(select(RoomModel).where(RoomModel.project_id == pr.id).order_by(RoomModel.version.desc())))
    shares = list(s.scalars(select(ProjectShare).where(ProjectShare.project_id == pr.id, ProjectShare.revoked_at.is_(None))))
    return {**row_dict(pr), "captures": [{"id": c.id, "kind": c.kind, "room_name": c.room_name, "status": c.status,
                                          "analysis": {k: v for k, v in c.analysis.items() if k not in ("mask_key", "plan_png")}}
                                         for c in s.scalars(select(Capture).where(Capture.project_id == pr.id, Capture.tenant_id == pr.tenant_id))],
            "models": [{"id": m.id, "version": m.version, "source": m.source, "scale_status": m.scale_status, "area": m.total_area_sqft,
                        "rooms": m.rooms, "flags": m.flags, "by_contractor": m.author_company_id is not None} for m in models[:5]],
            "designs": [row_dict(d) for d in s.scalars(select(DesignOption).where(DesignOption.project_id == pr.id,
                                                                                DesignOption.tenant_id == pr.tenant_id))],
            "shares": [{"company": _company_name(s, x.company_id), "company_id": x.company_id, "scopes": x.scopes, "since": x.granted_at}
                       for x in shares]}


def _company_name(s: Session, company_id: str) -> str:
    t = s.get(Tenant, company_id)
    return (t.branding or {}).get("display_name", t.name) if t else "?"


@router.post("/projects/{project_id}/captures", status_code=202)
async def upload(project_id: str, file: UploadFile = File(...), kind: str | None = Form(None), room_name: str | None = Form(None),
                 h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    pr = _project(s, h, project_id)
    if kind not in (None, "photo", "floor_plan", "video", "roomplan", "point_cloud"):
        raise HTTPException(422, "unknown capture kind")
    ext, data = await read_upload(file)
    cap = add_capture(s, pr.tenant_id, pr, ext, data, f"homeowner:{h.id}", kind=kind, room_name=room_name)
    return {"id": cap.id, "kind": cap.kind, "status": cap.status}


@router.get("/captures/{capture_id}/image")
def image(capture_id: str, variant: str = "original", h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> Response:
    c = s.get(Capture, capture_id)
    if c is None:
        raise HTTPException(404, "not found")
    pr = _project(s, h, c.project_id)
    if c.tenant_id != pr.tenant_id:
        raise HTTPException(404, "not found")
    key = {"original": c.storage_key if c.kind == "photo" else None, "plan": c.analysis.get("plan_png"),
           "mask": c.analysis.get("mask_key")}.get(variant)
    if not key:
        raise HTTPException(404, "no image")
    return Response(providers.store_for(get_settings()).get(key), media_type="image/png" if key.endswith(".png") else "image/jpeg")


class FloorIn(BaseModel):
    quad: list[list[float]] = Field(min_length=4, max_length=4)
    floor_size_ft: list[float] | None = Field(default=None, min_length=2, max_length=2)


@router.put("/captures/{capture_id}/floor")
def floor(capture_id: str, body: FloorIn, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    c = s.get(Capture, capture_id)
    if c is None:
        raise HTTPException(404, "not found")
    _project(s, h, c.project_id)
    c.analysis = {**c.analysis, "floor_quad_confirmed": body.quad, **({"floor_size_ft": body.floor_size_ft} if body.floor_size_ft else {})}
    return {"ok": True}


class CalibrationIn(BaseModel):
    p1: list[float] = Field(min_length=2, max_length=2)
    p2: list[float] = Field(min_length=2, max_length=2)
    length_ft: float = Field(gt=0, le=500)


@router.post("/captures/{capture_id}/calibration", status_code=202)
def calibrate(capture_id: str, body: CalibrationIn, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    c = s.get(Capture, capture_id)
    if c is None or c.kind != "floor_plan":
        raise HTTPException(404, "plan not found")
    _project(s, h, c.project_id)
    try:
        fpp = geometry.feet_per_pixel(tuple(body.p1), tuple(body.p2), body.length_ft)
    except geometry.GeometryError as e:
        raise HTTPException(422, str(e)) from e
    c.calibration = {**body.model_dump(), "ft_per_px": fpp, "at": utcnow().isoformat()}
    enqueue(s, c.tenant_id, "plan.trace", "measurement", key=f"trace:{c.id}:{c.calibration['at']}", project_id=c.project_id, capture_id=c.id)
    return {"ok": True}


class RoomsIn(BaseModel):
    rooms: list[dict] = Field(min_length=1, max_length=40)


@router.post("/projects/{project_id}/models", status_code=201)
def rooms(project_id: str, body: RoomsIn, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    """Dimensions the homeowner confirmed (measured themselves): good for a preliminary budget, verified later."""
    pr = _project(s, h, project_id)
    m = save_rooms(s, pr, body.rooms, "manual", f"homeowner:{h.id}", None, "customer_measured")
    return {"id": m.id, "version": m.version, "area": m.total_area_sqft, "flags": m.flags}


# ---------------------------------------------------------------------------------------------- design & budget
@router.get("/catalog")
def showcase(category: str | None = None, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> list[dict]:
    """The platform's showcase catalog (illustrative products) for visualizing and early budgets."""
    stmt = select(Product).where(Product.tenant_id == h.tenant_id, Product.active.is_(True))
    if category:
        stmt = stmt.where(Product.category == category)
    out = []
    for p in s.scalars(stmt.order_by(Product.category, Product.name)):
        rev = catalog.current_revision(s, p.id)
        out.append({"id": p.id, "sku": p.sku, "name": p.name, "manufacturer": p.manufacturer, "category": p.category, "color": p.color,
                    "color_hex": p.color_hex, "finish": p.finish, "length_in": p.length_in, "width_in": p.width_in,
                    "price_sqft": str(rev.material_cost_sqft) if rev else None})
    return out


class DesignIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    selections: list[dict] = Field(min_length=1, max_length=40)


@router.post("/projects/{project_id}/designs", status_code=202)
def design(project_id: str, body: DesignIn, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    pr = _project(s, h, project_id)
    month = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    n = s.scalar(select(func.count(DesignOption.id)).join(Project, Project.id == DesignOption.project_id)
                 .where(Project.homeowner_id == h.id, DesignOption.created_at >= month)) or 0
    if n >= plans.HOMEOWNER_LIMITS["renders_per_month"]:
        raise HTTPException(429, "monthly design limit reached")
    opt = create_design(s, pr.tenant_id, pr, body.name, body.selections, f"homeowner:{h.id}", {pr.tenant_id})
    return row_dict(opt)


@router.post("/designs/{design_id}/favorite")
def favorite(design_id: str, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    d = s.get(DesignOption, design_id)
    if d is None:
        raise HTTPException(404, "not found")
    _project(s, h, d.project_id)
    d.favorite = not d.favorite
    return {"favorite": d.favorite}


@router.get("/designs/{design_id}/previews/{capture_id}")
def preview(design_id: str, capture_id: str, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> Response:
    d = s.get(DesignOption, design_id)
    if d is None:
        raise HTTPException(404, "not found")
    pr = _project(s, h, d.project_id)
    if d.tenant_id != pr.tenant_id or capture_id not in (d.previews or {}):
        raise HTTPException(404, "no preview yet")
    return Response(providers.store_for(get_settings()).get(d.previews[capture_id]), media_type="image/jpeg")


class BudgetIn(BaseModel):
    room_model_id: str
    design_option_id: str


@router.post("/projects/{project_id}/budget", status_code=202)
def budget(project_id: str, body: BudgetIn, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    pr = _project(s, h, project_id)
    m, d = s.get(RoomModel, body.room_model_id), s.get(DesignOption, body.design_option_id)
    if m is None or d is None or m.project_id != pr.id or d.project_id != pr.id or d.tenant_id != pr.tenant_id:
        raise HTTPException(404, "model or design not found")
    job = enqueue(s, pr.tenant_id, "estimate.compute", "cost_estimation", key=f"budget:{m.id}:{d.id}", project_id=pr.id,
                  room_model_id=m.id, design_option_id=d.id, created_by=f"homeowner:{h.id}")
    return {"job_id": job.id}


@router.get("/projects/{project_id}/budgets")
def budgets(project_id: str, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> list[dict]:
    pr = _project(s, h, project_id)
    out = []
    for e in s.scalars(select(Estimate).where(Estimate.project_id == pr.id, Estimate.tenant_id == pr.tenant_id).order_by(Estimate.created_at.desc())):
        out.append({"id": e.id, "design_option_id": e.design_option_id, "status": e.status,
                    "range": estimating.budget_range(e.total, e.status), "installed_sqft": e.totals.get("installed_sqft"),
                    "line_items": e.line_items, "flags": e.flags,
                    "note": "An early budget from example rates and your measurements, not a quote. Contractors price "
                            "with their own rates after verifying the site."})
    return out


# ---------------------------------------------------------------------------------------------- contractors
@router.get("/projects/{project_id}/contractors")
def contractors(project_id: str, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    pr = _project(s, h, project_id)
    return {"suggestions": matching.suggest(s, pr), "max_per_request": matching.MAX_COMPANIES,
            "note": "Listed: contractors who serve your ZIP code and install what you chose. Verified contractors first, then "
                    "alphabetical; no paid placement. Nothing is shared until you choose."}


class ShareIn(BaseModel):
    company_ids: list[str] = Field(min_length=1, max_length=matching.MAX_COMPANIES)
    scopes: list[str] = Field(default_factory=lambda: ["design"])


@router.post("/projects/{project_id}/share", status_code=201)
def share(project_id: str, body: ShareIn, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    pr = _project(s, h, project_id)
    platform = consumer_tenant(s).settings or {}
    try:
        leads = matching.authorize(s, pr, body.company_ids, body.scopes, h.id, platform)
    except matching.MatchingError as e:
        raise HTTPException(422, str(e)) from e
    for lead in leads:
        enqueue(s, lead.tenant_id, "lead.notify", "contractor_matching", key=f"lead-notify:{lead.id}", project_id=pr.id, lead_id=lead.id)
    audit.record(s, pr.tenant_id, f"homeowner:{h.id}", "project.shared", "project", pr.id, companies=body.company_ids, scopes=body.scopes)
    return {"shared_with": [lead.tenant_id for lead in leads]}


@router.delete("/projects/{project_id}/share/{company_id}")
def unshare(project_id: str, company_id: str, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    pr = _project(s, h, project_id)
    if not matching.revoke(s, pr, company_id):
        raise HTTPException(404, "not shared with that company")
    audit.record(s, pr.tenant_id, f"homeowner:{h.id}", "project.unshared", "project", pr.id, company=company_id)
    return {"revoked": company_id}


# ---------------------------------------------------------------------------------------------- proposals
@router.get("/projects/{project_id}/proposals")
def proposals_list(project_id: str, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> list[dict]:
    pr = _project(s, h, project_id)
    return [proposal_view(s, p) for p in s.scalars(select(Proposal).where(Proposal.project_id == pr.id,
                                                                         Proposal.status.in_(["sent", "viewed", "accepted", "declined", "expired"]))
                                                   .order_by(Proposal.sent_at.desc()))]


def _received(s: Session, h: Homeowner, proposal_id: str) -> Proposal:
    prop = s.get(Proposal, proposal_id)
    if prop is None or prop.sent_at is None:
        raise HTTPException(404, "proposal not found")
    _project(s, h, prop.project_id)
    return prop


@router.get("/proposals/{proposal_id}/pdf")
def proposal_pdf(proposal_id: str, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> Response:
    prop = _received(s, h, proposal_id)
    if prop.status == "sent":
        prop.status, prop.viewed_at = "viewed", utcnow()
    return Response(providers.store_for(get_settings()).get(prop.pdf_key), media_type="application/pdf")


class DecisionIn(BaseModel):
    accept: bool
    full_name: str | None = Field(default=None, min_length=2, max_length=200)
    agree: bool = False
    reason: str | None = Field(default=None, max_length=300)


@router.post("/proposals/{proposal_id}/decision")
def decision(proposal_id: str, body: DecisionIn, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    prop = _received(s, h, proposal_id)
    if body.accept:
        if not (body.agree and body.full_name):
            raise HTTPException(422, "type your full name and agree to the proposal's terms")
        accept_proposal(s, prop, body.full_name, f"homeowner:{h.id}")
    else:
        decline_proposal(s, prop, f"homeowner:{h.id}", body.reason)
    return proposal_view(s, prop)


class RatingIn(BaseModel):
    design_option_id: str
    score: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=1000)


@router.post("/feedback", status_code=201)
def rate(body: RatingIn, h: Homeowner = Depends(homeowner_portal), s: Session = Depends(get_session)) -> dict:
    d = s.get(DesignOption, body.design_option_id)
    if d is None:
        raise HTTPException(404, "not found")
    _project(s, h, d.project_id)
    s.add(Feedback(tenant_id=h.tenant_id, subject="visualizer", reference_id=d.id, by=f"homeowner:{h.id}", score=body.score, comment=body.comment))
    return {"thanks": True}


# ---------------------------------------------------------------------------------------------- customer link
@links.get("")
def link_view(prop: Proposal = Depends(proposal_link), s: Session = Depends(get_session)) -> dict:
    if prop.status == "sent":
        prop.status, prop.viewed_at = "viewed", utcnow()
    return proposal_view(s, prop)


@links.get("/pdf")
def link_pdf(prop: Proposal = Depends(proposal_link)) -> Response:
    return Response(providers.store_for(get_settings()).get(prop.pdf_key), media_type="application/pdf")


@links.post("/decision")
def link_decision(body: DecisionIn, prop: Proposal = Depends(proposal_link), s: Session = Depends(get_session)) -> dict:
    if body.accept:
        if not (body.agree and body.full_name):
            raise HTTPException(422, "type your full name and agree to the proposal's terms")
        accept_proposal(s, prop, body.full_name, "customer:link")
    else:
        decline_proposal(s, prop, "customer:link", body.reason)
    return proposal_view(s, prop)
