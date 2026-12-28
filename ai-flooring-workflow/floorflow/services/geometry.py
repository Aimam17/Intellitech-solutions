"""Room geometry in feet: validation, areas, perimeters, baseboards, transitions, zones, exclusions, cut layout and
2D takeoff drawings. Deterministic; the same numbers drive the visualizer, the 3D model and the estimate.

A room (JSON, stored in ``RoomModel.rooms``)::

    {"id": "r1", "name": "Living room",
     "polygon": [[0, 0], [20, 0], [20, 16], [0, 16]],        # feet, any orientation
     "exclusions": [{"name": "island", "polygon": [...]}],    # not floored (cabinets, islands, fireplaces)
     "zones": [{"id": "z1", "name": "entry", "polygon": [...]}],  # a different product inside the room
     "doorways": [{"width_ft": 3, "transition": true}],        # baseboard gaps; transition strips
     "stairs": {"count": 0}, "baseboard": true, "existing_floor": "carpet", "include": true}
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

FT_PER_M = 3.280839895
MAX_COORD_FT = 2000.0
MIN_ROOM_SQFT = 4.0

Point = tuple[float, float]


class GeometryError(ValueError):
    pass


# ---------------------------------------------------------------------------------------------- primitives
def _pts(poly) -> list[Point]:
    try:
        pts = [(float(x), float(y)) for x, y in poly]
    except (TypeError, ValueError) as e:
        raise GeometryError("a polygon is a list of [x, y] points in feet") from e
    if len(pts) >= 2 and pts[0] == pts[-1]:
        pts = pts[:-1]
    return pts


def signed_area(poly) -> float:
    pts = _pts(poly)
    return 0.5 * sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True))


def area(poly) -> float:
    return abs(signed_area(poly))


def edges(poly) -> list[tuple[Point, Point]]:
    pts = _pts(poly)
    return list(zip(pts, pts[1:] + pts[:1], strict=True))


def perimeter(poly) -> float:
    return sum(math.dist(a, b) for a, b in edges(poly))


def _orient(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _segments_cross(p1: Point, p2: Point, p3: Point, p4: Point) -> bool:
    d1, d2, d3, d4 = _orient(p3, p4, p1), _orient(p3, p4, p2), _orient(p1, p2, p3), _orient(p1, p2, p4)
    return (d1 * d2 < 0) and (d3 * d4 < 0)


def is_simple(poly) -> bool:
    es = edges(poly)
    n = len(es)
    for i in range(n):
        for j in range(i + 1, n):
            if j == i + 1 or (i == 0 and j == n - 1):
                continue  # neighbours share a vertex
            if _segments_cross(*es[i], *es[j]):
                return False
    return True


def contains(poly, p: Point) -> bool:
    """Point in polygon (ray casting); points on an edge count as inside."""
    x, y = p
    inside = False
    for (x1, y1), (x2, y2) in edges(poly):
        if abs(_orient((x1, y1), (x2, y2), p)) < 1e-9 and min(x1, x2) - 1e-9 <= x <= max(x1, x2) + 1e-9 \
                and min(y1, y2) - 1e-9 <= y <= max(y1, y2) + 1e-9:
            return True
        if (y1 > y) != (y2 > y):
            xi = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < xi:
                inside = not inside
    return inside


def validate_polygon(poly, what: str = "room") -> list[Point]:
    pts = _pts(poly)
    if len(pts) < 3:
        raise GeometryError(f"{what}: needs at least 3 corners")
    if any(not math.isfinite(c) or abs(c) > MAX_COORD_FT for p in pts for c in p):
        raise GeometryError(f"{what}: coordinates must be feet within {MAX_COORD_FT:.0f}")
    if not is_simple(pts):
        raise GeometryError(f"{what}: edges cross each other")
    if area(pts) < 0.5:
        raise GeometryError(f"{what}: area is too small")
    return pts


def rectangle(width_ft: float, length_ft: float, x: float = 0, y: float = 0) -> list[list[float]]:
    return [[x, y], [x + width_ft, y], [x + width_ft, y + length_ft], [x, y + length_ft]]


def rotate(poly, degrees: float) -> list[Point]:
    a = math.radians(degrees)
    c, s = math.cos(a), math.sin(a)
    return [(x * c - y * s, x * s + y * c) for x, y in _pts(poly)]


def bbox(poly) -> tuple[float, float, float, float]:
    pts = _pts(poly)
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


# ---------------------------------------------------------------------------------------------- rooms
@dataclass
class RoomMetrics:
    id: str
    name: str
    gross_sqft: float
    excluded_sqft: float
    net_sqft: float
    perimeter_ft: float
    baseboard_lf: float
    transitions: int
    stairs: int
    zones: dict[str, float] = field(default_factory=dict)  # zone id -> sq ft
    remainder_sqft: float = 0.0  # net area not in a zone (gets the room's product)
    flags: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in self.__dict__.items()} | {
            "zones": {k: round(v, 2) for k, v in self.zones.items()}}


def room_metrics(room: dict) -> RoomMetrics:
    name = str(room.get("name") or room.get("id") or "room")
    poly = validate_polygon(room.get("polygon"), name)
    flags: list[str] = []
    gross = area(poly)
    excluded = 0.0
    for ex in room.get("exclusions") or []:
        ep = validate_polygon(ex.get("polygon"), f"{name} exclusion")
        if not all(contains(poly, p) for p in ep):
            raise GeometryError(f"{name}: exclusion {ex.get('name', '')!r} must lie inside the room")
        excluded += area(ep)
    net = gross - excluded
    if net < MIN_ROOM_SQFT:
        raise GeometryError(f"{name}: less than {MIN_ROOM_SQFT:.0f} sq ft to floor")
    zones = {}
    for z in room.get("zones") or []:
        zp = validate_polygon(z.get("polygon"), f"{name} zone")
        if not all(contains(poly, p) for p in zp):
            raise GeometryError(f"{name}: zone {z.get('name', '')!r} must lie inside the room")
        zones[str(z.get("id") or z.get("name"))] = area(zp)
    if sum(zones.values()) > net + 1e-6:
        raise GeometryError(f"{name}: zones cover more than the floor area")
    per = perimeter(poly)
    doors = room.get("doorways") or []
    door_width = sum(max(0.0, float(d.get("width_ft", 3))) for d in doors)
    baseboard = max(0.0, per - door_width) if room.get("baseboard", True) else 0.0
    transitions = sum(1 for d in doors if d.get("transition", True))
    stairs = int((room.get("stairs") or {}).get("count", 0) or 0)
    if not doors:
        flags.append(f"{name}: no doorways marked; confirm openings and transitions")
    if room.get("existing_floor") in (None, "", "unknown"):
        flags.append(f"{name}: existing floor not confirmed (removal pricing)")
    return RoomMetrics(str(room.get("id")), name, gross, excluded, net, per, baseboard, transitions, stairs, zones,
                       net - sum(zones.values()), flags)


def model_metrics(rooms: list[dict]) -> dict:
    if not rooms:
        raise GeometryError("the model has no rooms")
    ids = [str(r.get("id")) for r in rooms]
    if len(set(ids)) != len(ids) or any(i in ("", "None") for i in ids):
        raise GeometryError("every room needs a unique id")
    per = [room_metrics(r) for r in rooms if r.get("include", True)]
    return {"rooms": [m.as_dict() for m in per],
            "net_sqft": round(sum(m.net_sqft for m in per), 2),
            "baseboard_lf": round(sum(m.baseboard_lf for m in per), 2),
            "transitions": sum(m.transitions for m in per),
            "stairs": sum(m.stairs for m in per),
            "flags": [f for m in per for f in m.flags]}


def to_feet(value: float, unit: str) -> float:
    unit = unit.lower()
    if unit in ("ft", "feet", "foot"):
        return value
    if unit in ("in", "inch", "inches"):
        return value / 12.0
    if unit in ("m", "meter", "meters", "metre", "metres"):
        return value * FT_PER_M
    if unit in ("cm",):
        return value * FT_PER_M / 100
    raise GeometryError(f"unknown unit {unit}")


# ---------------------------------------------------------------------------------------------- calibration
def feet_per_pixel(p1: Point, p2: Point, known_length_ft: float) -> float:
    """Scale of a floor plan from two points the user marked and the real distance between them."""
    d = math.dist(p1, p2)
    if d < 20:
        raise GeometryError("mark two points at least 20 pixels apart")
    if not 1 <= known_length_ft <= 500:
        raise GeometryError("the known length must be between 1 and 500 feet")
    return known_length_ft / d


def verification_deviation(model_rooms: list[dict], verified: dict[str, float]) -> dict:
    """Compare model areas with contractor-verified areas per room (launch gate: validate area)."""
    out = {}
    for m in model_metrics(model_rooms)["rooms"]:
        if m["id"] in verified:
            v = float(verified[m["id"]])
            out[m["id"]] = {"model": m["net_sqft"], "verified": v, "deviation": round((m["net_sqft"] - v) / v, 4) if v else None}
    total_m = sum(x["model"] for x in out.values())
    total_v = sum(x["verified"] for x in out.values())
    return {"rooms": out, "total_model": round(total_m, 2), "total_verified": round(total_v, 2),
            "deviation": round((total_m - total_v) / total_v, 4) if total_v else None}


# ---------------------------------------------------------------------------------------------- cut layout
def _lay_rows(runs_in: list[float], plank_len_in: float, min_piece_in: float, stagger_in: float) -> int:
    """Planks needed to lay rows of the given lengths (inches), in order, reusing offcuts that are long enough and
    keep the joints staggered."""
    L, planks, pool, prev = plank_len_in, 0, [], None
    for run in runs_in:
        if run <= 1e-6:
            continue
        usable = [o for o in pool if o >= min_piece_in and (prev is None or abs(o - prev) >= stagger_in)]
        if usable:
            start = max(usable)
            pool.remove(start)
        else:
            planks += 1
            start = L if prev is None or abs(L - prev) >= stagger_in else L / 2  # stagger the joints
            if L - start >= min_piece_in:
                pool.append(L - start)
        first = min(start, run)
        if start - first >= min_piece_in:
            pool.append(start - first)
        remaining = run - first
        full = math.floor(remaining / L + 1e-9)
        planks += full
        remaining -= full * L
        if remaining > 1e-6:
            planks += 1
            if L - remaining >= min_piece_in:
                pool.append(L - remaining)
        prev = start
    return planks


def plank_layout(run_ft: float, span_ft: float, plank_len_in: float, plank_w_in: float, *, min_piece_in: float = 8.0,
                 stagger_in: float = 6.0) -> dict:
    """Simulate straight-lay rows across a rectangle, reusing each row's offcut to start the next row when it is
    long enough and staggered. Returns planks used and the resulting waste share. A suggestion for the
    contractor's waste factor; it does not replace it."""
    if min(run_ft, span_ft) <= 0 or min(plank_len_in, plank_w_in) <= 0:
        raise GeometryError("room and plank dimensions must be positive")
    rows = math.ceil(span_ft * 12.0 / plank_w_in - 1e-9)
    planks = _lay_rows([run_ft * 12.0] * rows, plank_len_in, min_piece_in, stagger_in)
    used = planks * plank_len_in * plank_w_in / 144.0
    floor = run_ft * span_ft
    return {"rows": rows, "planks": planks, "material_sqft": round(used, 2), "waste": round(max(0.0, used / floor - 1), 4)}


def _chords(poly: list[Point], y: float) -> list[tuple[float, float]]:
    xs = []
    for (x1, y1), (x2, y2) in edges(poly):
        if (y1 <= y < y2) or (y2 <= y < y1):
            xs.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
    xs.sort()
    return [(xs[i], xs[i + 1]) for i in range(0, len(xs) - 1, 2)]


def suggested_waste(room: dict, plank_len_in: float, plank_w_in: float, direction_deg: float = 0.0, *,
                    min_piece_in: float = 8.0, stagger_in: float = 6.0) -> dict:
    """Cut-layout waste for a room in a laying direction. Each row (one plank wide) must cover the widest part of
    the outline inside its band, so angled walls, diagonal lays and notches cost material. Rows are laid in order,
    reusing offcuts. Angled offcuts are reused as if square-ended, so diagonal results are a lower bound; the
    pattern allowance in the rate card is added on top. A suggestion for the contractor's waste factor; it does not
    replace it."""
    if min(plank_len_in, plank_w_in) <= 0:
        raise GeometryError("plank dimensions must be positive")
    poly = rotate(validate_polygon(room["polygon"]), -direction_deg)
    _, y0, _, y1 = bbox(poly)
    w = plank_w_in / 12.0
    runs, y = [], y0
    while y < y1 - 1e-9:
        top, bot = y + 1e-6, min(y + w, y1) - 1e-6
        mid = [c for yy in (top, (top + bot) / 2, bot) for c in _chords(poly, yy)]
        merged: list[list[float]] = []
        for a, b in sorted(mid):  # union of overlapping intervals across the band
            if merged and a <= merged[-1][1] + 1e-9:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        runs.extend((b - a) * 12.0 for a, b in merged)
        y += w
    planks = _lay_rows(runs, plank_len_in, min_piece_in, stagger_in)
    used = planks * plank_len_in * plank_w_in / 144.0
    floor = area(poly)
    return {"rows": len(runs), "planks": planks, "material_sqft": round(used, 2), "floor_sqft": round(floor, 2),
            "waste": round(max(0.0, used / floor - 1), 4), "direction_deg": direction_deg}


# ---------------------------------------------------------------------------------------------- drawings
def takeoff_svg(rooms: list[dict], title: str = "Floor plan", px_per_ft: float = 18.0) -> str:
    """A dimensioned 2D takeoff drawing (SVG): rooms, exclusions, zones, edge lengths and net areas."""
    metrics = {m["id"]: m for m in model_metrics(rooms)["rooms"]}
    all_pts = [p for r in rooms for p in _pts(r["polygon"])]
    minx, miny = min(p[0] for p in all_pts), min(p[1] for p in all_pts)
    maxx, maxy = max(p[0] for p in all_pts), max(p[1] for p in all_pts)
    pad = 40
    w, h = (maxx - minx) * px_per_ft + 2 * pad, (maxy - miny) * px_per_ft + 2 * pad + 30

    def xy(p):
        return pad + (p[0] - minx) * px_per_ft, 30 + pad + (maxy - p[1]) * px_per_ft  # y up in plan space

    def path(poly):
        return " ".join(f"{x:.1f},{y:.1f}" for x, y in (xy(p) for p in _pts(poly)))

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w:.0f}" height="{h:.0f}" viewBox="0 0 {w:.0f} {h:.0f}" '
           'font-family="Helvetica, Arial, sans-serif">',
           f'<text x="{pad}" y="24" font-size="15" font-weight="bold">{_esc(title)}</text>']
    for r in rooms:
        out.append(f'<polygon points="{path(r["polygon"])}" fill="#f3ede4" stroke="#222" stroke-width="2"/>')
        for z in r.get("zones") or []:
            out.append(f'<polygon points="{path(z["polygon"])}" fill="#dfe8f3" stroke="#4a6fa5" stroke-dasharray="4 3"/>')
        for ex in r.get("exclusions") or []:
            out.append(f'<polygon points="{path(ex["polygon"])}" fill="#cfcfcf" stroke="#777"/>')
        for a, b in edges(r["polygon"]):
            (ax, ay), (bx, by) = xy(a), xy(b)
            length = math.dist(a, b)
            if length * px_per_ft < 30:
                continue
            out.append(f'<text x="{(ax + bx) / 2:.1f}" y="{(ay + by) / 2 - 4:.1f}" font-size="10" text-anchor="middle" '
                       f'fill="#555">{_ft_in(length)}</text>')
        cx = sum(p[0] for p in _pts(r["polygon"])) / len(_pts(r["polygon"]))
        cy = sum(p[1] for p in _pts(r["polygon"])) / len(_pts(r["polygon"]))
        x, y = xy((cx, cy))
        m = metrics.get(str(r.get("id")))
        out.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="12" text-anchor="middle" font-weight="bold">{_esc(r.get("name", ""))}</text>')
        if m:
            out.append(f'<text x="{x:.1f}" y="{y + 14:.1f}" font-size="11" text-anchor="middle">{m["net_sqft"]:,.0f} sq ft</text>')
    out.append("</svg>")
    return "\n".join(out)


def _ft_in(length_ft: float) -> str:
    total = round(length_ft * 12)
    return f"{total // 12}' {total % 12}\""


def _esc(s: str) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
