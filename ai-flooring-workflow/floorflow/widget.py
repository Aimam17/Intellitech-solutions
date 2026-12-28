"""White-label visualizer (overview: "product catalog integration and white-label visualizer for their websites").

A retailer or manufacturer embeds ``/v/{widget_key}`` on its own site (only the origins it registered may frame it).
Visitors upload a room photo and try the company's products. Rendering is stateless: the photo is processed in
memory and nothing is stored. Only when a visitor asks for a quote, and agrees to share their contact details with
that company, are a homeowner account, a project and a lead created.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from floorflow import audit, plans, providers
from floorflow.apiutil import consumer_tenant, enqueue
from floorflow.auth import issue_homeowner_link
from floorflow.config import get_settings
from floorflow.db import get_session
from floorflow.models import Homeowner, Lead, Product, Project, ProjectShare, Tenant
from floorflow.services import catalog, vision
from floorflow.workflows import add_capture, read_upload

router = APIRouter()
_hits: dict[str, deque] = defaultdict(deque)


def _company(s: Session, key: str) -> Tenant:
    t = s.scalar(select(Tenant).where(Tenant.widget_key == key)) if key else None
    if t is None or "white_label" not in (t.modules or []) or t.subscription_status not in ("active", "trialing"):
        raise HTTPException(404, "visualizer not found")
    return t


def _throttle(request: Request, key: str) -> None:
    ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "?")
    q = _hits[f"{key}:{ip}"]
    now = time.time()
    while q and q[0] < now - 3600:
        q.popleft()
    if len(q) >= plans.WIDGET_LIMITS["renders_per_hour_per_visitor"]:
        raise HTTPException(429, "please try again later")
    q.append(now)


@router.get("/v/{key}", response_class=HTMLResponse, include_in_schema=False)
def page(key: str, s: Session = Depends(get_session)) -> HTMLResponse:
    from floorflow.api import APPS

    t = _company(s, key)
    ancestors = " ".join(t.allowed_origins or []) or "'none'"
    csp = ("default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
           f"img-src 'self' data: blob:; frame-ancestors {ancestors}; base-uri 'none'; form-action 'self'")
    return HTMLResponse((APPS / "visualizer" / "index.html").read_text(),
                        headers={"Content-Security-Policy": csp, "X-Frame-Options": "ALLOWALL" if t.allowed_origins else "DENY"})


@router.get("/widget/{key}/config")
def config(key: str, s: Session = Depends(get_session)) -> dict:
    t = _company(s, key)
    products = []
    for p in s.scalars(select(Product).where(Product.tenant_id == t.id, Product.active.is_(True)).order_by(Product.category, Product.name)):
        rev = catalog.current_revision(s, p.id)
        if rev is None or rev.availability == "discontinued":
            continue
        products.append({"id": p.id, "name": p.name, "sku": p.sku, "category": p.category, "color": p.color, "color_hex": p.color_hex,
                         "price_sqft": str(rev.material_cost_sqft)})
    b = t.branding or {}
    return {"company": b.get("display_name", t.name), "primary_color": b.get("primary_color"), "products": products[:300],
            "note": "Illustrative preview. Confirm color and finish with a physical sample."}


@router.post("/widget/{key}/render")
async def render(key: str, request: Request, file: UploadFile = File(...), product_id: str = Form(...), pattern: str = Form("straight"),
                 direction_deg: float = Form(0), s: Session = Depends(get_session)) -> Response:
    t = _company(s, key)
    _throttle(request, key)
    prod = s.get(Product, product_id)
    if prod is None or prod.tenant_id != t.id or not prod.active:
        raise HTTPException(404, "product not found")
    if pattern not in get_settings().pattern_waste:
        raise HTTPException(422, "unknown pattern")
    ext, data = await read_upload(file)
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        raise HTTPException(422, "upload a room photo")
    clean, _, _ = vision.sanitize(data, 1600)
    img = vision.decode(clean)
    fm = providers.segmenter_for(get_settings()).segment(img)
    try:
        quad = vision.floor_quad(fm.mask)
    except vision.VisionError as e:
        raise HTTPException(422, "we could not find the floor in this photo; try one taken from standing height") from e
    from floorflow.agents.space import texture_for

    class _Ctx:  # texture_for only needs the store
        store = providers.store_for(get_settings())

    out = vision.render(img, fm.mask, quad, texture_for(_Ctx, prod, {"pattern": pattern, "direction_deg": direction_deg}, 12.0, 14.0))
    return Response(vision.jpeg(out), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/widget/{key}/request", status_code=201)
async def request_quote(key: str, request: Request, email: str = Form(..., pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
                        name: str = Form(..., min_length=2, max_length=200), zip: str = Form(..., pattern=r"^\d{5}$"),
                        product_id: str = Form(...), consent_contact: bool = Form(...), file: UploadFile | None = File(None),
                        s: Session = Depends(get_session)) -> dict:
    """The visitor asks this company for a quote and agrees to share their contact details with it."""
    t = _company(s, key)
    _throttle(request, key)
    if not consent_contact:
        raise HTTPException(422, "agree to share your contact details with the company to request a quote")
    prod = s.get(Product, product_id)
    if prod is None or prod.tenant_id != t.id:
        raise HTTPException(404, "product not found")
    ct = consumer_tenant(s)
    h = s.scalar(select(Homeowner).where(Homeowner.email == email.lower()))
    if h is None:
        h = Homeowner(tenant_id=ct.id, email=email.lower(), name=name)
        s.add(h)
        s.flush()
    if h.deleted_at is not None:
        raise HTTPException(409, "this email cannot be used")
    company = (t.branding or {}).get("display_name", t.name)
    pr = Project(tenant_id=ct.id, homeowner_id=h.id, title=f"{prod.name} quote", zip=zip, source="widget",
                 preferences={"categories": [prod.category], "product_sku": prod.sku}, created_by=f"homeowner:{h.id}")
    s.add(pr)
    s.flush()
    if file is not None:
        ext, data = await read_upload(file)
        if ext in (".jpg", ".jpeg", ".png", ".webp"):
            add_capture(s, ct.id, pr, ext, data, f"homeowner:{h.id}", kind="photo")
    s.add(ProjectShare(tenant_id=ct.id, project_id=pr.id, company_id=t.id, scopes=["contact", "design", "photos"], granted_by=h.id))
    lead = Lead(tenant_id=t.id, project_id=pr.id, source="widget")
    s.add(lead)
    s.flush()
    enqueue(s, t.id, "lead.notify", "contractor_matching", key=f"lead-notify:{lead.id}", project_id=pr.id, lead_id=lead.id)
    link = issue_homeowner_link(s, h)
    providers.mail_for(ct.id, get_settings()).send(h.email, f"Your quote request to {company}",
                                                   f"We sent your request to {company}. Follow your project here: {link}",
                                                   key=f"widget-request:{pr.id}")
    audit.record(s, ct.id, f"homeowner:{h.id}", "project.shared", "project", pr.id, companies=[t.id], scopes=["contact", "design", "photos"],
                 via="white_label_visualizer")
    return {"requested": True, "company": company}
