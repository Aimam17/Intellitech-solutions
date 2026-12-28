"""Synthetic inputs for the demo and the tests: a room photo and a scanned floor plan, drawn in code so the
repository ships no customer imagery."""

from __future__ import annotations

import cv2
import numpy as np


def room_photo(w: int = 960, h: int = 720, seed: int = 3) -> np.ndarray:
    """A living room seen from standing height: walls, a carpeted floor with a lighting gradient, and a sofa."""
    img = np.zeros((h, w, 3), np.uint8)
    img[:] = (205, 210, 215)
    horizon = int(h * 0.42)
    floor = np.array([[int(w * 0.12), horizon], [int(w * 0.88), horizon], [w, h], [0, h]], np.int32)
    cv2.fillConvexPoly(img, floor, (40, 70, 110))
    for y in range(horizon, h):
        img[y] = np.clip(img[y].astype(int) + (y - horizon) // 8, 0, 255)
    cv2.rectangle(img, (int(w * 0.55), int(h * 0.50)), (int(w * 0.80), int(h * 0.70)), (150, 60, 20), -1)
    cv2.line(img, (int(w * 0.12), horizon), (int(w * 0.88), horizon), (120, 120, 120), 3)
    rng = np.random.default_rng(seed)
    return np.clip(img + rng.normal(0, 4, img.shape), 0, 255).astype(np.uint8)


def room_photo_jpeg(**kw) -> bytes:
    ok, buf = cv2.imencode(".jpg", room_photo(**kw), [cv2.IMWRITE_JPEG_QUALITY, 90])
    assert ok
    return buf.tobytes()


def floor_plan(px_per_ft: int = 20, wall_px: int = 8) -> tuple[np.ndarray, float]:
    """Two rooms side by side (20 x 16 ft and 10 x 16 ft, wall centre lines) drawn as a scanned plan.
    Returns the image and the pixel length of the 20 ft scale bar."""
    w, h = 32 * px_per_ft + 80, 18 * px_per_ft + 120
    img = np.full((h, w), 255, np.uint8)
    ox, oy = 40, 40
    cv2.rectangle(img, (ox, oy), (ox + 30 * px_per_ft, oy + 16 * px_per_ft), 0, wall_px)
    cv2.line(img, (ox + 20 * px_per_ft, oy), (ox + 20 * px_per_ft, oy + 16 * px_per_ft), 0, wall_px)
    y = oy + 16 * px_per_ft + 50
    cv2.line(img, (ox, y), (ox + 20 * px_per_ft, y), 0, 2)
    cv2.putText(img, "20 ft", (ox + 8 * px_per_ft, y - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.6, 0, 1)
    return img, float(20 * px_per_ft)


def floor_plan_png() -> bytes:
    img, _ = floor_plan()
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


ROOMS = [
    {"id": "living", "name": "Living room", "polygon": [[0, 0], [20, 0], [20, 16], [0, 16]],
     "exclusions": [{"name": "fireplace hearth", "polygon": [[8, 0], [12, 0], [12, 2], [8, 2]]}],
     "doorways": [{"width_ft": 3, "transition": True}, {"width_ft": 4, "transition": False}], "existing_floor": "carpet"},
    {"id": "hall", "name": "Hallway", "polygon": [[20, 0], [30, 0], [30, 16], [20, 16]],
     "zones": [{"id": "entry", "name": "Entry tile", "polygon": [[26, 12], [30, 12], [30, 16], [26, 16]]}],
     "doorways": [{"width_ft": 3, "transition": True}], "existing_floor": "carpet"},
]
