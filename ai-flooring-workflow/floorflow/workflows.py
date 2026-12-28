"""Request-level steps shared by the contractor, homeowner and customer-link APIs: uploads, room models, designs,
estimates and proposal decisions. Each step validates input, writes rows and enqueues the agent that does the work.
"""

from __future__ import annotations

from decimal import Decimal

from fastapi import HTTPException, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from floorflow import audit, plans, providers
from floorflow.apiutil import enqueue
from floorflow.config import get_settings
from floorflow.models import (
    Capture,
    DesignOption,
    Estimate,
    Invoice,
    Lead,
    Product,
    Project,
    Proposal,
    RoomModel,
    Tenant,
    utcnow,
)
from floorflow.services import geometry, measurement, proposals, vision
from floorflow.storage import IntakeRejected, ScannerUnavailable, validate_upload

KIND_BY_EXT = {".jpg": "photo", ".jpeg": "photo", ".png": "photo", ".webp": "photo", ".pdf": "floor_plan", ".mp4": "video",
               ".mov": "video", ".json": "roomplan", ".ply": "point_cloud", ".usdz": "roomplan_usdz"}


async def read_upload(file: UploadFile) -> tuple[str, bytes]:
    data = await file.read()
    try:
        ext = validate_upload(file.filename or "upload", file.content_type or "", data)
    except IntakeRejected as e:
        raise HTTPException(422, str(e)) from e
    except ScannerUnavailable as e:
        raise HTTPException(503, "the malware scanner is unavailable; try again shortly") from e
    return ext, data


def add_capture(s: Session, owner_tenant_id: str, project: Project, ext: str, data: bytes, actor: str, *,
                kind: str | None = None, room_name: str | None = None) -> Capture:
    """Store an upload. Photos are re-encoded without EXIF (no GPS); plans, scans and videos are stored as sent."""
    settings = get_settings()
    kind = kind or KIND_BY_EXT.get(ext)
    if kind is None:
        raise HTTPException(422, "unsupported capture type")
    if kind == "floor_plan" and ext not in (".pdf", ".png", ".jpg", ".jpeg"):
        raise HTTPException(422, "floor plans must be PDF or an image")
    width = height = None
    if kind == "photo" and ext in (".jpg", ".jpeg", ".png", ".webp"):
        try:
            if settings.strip_image_metadata:
                data, width, height = vision.sanitize(data, settings.max_image_side)
                ext = ".jpg"
        except vision.VisionError as e:
            raise HTTPException(422, str(e)) from e
    n = s.scalar(select(func.count(Capture.id)).where(Capture.project_id == project.id)) or 0
    if n >= plans.HOMEOWNER_LIMITS["captures_per_project"] * 4:
        raise HTTPException(409, "too many files on this project")
    cap = Capture(tenant_id=owner_tenant_id, project_id=project.id, kind=kind, storage_key="", ext=ext, width=width, height=height,
                  room_name=(room_name or "")[:80] or None, uploaded_by=actor)
    s.add(cap)
    s.flush()
    cap.storage_key = providers.store_for(settings).put(f"{owner_tenant_id}/captures/{cap.id}/original{ext}", data)
    if kind == "roomplan_usdz":
        cap.status = "analyzed"
        cap.analysis = {"note": "USDZ kept for 3D viewing; upload the RoomPlan JSON export to measure"}
    else:
        enqueue(s, owner_tenant_id, "capture.analyze", "space_analysis", key=f"analyze:{cap.id}", project_id=project.id, capture_id=cap.id)
    audit.record(s, owner_tenant_id, actor, "capture.uploaded", "capture", cap.id, kind=kind)
    return cap


def save_rooms(s: Session, project: Project, rooms: list[dict], source: str, actor: str, author_company_id: str | None,
               scale_status: str | None = None) -> RoomModel:
    try:
        metrics = geometry.model_metrics(rooms)
    except geometry.GeometryError as e:
        raise HTTPException(422, str(e)) from e
    version = (s.scalar(select(func.max(RoomModel.version)).where(RoomModel.project_id == project.id)) or 0) + 1
    m = RoomModel(tenant_id=project.tenant_id, project_id=project.id, version=version, source=source, author=actor,
                  author_company_id=author_company_id, rooms=rooms, scale_status=scale_status or measurement.scale_status_for(source),
                  flags=metrics["flags"], total_area_sqft=metrics["net_sqft"])
    s.add(m)
    s.flush()
    if project.stage == "inquiry":
        project.stage = "measuring"
    return m


def check_selections(s: Session, selections: list[dict], model: RoomModel | None, catalogs: set[str]) -> list[dict]:
    room_ids = {str(r.get("id")) for r in (model.rooms if model else [])}
    clean = []
    for sel in selections[:60]:
        p = s.get(Product, sel.get("product_id"))
        if p is None or p.tenant_id not in catalogs or not p.active:
            raise HTTPException(422, "a selected product is not in the catalog")
        if model is not None and str(sel.get("room_id")) not in room_ids:
            raise HTTPException(422, f"room {sel.get('room_id')} is not in the room model")
        pattern = sel.get("pattern", "straight")
        if pattern not in get_settings().pattern_waste:
            raise HTTPException(422, f"pattern must be one of {sorted(get_settings().pattern_waste)}")
        clean.append({"room_id": str(sel.get("room_id")), "zone_id": sel.get("zone_id"), "product_id": p.id, "pattern": pattern,
                      "direction_deg": float(sel.get("direction_deg") or 0) % 360,
                      "waste_override": float(sel["waste_override"]) if sel.get("waste_override") is not None else None})
    return clean


def create_design(s: Session, owner_tenant_id: str, project: Project, name: str, selections: list[dict], actor: str,
                  catalogs: set[str]) -> DesignOption:
    model = s.scalar(select(RoomModel).where(RoomModel.project_id == project.id).order_by(RoomModel.version.desc()))
    clean = check_selections(s, selections, model, catalogs)
    opt = DesignOption(tenant_id=owner_tenant_id, project_id=project.id, name=name[:120], selections=clean, created_by=actor)
    s.add(opt)
    s.flush()
    enqueue(s, owner_tenant_id, "design.render", "design", key=f"render:{opt.id}", project_id=project.id, design_option_id=opt.id)
    return opt


def accept_proposal(s: Session, prop: Proposal, name: str, actor: str) -> Proposal:
    """The customer's decision. Only a sent final proposal that is still valid can be accepted."""
    if prop.status not in ("sent", "viewed"):
        raise HTTPException(409, f"this proposal is {prop.status}")
    if prop.kind != "final":
        raise HTTPException(409, "a preliminary estimate cannot be accepted; the contractor will send a final proposal")
    if prop.valid_until and prop.valid_until < utcnow().date():
        prop.status = "expired"
        raise HTTPException(409, "this proposal has expired")
    est = s.get(Estimate, prop.estimate_id)
    prop.status, prop.decided_at, prop.accepted_name = "accepted", utcnow(), name.strip()[:200]
    project = s.get(Project, prop.project_id)
    if project.tenant_id == prop.tenant_id:
        project.stage = "accepted"
    lead = s.scalar(select(Lead).where(Lead.tenant_id == prop.tenant_id, Lead.project_id == project.id))
    if lead is not None:
        lead.status = "won"
    company = s.get(Tenant, prop.tenant_id)
    if plans.has(company, "crm"):
        for m in proposals.milestone_amounts(est.total, (prop.terms or {}).get("milestones") or proposals.DEFAULT_MILESTONES):
            s.add(Invoice(tenant_id=prop.tenant_id, project_id=project.id, proposal_id=prop.id, milestone=m["name"],
                          amount=Decimal(m["amount"])))
    from floorflow.models import Notification

    s.add(Notification(tenant_id=prop.tenant_id, project_id=project.id, rule="proposal_accepted", audience="company",
                       title=f"Proposal {prop.number} accepted", dedupe_key=f"accepted:{prop.id}", detail={"proposal_id": prop.id}))
    audit.record(s, prop.tenant_id, actor, "proposal.accepted", "proposal", prop.id, sha256=prop.pdf_sha256)
    return prop


def decline_proposal(s: Session, prop: Proposal, actor: str, reason: str | None) -> Proposal:
    if prop.status not in ("sent", "viewed"):
        raise HTTPException(409, f"this proposal is {prop.status}")
    prop.status, prop.decided_at = "declined", utcnow()
    audit.record(s, prop.tenant_id, actor, "proposal.declined", "proposal", prop.id, reason=(reason or "")[:200])
    return prop


def proposal_view(s: Session, prop: Proposal) -> dict:
    est = s.get(Estimate, prop.estimate_id)
    company = s.get(Tenant, prop.tenant_id)
    return {"id": prop.id, "number": prop.number, "kind": prop.kind, "status": prop.status,
            "company": (company.branding or {}).get("display_name", company.name), "verified_company": company.verified_at is not None,
            "total": str(est.total), "per_sqft_pre_tax": est.totals.get("per_sqft_pre_tax"), "valid_until": prop.valid_until,
            "line_items": est.line_items, "totals": est.totals, "assumptions": est.assumptions, "exclusions": est.exclusions,
            "terms": prop.terms, "cover_note": prop.cover_note, "sent_at": prop.sent_at, "pdf_sha256": prop.pdf_sha256,
            "can_accept": prop.kind == "final" and prop.status in ("sent", "viewed")}
