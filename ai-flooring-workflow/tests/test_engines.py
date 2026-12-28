"""Deterministic engines: geometry, estimating (the overview's worked examples), vision, measurement, 3D, catalog."""

import json
import struct
from decimal import Decimal

import cv2
import numpy as np
import pytest

from floorflow.integrations.llm import FakeLLM, strip_numbers
from floorflow.redact import redact_text
from floorflow.services import estimating, geometry, measurement, model3d, samples, vision
from floorflow.services.estimating import ProductInput, Scope


# ------------------------------------------------------------------------------------------- geometry
def test_room_metrics_net_area_baseboard_and_flags():
    m = geometry.room_metrics(samples.ROOMS[0])
    assert m.gross_sqft == 320 and m.excluded_sqft == 8 and m.net_sqft == 312
    assert m.baseboard_lf == pytest.approx(72 - 7)  # perimeter minus the two door widths
    assert m.transitions == 1
    hall = geometry.room_metrics(samples.ROOMS[1])
    assert hall.zones == {"entry": 16} and hall.remainder_sqft == 144


def test_invalid_geometry_is_refused():
    with pytest.raises(geometry.GeometryError):
        geometry.validate_polygon([[0, 0], [10, 10], [10, 0], [0, 10]])  # self-intersecting
    with pytest.raises(geometry.GeometryError):
        geometry.room_metrics({"id": "a", "name": "A", "polygon": [[0, 0], [10, 0], [10, 10], [0, 10]],
                               "exclusions": [{"polygon": [[8, 8], [12, 8], [12, 12], [8, 12]]}]})
    with pytest.raises(geometry.GeometryError):
        geometry.model_metrics([{"id": "a", "polygon": geometry.rectangle(5, 5)}, {"id": "a", "polygon": geometry.rectangle(5, 5)}])


def test_l_shaped_room_and_units():
    poly = [[0, 0], [20, 0], [20, 10], [10, 10], [10, 16], [0, 16]]
    assert geometry.area(poly) == 260
    assert geometry.to_feet(1, "m") == pytest.approx(3.28084, rel=1e-5)
    assert geometry.to_feet(12, "in") == 1


def test_verification_deviation():
    dev = geometry.verification_deviation(samples.ROOMS, {"living": 312 * 1.02, "hall": 160 * 1.02})
    assert dev["deviation"] == pytest.approx(1 / 1.02 - 1, abs=1e-4)  # (model - verified) / verified


def test_cut_layout_waste_is_reasonable_and_grows_on_diagonal():
    room = {"id": "r", "polygon": geometry.rectangle(12, 15)}
    straight = geometry.suggested_waste(room, 48, 7, 0)
    diagonal = geometry.suggested_waste(room, 48, 7, 45)
    assert 0.02 <= straight["waste"] <= 0.15
    assert diagonal["waste"] > straight["waste"]


def test_takeoff_svg_escapes_names():
    svg = geometry.takeoff_svg([{"id": "a", "name": "<script>", "polygon": geometry.rectangle(10, 10)}])
    assert "<script>" not in svg and svg.startswith("<svg")


# ------------------------------------------------------------------------------------------- estimating
def _lvp(area):
    return ProductInput("p", "rev", "LVP", "LVP", "lvp", Decimal("3.50"), 20, area_sqft=area)


def test_overview_worked_example_1000_sqft_lvp():
    """Section 04: 1,000 sq ft of LVP with removal, prep, underlayment and 120 lf of baseboard."""
    r = estimating.compute([_lvp(1000)], Scope(installed_sqft=1000, baseboard_lf=120, removal={"carpet": 1000}), None)
    assert r.totals["direct_subtotal"] == "8960.00"
    assert r.totals["markup"] == "1792.00"
    assert r.totals["total"] == "10752.00"
    assert r.totals["per_sqft_pre_tax"] == "10.75"
    assert r.quantities[0]["units"] == 55  # ceil(1000 x 1.10 / 20)


def test_overview_proposal_example_engineered_oak():
    eh = ProductInput("p", "rev", "EH", "Oak", "engineered_hardwood", Decimal("6.50"), 20, area_sqft=1000)
    # materials $7,150 + labor $4,000 + removal $1,000 + preparation $750 + trim and accessories $500
    rates = {"markup_pct": "0"}
    scope = Scope(installed_sqft=1000, removal={"carpet": 1000}, baseboard=False, underlayment=False,
                  accessories_allowance=Decimal("500"))
    r = estimating.compute([eh], scope, rates)
    amounts = {line.code: line.amount for line in r.lines}
    assert r.totals["total"] == "13400.00" and Decimal("7150.00") in amounts.values()


def test_cartons_round_up_and_pattern_waste_adds():
    assert estimating.cartons(100, 0.10, 20) == 6
    base = estimating.compute([_lvp(500)], Scope(installed_sqft=500, prep=False, underlayment=False, baseboard=False), None)
    hb = estimating.compute([ProductInput("p", "rev", "LVP", "LVP", "lvp", Decimal("3.50"), 20, area_sqft=500, pattern="herringbone")],
                            Scope(installed_sqft=500, prep=False, underlayment=False, baseboard=False), None,
                            {"straight": 0, "herringbone": 0.10})
    assert hb.quantities[0]["units"] > base.quantities[0]["units"]


def test_unpriced_items_are_flagged_not_invented():
    r = estimating.compute([_lvp(200)], Scope(installed_sqft=200, transitions=2, stairs=3), None)
    assert any("transition" in f.lower() for f in r.flags) and any("stair" in f.lower() for f in r.flags)
    assert all("transition" not in line.label.lower() and "stair" not in line.label.lower() for line in r.lines)
    assert len(r.totals["unpriced"]) == 2  # a final estimate is refused until these are priced (test_workflow)
    carpet = ProductInput("c", "rev", "CP", "Carpet", "carpet", Decimal("3"), 30, area_sqft=100)
    r = estimating.compute([carpet], Scope(installed_sqft=100), None)
    assert r.totals["unpriced"] and not any("labor" in line.label.lower() for line in r.lines)


def test_discount_above_limit_needs_owner():
    r = estimating.compute([_lvp(300)], Scope(installed_sqft=300, discount_pct=Decimal("0.15")), None)
    assert r.totals["discount_needs_owner"] is True
    r = estimating.compute([_lvp(300)], Scope(installed_sqft=300, discount_pct=Decimal("0.05")), None)
    assert r.totals["discount_needs_owner"] is False


def test_status_and_budget_range():
    assert estimating.status_for("unscaled", False, False, False) == "conceptual"
    assert estimating.status_for("verified", True, True, True) == "final"
    rng = estimating.budget_range(Decimal("10000"), "preliminary")
    assert rng["low"] == "8500.00" and rng["high"] == "11500.00"


# ------------------------------------------------------------------------------------------- vision
def test_segmentation_finds_floor_not_sofa_or_walls():
    img = samples.room_photo()
    fm = vision.ClassicSegmenter().segment(img)
    h, w = img.shape[:2]
    sofa = fm.mask[int(h * .52):int(h * .68), int(w * .57):int(w * .78)]
    wall = fm.mask[:int(h * .35)]
    floor = fm.mask[int(h * .8):, int(w * .1):int(w * .4)]
    assert sofa.mean() < 0.05 * 255 and wall.mean() < 0.02 * 255 and floor.mean() > 0.9 * 255


def test_render_changes_only_the_floor():
    img = samples.room_photo()
    fm = vision.ClassicSegmenter().segment(img)
    quad = vision.floor_quad(fm.mask)
    tex = vision.procedural_texture("engineered_hardwood", "#c29a6b", 12, 14, plank_len_in=72, plank_w_in=7.5, pattern="herringbone")
    out = vision.render(img, fm.mask, quad, tex)
    assert out.shape == img.shape
    assert np.abs(out[:150].astype(int) - img[:150].astype(int)).mean() < 1  # walls untouched
    assert np.abs(out[-80:].astype(int) - img[-80:].astype(int)).mean() > 20  # floor replaced


def test_sanitize_strips_exif_and_downscales():
    from PIL import Image

    im = Image.fromarray(samples.room_photo(w=3000, h=2000)[:, :, ::-1])
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"
    exif[0x0110] = "Model X"
    import io

    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif.tobytes())
    clean, w, h = vision.sanitize(buf.getvalue(), 2400)
    out = Image.open(io.BytesIO(clean))
    assert max(w, h) == 2400 and not out.getexif()


# ------------------------------------------------------------------------------------------- measurement
def test_trace_plan_measures_rooms_wall_to_wall():
    img, bar_px = samples.floor_plan()
    out = measurement.trace_plan(cv2.cvtColor(img, cv2.COLOR_GRAY2BGR), 20 / bar_px)
    areas = sorted(geometry.room_metrics(r).net_sqft for r in out["rooms"])
    # inner faces: each room loses half a wall thickness on every side compared with the centre-line size
    assert areas[0] == pytest.approx(150, rel=0.05) and areas[1] == pytest.approx(306, rel=0.05)


def test_roomplan_import():
    doc = {"format": "floorflow-roomplan-v1", "floors": [{"name": "Den", "corners": [[0, 0], [4, 0], [4, 3], [0, 3]],
                                                          "doors": [{"width": 0.9}]}], "wall_height_m": 2.5}
    out = measurement.import_roomplan(json.dumps(doc).encode())
    assert out["rooms"][0]["name"] == "Den"
    assert geometry.area(out["rooms"][0]["polygon"]) == pytest.approx(12 * 10.7639, rel=1e-3)
    with pytest.raises(measurement.MeasurementError):
        measurement.import_roomplan(b'{"format": "other"}')


def test_point_cloud_import_binary_ply():
    rng = np.random.default_rng(0)
    floor = np.c_[rng.uniform(0, 5, 20000), np.zeros(20000) + rng.normal(0, 0.005, 20000), rng.uniform(0, 4, 20000)]
    wall = np.c_[rng.uniform(0, 5, 4000), rng.uniform(0, 2.4, 4000), np.zeros(4000)]
    pts = np.vstack([floor, wall]).astype("<f4")
    header = f"ply\nformat binary_little_endian 1.0\nelement vertex {len(pts)}\nproperty float x\nproperty float y\nproperty float z\nend_header\n"
    data = header.encode() + b"".join(struct.pack("<fff", *p) for p in pts)
    out = measurement.import_point_cloud(data)
    assert geometry.area(out["rooms"][0]["polygon"]) == pytest.approx(20 * 10.7639, rel=0.06)


# ------------------------------------------------------------------------------------------- 3D
def test_gltf_is_valid_and_floor_area_matches():
    g = model3d.build_gltf(samples.ROOMS)
    assert g["asset"]["version"] == "2.0" and g["buffers"][0]["uri"].startswith("data:")
    assert sum(len(model3d.triangulate(r["polygon"])) for r in samples.ROOMS) == 4
    assert json.loads(model3d.gltf_bytes(samples.ROOMS))["nodes"]


def test_triangulation_of_l_shape_covers_area():
    poly = [[0, 0], [20, 0], [20, 10], [10, 10], [10, 16], [0, 16]]
    tris = model3d.triangulate(poly)
    total = sum(geometry.area([poly[a], poly[b], poly[c]]) for a, b, c in tris)
    assert total == pytest.approx(260)


# ------------------------------------------------------------------------------------------- AI guardrails
def test_llm_text_carries_no_numbers():
    text, n = strip_numbers("About 450 sq ft at $6.50/sq ft, 23 cartons, 10% waste, 12 ft wide")
    assert n >= 4 and "$" not in text and "450" not in text and "%" not in text
    note = FakeLLM().proposal_note({"rooms": ["Den"], "product": "Oak", "kind": "final"})
    assert not any(ch.isdigit() for ch in note)


def test_redaction_removes_contact_details():
    out = redact_text("Pat Lee, pat@example.com, 512-555-0100, 12 Oak Street", names=["Pat Lee"])
    assert "pat@example.com" not in out and "555" not in out and "Pat Lee" not in out


def test_gltf_floors_face_up():
    import base64

    g = model3d.build_gltf(samples.ROOMS)
    raw = base64.b64decode(g["buffers"][0]["uri"].split(",", 1)[1])

    def acc(i):
        a = g["accessors"][i]
        v = g["bufferViews"][a["bufferView"]]
        n = {"SCALAR": 1, "VEC2": 2, "VEC3": 3}[a["type"]]
        dt = "<f4" if a["componentType"] == 5126 else "<u4"
        return np.frombuffer(raw, dt, a["count"] * n, v.get("byteOffset", 0) + a.get("byteOffset", 0)).reshape(-1, n)

    for mesh in g["meshes"]:
        if not mesh["name"].startswith("floor"):
            continue
        prim = mesh["primitives"][0]
        pos, idx = acc(prim["attributes"]["POSITION"]), acc(prim["indices"]).reshape(-1, 3)
        for a, b, c in idx:
            assert np.cross(pos[b] - pos[a], pos[c] - pos[a])[1] > 0
