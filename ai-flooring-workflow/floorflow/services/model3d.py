"""3D room models (overview: "Interactive 3D: apply PBR textures to an editable room mesh").

``build_gltf`` turns the room model (feet) into a glTF 2.0 file (metres, y up): one floor mesh per room,
triangulated by ear clipping with exclusions left out of the floor's area by keeping them as separate grey meshes,
and walls extruded along each room's outline. Floor UVs are in real units of the selected product (one UV unit per
plank or tile length), so a texture keeps its true scale in any viewer. The browser viewer builds the same scene
from the room JSON with Three.js; this file is the export ("export 3D models").
"""

from __future__ import annotations

import base64
import json
import struct

from floorflow.services import geometry

FT_TO_M = 1 / geometry.FT_PER_M


def triangulate(poly) -> list[tuple[int, int, int]]:
    """Ear clipping for a simple polygon. Returns index triples into the (deduplicated) point list."""
    pts = geometry._pts(poly)
    idx = list(range(len(pts)))
    if geometry.signed_area(pts) < 0:
        idx.reverse()
    tris: list[tuple[int, int, int]] = []
    guard = 0
    while len(idx) > 3 and guard < 10_000:
        guard += 1
        n = len(idx)
        for i in range(n):
            a, b, c = idx[i - 1], idx[i], idx[(i + 1) % n]
            pa, pb, pc = pts[a], pts[b], pts[c]
            if geometry._orient(pa, pb, pc) <= 1e-12:
                continue  # reflex corner
            if any(geometry.contains([pa, pb, pc], pts[j]) for j in idx if j not in (a, b, c)):
                continue
            tris.append((a, b, c))
            idx.pop(i)
            break
        else:
            break  # degenerate input
    if len(idx) == 3:
        tris.append((idx[0], idx[1], idx[2]))
    return tris


class _Buf:
    def __init__(self):
        self.data = bytearray()
        self.views: list[dict] = []
        self.accessors: list[dict] = []

    def add(self, values: list, comp: str, count_type: str, target: int | None = None, minmax: bool = False) -> int:
        fmt = {"f": "<f", "H": "<H", "I": "<I"}[comp]
        while len(self.data) % 4:
            self.data.append(0)
        off = len(self.data)
        flat = [v for row in values for v in (row if isinstance(row, (list, tuple)) else [row])]
        for v in flat:
            self.data += struct.pack(fmt, v)
        view = {"buffer": 0, "byteOffset": off, "byteLength": len(self.data) - off}
        if target:
            view["target"] = target
        self.views.append(view)
        acc = {"bufferView": len(self.views) - 1, "componentType": {"f": 5126, "H": 5123, "I": 5125}[comp],
               "count": len(values), "type": count_type}
        if minmax:
            dims = len(values[0])
            acc["min"] = [min(v[i] for v in values) for i in range(dims)]
            acc["max"] = [max(v[i] for v in values) for i in range(dims)]
        self.accessors.append(acc)
        return len(self.accessors) - 1


def _hex_rgb(color: str) -> list[float]:
    c = (color or "#a07850").lstrip("#")
    c = c if len(c) == 6 else "a07850"
    return [int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)] + [1.0]


def build_gltf(rooms: list[dict], finishes: dict[str, dict] | None = None, wall_height_ft: float = 8.0) -> dict:
    """``finishes``: room id -> {"color": "#rrggbb", "uv_ft": plank or tile length in feet, "name": product}."""
    finishes = finishes or {}
    buf = _Buf()
    meshes, nodes, materials = [], [], [{"name": "wall", "pbrMetallicRoughness": {"baseColorFactor": [0.93, 0.92, 0.9, 1],
                                                                                "metallicFactor": 0, "roughnessFactor": 0.9}},
                                         {"name": "excluded", "pbrMetallicRoughness": {"baseColorFactor": [0.6, 0.6, 0.6, 1],
                                                                                    "metallicFactor": 0, "roughnessFactor": 1}}]

    def flat_mesh(name, poly, material, uv_ft=None, y=0.0):
        pts = geometry._pts(poly)
        tris = triangulate(pts)
        pos = [[x * FT_TO_M, y, -z * FT_TO_M] for x, z in pts]
        uv_scale = uv_ft or 4.0
        uvs = [[x / uv_scale, z / uv_scale] for x, z in pts]
        normals = [[0.0, 1.0, 0.0]] * len(pts)
        # glTF front faces are counter-clockwise seen from above (+y); orient each triangle so its normal points up
        indices = []
        for a, b, c in tris:
            (ax, _, az), (bx, _, bz), (cx, _, cz) = pos[a], pos[b], pos[c]
            up = (cx - ax) * (bz - az) - (bx - ax) * (cz - az) > 0  # y of (b - a) x (c - a)
            indices += (a, b, c) if up else (a, c, b)
        prim = {"attributes": {"POSITION": buf.add(pos, "f", "VEC3", 34962, True), "NORMAL": buf.add(normals, "f", "VEC3", 34962),
                               "TEXCOORD_0": buf.add(uvs, "f", "VEC2", 34962)},
                "indices": buf.add(indices, "I", "SCALAR", 34963), "material": material}
        meshes.append({"name": name, "primitives": [prim]})
        nodes.append({"name": name, "mesh": len(meshes) - 1})

    for r in rooms:
        if not r.get("include", True):
            continue
        rid = str(r.get("id"))
        f = finishes.get(rid, {})
        materials.append({"name": f"floor {r.get('name', rid)}", "pbrMetallicRoughness": {
            "baseColorFactor": _hex_rgb(f.get("color")), "metallicFactor": 0, "roughnessFactor": float(f.get("roughness", 0.6))}})
        flat_mesh(f"floor {r.get('name', rid)}", r["polygon"], len(materials) - 1, f.get("uv_ft"))
        for ex in r.get("exclusions") or []:
            flat_mesh(f"excluded {ex.get('name', '')}", ex["polygon"], 1, None, y=0.005)
        h = float(r.get("height_ft", wall_height_ft)) * FT_TO_M
        pos, idx, nrm = [], [], []
        for (x1, z1), (x2, z2) in geometry.edges(r["polygon"]):
            base = len(pos)
            a, b = [x1 * FT_TO_M, -z1 * FT_TO_M], [x2 * FT_TO_M, -z2 * FT_TO_M]
            pos += [[a[0], 0, a[1]], [b[0], 0, b[1]], [b[0], h, b[1]], [a[0], h, a[1]]]
            dx, dz = b[0] - a[0], b[1] - a[1]
            ln = max(1e-9, (dx * dx + dz * dz) ** 0.5)
            n = [dz / ln, 0.0, -dx / ln]
            nrm += [n] * 4
            idx += [base, base + 1, base + 2, base, base + 2, base + 3]
        if pos:
            prim = {"attributes": {"POSITION": buf.add(pos, "f", "VEC3", 34962, True), "NORMAL": buf.add(nrm, "f", "VEC3", 34962)},
                    "indices": buf.add(idx, "I", "SCALAR", 34963), "material": 0}
            meshes.append({"name": f"walls {r.get('name', rid)}", "primitives": [prim]})
            nodes.append({"name": f"walls {r.get('name', rid)}", "mesh": len(meshes) - 1})
    while len(buf.data) % 4:
        buf.data.append(0)
    for m in materials:
        m["doubleSided"] = True
    return {"asset": {"version": "2.0", "generator": "FloorFlow"}, "scene": 0, "scenes": [{"nodes": list(range(len(nodes)))}],
            "nodes": nodes, "meshes": meshes, "materials": materials, "accessors": buf.accessors, "bufferViews": buf.views,
            "buffers": [{"byteLength": len(buf.data),
                         "uri": "data:application/octet-stream;base64," + base64.b64encode(bytes(buf.data)).decode()}]}


def gltf_bytes(rooms: list[dict], finishes: dict | None = None) -> bytes:
    return json.dumps(build_gltf(rooms, finishes), separators=(",", ":")).encode()
