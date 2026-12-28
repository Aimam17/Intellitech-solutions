"""Space analysis, measurement, 3D modeling and design agents (overview sections 01-03).

Captures become analyzed photos (floor mask, floor corners, room hints), draft room models (from calibrated plans
and scans) and rendered design previews. Nothing here sets an area from a single photo or a price.
"""

from __future__ import annotations

import cv2
import numpy as np
from sqlalchemy import func, select

from floorflow import queue as q
from floorflow.agents.base import AgentContext, handles
from floorflow.models import Capture, DesignOption, Product, Project, RoomModel
from floorflow.services import geometry, measurement, model3d, vision


def _ready(ctx: AgentContext, key: str) -> bytes:
    status = ctx.store.malware_status(key)
    if status is None:
        raise q.Reschedule(30, "malware scan pending")
    if status != "NO_THREATS_FOUND":
        raise q.PermanentError(f"upload rejected by the malware scan ({status})")
    return ctx.store.get(key)


def next_model_version(ctx: AgentContext, project_id: str) -> int:
    return (ctx.session.scalar(select(func.max(RoomModel.version)).where(RoomModel.project_id == project_id)) or 0) + 1


def save_model(ctx: AgentContext, project: Project, rooms: list[dict], source: str, flags: list[str], scale_status: str,
               author: str) -> RoomModel:
    metrics = geometry.model_metrics(rooms)
    m = RoomModel(tenant_id=project.tenant_id, project_id=project.id, version=next_model_version(ctx, project.id), source=source,
                  author=author, author_company_id=ctx.tenant_id if ctx.tenant_id != project.tenant_id else None, rooms=rooms,
                  scale_status=scale_status, flags=list(dict.fromkeys(flags + metrics["flags"])),
                  total_area_sqft=metrics["net_sqft"])
    ctx.session.add(m)
    ctx.session.flush()
    return m


# ---------------------------------------------------------------------------------------------- space analysis
@handles("capture.analyze", "space_analysis")
def analyze(ctx: AgentContext) -> dict:
    cap = ctx.in_project(Capture, ctx.payload["capture_id"])
    if cap is None:
        raise q.PermanentError("capture not found")
    ctx.decide("capture.analyze")
    data = _ready(ctx, cap.storage_key)
    if cap.kind == "photo":
        img = vision.decode(data)
        fm = ctx.segmenter.segment(img)
        mask_key = f"{cap.tenant_id}/captures/{cap.id}/floor-mask.png"
        ctx.store.put(mask_key, vision.png(fm.mask))
        analysis = {"mask_key": mask_key, "floor_share": round(fm.share, 3), "confidence": fm.confidence, "method": fm.method}
        try:
            analysis["floor_quad"] = vision.floor_quad(fm.mask)
        except vision.VisionError as e:
            analysis["flags"] = [str(e)]
        try:
            analysis["hints"] = ctx.llm.room_hints(vision.jpeg(cv2.resize(img, (640, int(640 * img.shape[0] / img.shape[1])))))
        except q.Reschedule:
            analysis["hints"] = None  # AI budget reached: the preview still works without hints
        analysis["note"] = "A single photo gives a visual preview, not measurements. Confirm dimensions separately."
        cap.analysis, cap.status = analysis, ("analyzed" if fm.share > 0.03 else "needs_input")
        return {"floor_share": analysis["floor_share"], "confidence": fm.confidence}
    if cap.kind == "video":
        frames = key_frames(data)
        made = []
        for i, frame in enumerate(frames):
            jpg = vision.jpeg(frame)
            key = f"{cap.tenant_id}/captures/{cap.id}/frame{i}.jpg"
            ctx.store.put(key, jpg)
            child = Capture(tenant_id=cap.tenant_id, project_id=cap.project_id, kind="photo", storage_key=key, ext=".jpg",
                            width=frame.shape[1], height=frame.shape[0], room_name=cap.room_name, uploaded_by=f"agent:{ctx.agent}",
                            analysis={"from_video": cap.id})
            ctx.session.add(child)
            ctx.session.flush()
            ctx.enqueue("capture.analyze", "space_analysis", {"capture_id": child.id}, key=f"analyze:{child.id}")
            made.append(child.id)
        cap.status = "analyzed"
        cap.analysis = {"frames": made, "note": "Key frames for the visualizer; video is not used to measure in the MVP."}
        return {"frames": len(made)}
    if cap.kind == "floor_plan":
        img = plan_image(cap.ext, data)
        key = f"{cap.tenant_id}/captures/{cap.id}/plan.png"
        ctx.store.put(key, vision.png(img))
        cap.analysis = {"plan_png": key, "size": [img.shape[1], img.shape[0]],
                        "next": "mark two points and their real distance to calibrate the scale"}
        cap.status = "needs_input"
        if cap.calibration:
            ctx.enqueue("plan.trace", "measurement", {"capture_id": cap.id}, key=f"trace:{cap.id}:{cap.calibration.get('at', '')}")
        return {"plan": True}
    if cap.kind in ("roomplan", "point_cloud"):
        ctx.enqueue("scan.import", "measurement", {"capture_id": cap.id, **ctx.payload.get("scan", {})}, key=f"scan:{cap.id}")
        cap.status = "received"
        return {"scan": True}
    cap.status = "analyzed"  # USDZ: kept for viewing; RoomPlan measurements come from the JSON export
    return {"stored": True}


def key_frames(data: bytes, n: int = 3, max_frames: int = 900) -> list[np.ndarray]:
    """The sharpest frames from evenly spaced segments of a guided video (variance of the Laplacian)."""
    import os
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".mp4")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        cap = cv2.VideoCapture(path)
        frames = []
        i = 0
        while i < max_frames:
            ok, frame = cap.read()
            if not ok:
                break
            if i % 5 == 0:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                frames.append((float(cv2.Laplacian(gray, cv2.CV_64F).var()), i, frame))
            i += 1
        cap.release()
    finally:
        os.unlink(path)
    if not frames:
        raise q.PermanentError("could not read the video")
    seg = max(1, len(frames) // n)
    picked = [max(frames[k:k + seg], key=lambda t: t[0]) for k in range(0, len(frames), seg)][:n]
    out = []
    for _, _, f in picked:
        h, w = f.shape[:2]
        s = min(1.0, 1600 / max(h, w))
        out.append(cv2.resize(f, (round(w * s), round(h * s))) if s < 1 else f)
    return out


def plan_image(ext: str, data: bytes) -> np.ndarray:
    if ext == ".pdf":
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(data)
        try:
            bmp = doc[0].render(scale=150 / 72, grayscale=True).to_numpy()
        finally:
            doc.close()
        return bmp if bmp.ndim == 2 else cv2.cvtColor(bmp, cv2.COLOR_BGR2GRAY)
    return cv2.cvtColor(vision.decode(data), cv2.COLOR_BGR2GRAY)


# ---------------------------------------------------------------------------------------------- measurement
@handles("plan.trace", "measurement")
def trace(ctx: AgentContext) -> dict:
    cap = ctx.in_project(Capture, ctx.payload["capture_id"])
    if cap is None or cap.kind != "floor_plan":
        raise q.PermanentError("floor plan not found")
    cal = cap.calibration or {}
    if not cal.get("p1") or not cal.get("p2") or not cal.get("length_ft"):
        raise q.PermanentError("calibrate the plan first: two points and their real distance")
    ctx.decide("measurement.extract")
    img = plan_image(cap.ext, _ready(ctx, cap.storage_key))
    fpp = geometry.feet_per_pixel(tuple(cal["p1"]), tuple(cal["p2"]), float(cal["length_ft"]))
    try:
        result = measurement.trace_plan(img, fpp)
    except measurement.MeasurementError as e:
        cap.status = "needs_input"
        cap.analysis = {**cap.analysis, "flags": [str(e)]}
        return {"rooms": 0}
    project = ctx.project(cap.project_id)
    m = save_model(ctx, project, result["rooms"], "plan", result["flags"], result["scale_status"], f"agent:{ctx.agent}")
    cap.status = "analyzed"
    _stage(project, "measuring")
    ctx.audit("model.created", "room_model", m.id, source="plan", rooms=len(result["rooms"]))
    return {"room_model_id": m.id, "rooms": len(result["rooms"]), "area": m.total_area_sqft}


@handles("scan.import", "measurement")
def scan_import(ctx: AgentContext) -> dict:
    cap = ctx.in_project(Capture, ctx.payload["capture_id"])
    if cap is None:
        raise q.PermanentError("scan not found")
    ctx.decide("measurement.extract")
    data = _ready(ctx, cap.storage_key)
    try:
        if cap.kind == "roomplan":
            result = measurement.import_roomplan(data)
        else:
            result = measurement.import_point_cloud(data, units=ctx.payload.get("units", "m"), up_axis=ctx.payload.get("up_axis", "y"))
    except (measurement.MeasurementError, geometry.GeometryError) as e:
        cap.status, cap.analysis = "failed", {"flags": [str(e)]}
        return {"error": str(e)}
    project = ctx.project(cap.project_id)
    m = save_model(ctx, project, result["rooms"], cap.kind, result["flags"], result["scale_status"], f"agent:{ctx.agent}")
    cap.status = "analyzed"
    _stage(project, "measuring")
    ctx.enqueue("model.build", "modeling", {"room_model_id": m.id}, key=f"build:{m.id}")
    return {"room_model_id": m.id, "area": m.total_area_sqft}


def _stage(project: Project, stage: str) -> None:
    order = ["inquiry", "measuring", "designing", "estimating", "proposal", "accepted", "scheduled", "installing", "completed"]
    if project.stage in order and order.index(stage) > order.index(project.stage):
        project.stage = stage


# ---------------------------------------------------------------------------------------------- 3D modeling
@handles("model.build", "modeling")
def build(ctx: AgentContext) -> dict:
    m = ctx.in_project(RoomModel, ctx.payload["room_model_id"])
    if m is None:
        raise q.PermanentError("room model not found")
    ctx.decide("model.build")
    finishes = {}
    opt = ctx.in_project(DesignOption, ctx.payload.get("design_option_id"))
    if opt is not None:
        for sel in opt.selections or []:
            p = ctx.session.get(Product, sel.get("product_id"))
            if p is not None and not sel.get("zone_id"):
                finishes[str(sel["room_id"])] = {"color": p.color_hex, "uv_ft": (p.length_in or 48) / 12, "name": p.name}
    data = model3d.gltf_bytes(m.rooms, finishes)
    key = f"{m.tenant_id}/models/{m.id}{'-' + opt.id if opt else ''}.gltf"
    ctx.store.put(key, data)
    return {"gltf_key": key, "bytes": len(data)}


# ---------------------------------------------------------------------------------------------- design
def texture_for(ctx: AgentContext, product: Product, sel: dict, width_ft: float, depth_ft: float) -> np.ndarray:
    tex = product.textures or {}
    if tex.get("albedo") and product.texture_authorized:
        tile = vision.decode(ctx.store.get(tex["albedo"]))
        img = vision.tiled_texture(tile, width_ft, depth_ft, float(tex.get("tile_ft") or (product.length_in or 48) / 12))
        if sel.get("direction_deg"):
            hh, ww = img.shape[:2]
            img = cv2.warpAffine(img, cv2.getRotationMatrix2D((ww / 2, hh / 2), float(sel["direction_deg"]), 1.0), (ww, hh),
                                 borderMode=cv2.BORDER_REFLECT)
        return img
    # no authorized texture: a neutral stand-in at the product's real size and color (policy: texture.unauthorized)
    return vision.procedural_texture(product.category, product.color_hex, width_ft, depth_ft, plank_len_in=product.length_in,
                                     plank_w_in=product.width_in, pattern=sel.get("pattern", "straight"),
                                     direction_deg=float(sel.get("direction_deg") or 0))


@handles("design.render", "design")
def render(ctx: AgentContext) -> dict:
    opt = ctx.in_project(DesignOption, ctx.payload["design_option_id"])
    if opt is None:
        raise q.PermanentError("design option not found")
    ctx.decide("design.render")
    if not opt.selections:
        return {"rendered": 0}
    by_room = {str(s.get("room_id")): s for s in opt.selections if not s.get("zone_id")}
    default_sel = opt.selections[0]
    caps = [c for c in ctx.session.scalars(select(Capture).where(Capture.project_id == opt.project_id, Capture.kind == "photo",
                                                                Capture.status == "analyzed"))
            if c.analysis.get("mask_key")]
    if ctx.payload.get("capture_ids"):
        caps = [c for c in caps if c.id in ctx.payload["capture_ids"]]
    model = ctx.session.scalar(select(RoomModel).where(RoomModel.project_id == opt.project_id).order_by(RoomModel.version.desc()))
    room_by_name = {str(r.get("name", "")).lower(): str(r.get("id")) for r in (model.rooms if model else [])}
    previews = dict(opt.previews or {})
    for c in caps[:12]:
        sel = by_room.get(room_by_name.get((c.room_name or "").lower(), ""), default_sel)
        product = ctx.session.get(Product, sel.get("product_id"))
        if product is None:
            continue
        img = vision.decode(ctx.store.get(c.storage_key))
        mask = cv2.imdecode(np.frombuffer(ctx.store.get(c.analysis["mask_key"]), np.uint8), cv2.IMREAD_GRAYSCALE)
        quad = c.analysis.get("floor_quad_confirmed") or c.analysis.get("floor_quad")
        if quad is None:
            continue
        w_ft, d_ft = c.analysis.get("floor_size_ft") or [12.0, 14.0]  # approximate visible floor; affects texture scale only
        out = vision.render(img, mask, quad, texture_for(ctx, product, sel, float(w_ft), float(d_ft)))
        key = f"{opt.tenant_id}/designs/{opt.id}/{c.id}.jpg"
        ctx.store.put(key, vision.jpeg(out))
        previews[c.id] = key
    opt.previews = previews
    project = ctx.project(opt.project_id)
    if project is not None and project.tenant_id == ctx.tenant_id:
        _stage(project, "designing")
    return {"rendered": len(previews)}
