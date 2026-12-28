"""Measurement from scaled plans and scans (overview section 03). Every result is a draft room model with flags;
a person confirms it, and the contractor verifies on site before a final proposal.

| Input                 | Here                                    | Reliability                                    |
|-----------------------|-----------------------------------------|------------------------------------------------|
| Single photo          | visual preview only (services/vision)   | no area without known dimensions               |
| Scaled floor plan     | ``trace_plan`` after two-point calibration | as good as the plan and the calibration     |
| Apple RoomPlan scan   | ``import_roomplan`` (our export format)  | good starting point; verify on site            |
| Point cloud (ARCore depth, COLMAP / Open3D) | ``import_point_cloud``  | depends on coverage and device; verify   |
| Laser-verified dims   | manual rooms + MeasurementVerification   | preferred for final estimating                 |
"""

from __future__ import annotations

import json
import struct

import cv2
import numpy as np

from floorflow.services import geometry

M_TO_FT = geometry.FT_PER_M


class MeasurementError(ValueError):
    pass


# ---------------------------------------------------------------------------------------------- floor plans
def trace_plan(image: np.ndarray, ft_per_px: float, *, min_room_sqft: float = 20.0, wall_threshold: int | None = None) -> dict:
    """Find enclosed rooms on a scaled plan drawing: walls are dark lines, rooms the light regions they enclose.
    Door gaps let neighbouring rooms merge, so every traced room is flagged for review."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    h, w = gray.shape
    if wall_threshold is None:
        _, walls = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    else:
        _, walls = cv2.threshold(gray, wall_threshold, 255, cv2.THRESH_BINARY_INV)
    # close small gaps in walls (scan noise), but not door openings
    walls = cv2.morphologyEx(walls, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    free = cv2.bitwise_not(walls)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(free, connectivity=4)
    rooms, flags = [], []
    px_area_min = min_room_sqft / (ft_per_px ** 2)
    for i in range(1, n):
        x, y, bw, bh, a = stats[i]
        if x == 0 or y == 0 or x + bw >= w or y + bh >= h:
            continue  # the outside of the building
        if a < px_area_min:
            continue  # text, dimension marks, closets below the minimum
        region = np.where(labels == i, 255, 0).astype(np.uint8)
        # the free region stops at the wall's inner face: floor area is measured wall to wall
        contours, _ = cv2.findContours(region, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        c = max(contours, key=cv2.contourArea)
        approx = cv2.approxPolyDP(c, 0.01 * cv2.arcLength(c, True), True).reshape(-1, 2)
        if len(approx) < 3:
            continue
        poly = [[round(float(px) * ft_per_px, 2), round(float(h - py) * ft_per_px, 2)] for px, py in approx]
        rid = f"r{len(rooms) + 1}"
        rooms.append({"id": rid, "name": f"Room {len(rooms) + 1}", "polygon": poly, "doorways": [], "baseboard": True,
                      "existing_floor": "unknown", "include": True})
    if not rooms:
        raise MeasurementError("no enclosed rooms found; draw the rooms in the editor instead")
    flags.append("Rooms traced from the plan: confirm names, doorways, closets and any rooms merged through open doorways")
    flags.append("Plan scale comes from your two-point calibration: check one known wall length")
    return {"rooms": rooms, "flags": flags, "scale_status": "calibrated"}


# ---------------------------------------------------------------------------------------------- RoomPlan
def import_roomplan(data: bytes) -> dict:
    """Import a RoomPlan capture exported by the FloorFlow iOS capture app (``mobile/ios/RoomPlanExport.swift``,
    format ``floorflow-roomplan-v1``): floor outlines in metres (x, z on the floor plane), doors and openings with
    widths, and wall heights. USDZ files are kept with the capture for the 3D viewer but not measured here."""
    try:
        doc = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise MeasurementError("not a FloorFlow RoomPlan export (JSON)") from e
    if doc.get("format") != "floorflow-roomplan-v1":
        raise MeasurementError("unsupported RoomPlan export format")
    rooms, flags = [], []
    for i, f in enumerate(doc.get("floors") or [], start=1):
        corners = f.get("corners") or []
        if len(corners) < 3:
            flags.append(f"floor {i}: fewer than 3 corners, skipped")
            continue
        poly = [[round(x * M_TO_FT, 2), round(z * M_TO_FT, 2)] for x, z in corners]
        doors = [{"width_ft": round(float(d.get("width_m", 0.9)) * M_TO_FT, 2), "transition": True}
                 for d in (f.get("doors") or []) + (f.get("openings") or [])]
        rooms.append({"id": f"r{i}", "name": f.get("name") or f"Room {i}", "polygon": poly, "doorways": doors,
                      "height_ft": round(float(f.get("wall_height_m", 2.44)) * M_TO_FT, 2), "baseboard": True,
                      "existing_floor": "unknown", "include": True})
    if not rooms:
        raise MeasurementError("the scan has no floors")
    if doc.get("device", {}).get("lidar") is False:
        flags.append("captured without LiDAR: dimensions are less reliable")
    flags.append("LiDAR scans are a good starting point: verify dimensions on site before a final proposal")
    return {"rooms": rooms, "flags": flags, "scale_status": "scanned"}


# ---------------------------------------------------------------------------------------------- point clouds
def read_ply(data: bytes, max_points: int = 400_000) -> np.ndarray:
    """x, y, z of an ASCII or binary little-endian PLY (vertex element first)."""
    head_end = data.find(b"end_header")
    if not data.startswith(b"ply") or head_end < 0:
        raise MeasurementError("not a PLY file")
    header = data[:head_end].decode("ascii", "replace").splitlines()
    body = data[data.index(b"\n", head_end) + 1:]
    fmt = next((ln.split()[1] for ln in header if ln.startswith("format")), "")
    count, props, in_vertex = 0, [], False
    for ln in header:
        parts = ln.split()
        if parts[:2] == ["element", "vertex"]:
            count, in_vertex = int(parts[2]), True
        elif parts and parts[0] == "element":
            in_vertex = False
        elif in_vertex and parts and parts[0] == "property":
            props.append((parts[1], parts[-1]))
    names = [p[1] for p in props]
    if not {"x", "y", "z"} <= set(names) or count <= 0:
        raise MeasurementError("the PLY has no x, y, z vertices")
    if count > 5_000_000:
        raise MeasurementError("point cloud too large; decimate it first")
    if fmt == "ascii":
        rows = body.decode("ascii", "replace").split("\n")[:count]
        arr = np.array([[float(v) for v in r.split()[: len(names)]] for r in rows if r.strip()], np.float64)
    elif fmt == "binary_little_endian":
        codes = {"float": "f", "float32": "f", "double": "d", "float64": "d", "uchar": "B", "uint8": "B", "char": "b",
                 "int8": "b", "short": "h", "int16": "h", "ushort": "H", "uint16": "H", "int": "i", "int32": "i",
                 "uint": "I", "uint32": "I"}
        try:
            st = struct.Struct("<" + "".join(codes[t] for t, _ in props))
        except KeyError as e:
            raise MeasurementError(f"unsupported PLY property type {e}") from e
        need = st.size * count
        if len(body) < need:
            raise MeasurementError("the PLY is truncated")
        dtype = np.dtype([(n, "<" + codes[t]) for t, n in props])
        rec = np.frombuffer(body[:need], dtype=dtype, count=count)
        arr = np.stack([rec[n].astype(np.float64) for n in names], axis=1)
    else:
        raise MeasurementError("PLY must be ASCII or binary little-endian")
    xyz = arr[:, [names.index("x"), names.index("y"), names.index("z")]]
    xyz = xyz[np.isfinite(xyz).all(axis=1)]
    if len(xyz) > max_points:
        xyz = xyz[np.random.default_rng(0).choice(len(xyz), max_points, replace=False)]
    return xyz


def import_point_cloud(data: bytes, *, units: str = "m", up_axis: str = "y", grid_m: float = 0.05, seed: int = 0) -> dict:
    """Floor outline from a room point cloud: RANSAC finds the lowest large plane facing up, its points are
    rasterized on a grid and the outline is traced. Device depth (ARCore) and multi-view reconstructions
    (COLMAP / Open3D) vary in quality, so the result is flagged for verification."""
    pts = read_ply(data)
    scale = {"m": 1.0, "cm": 0.01, "mm": 0.001, "ft": 1 / M_TO_FT}.get(units)
    if scale is None:
        raise MeasurementError("units must be m, cm, mm or ft")
    pts = pts * scale
    up = {"x": 0, "y": 1, "z": 2}[up_axis]
    if len(pts) < 200:
        raise MeasurementError("too few points to find a floor")
    rng = np.random.default_rng(seed)
    best_inliers, best_score = None, -1.0
    up_vec = np.eye(3)[up]
    for _ in range(300):
        a, b, c = pts[rng.choice(len(pts), 3, replace=False)]
        n = np.cross(b - a, c - a)
        norm = np.linalg.norm(n)
        if norm < 1e-9:
            continue
        n = n / norm
        if abs(n @ up_vec) < 0.9:
            continue  # floors face up
        d = -n @ a
        inl = np.abs(pts @ n + d) < 0.02
        cnt = int(inl.sum())
        height = float(np.median(pts[inl][:, up])) if cnt else 0.0
        score = cnt - 0.2 * len(pts) * (height - float(np.percentile(pts[:, up], 2)))  # prefer the lowest plane
        if cnt > 0.05 * len(pts) and score > best_score:
            best_inliers, best_score = inl, score
    if best_inliers is None:
        raise MeasurementError("no floor plane found; scan more of the floor")
    floor = pts[best_inliers]
    axes = [i for i in range(3) if i != up]
    xy = floor[:, axes]
    mn = xy.min(axis=0)
    idx = np.floor((xy - mn) / grid_m).astype(int)
    w, h = idx.max(axis=0) + 3
    grid = np.zeros((h, w), np.uint8)
    grid[idx[:, 1] + 1, idx[:, 0] + 1] = 255
    k = 3
    grid = cv2.morphologyEx(grid, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8), iterations=2)
    contours, _ = cv2.findContours(grid, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    c = max(contours, key=cv2.contourArea)
    approx = cv2.approxPolyDP(c, max(2.0, 0.015 * cv2.arcLength(c, True)), True).reshape(-1, 2)
    poly = [[round(((x - 1) * grid_m + mn[0]) * M_TO_FT, 2), round(((y - 1) * grid_m + mn[1]) * M_TO_FT, 2)] for x, y in approx]
    coverage = float(best_inliers.mean())
    flags = ["Point-cloud floors depend on device, coverage and calibration: verify dimensions on site",
             "Areas hidden under furniture were not scanned and may be missing"]
    if coverage < 0.15:
        flags.append("Few floor points: rescan with more of the floor visible")
    return {"rooms": [{"id": "r1", "name": "Scanned room", "polygon": poly, "doorways": [], "baseboard": True,
                       "existing_floor": "unknown", "include": True}],
            "flags": flags, "scale_status": "scanned", "floor_points": int(best_inliers.sum())}


def scale_status_for(source: str) -> str:
    return {"manual": "approximate", "photo": "unscaled", "plan": "calibrated", "roomplan": "scanned",
            "point_cloud": "scanned", "verified": "verified"}.get(source, "approximate")


