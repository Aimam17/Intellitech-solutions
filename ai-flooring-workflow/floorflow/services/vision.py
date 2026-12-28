"""Photo visualizer (overview section 01): floor segmentation, perspective mapping, occlusion and lighting
preservation.

1. ``sanitize``: decode (applying the EXIF orientation), downscale, and re-encode. The stored image has no EXIF
   (GPS, device), so a shared photo cannot reveal where the home is.
2. ``segment``: a floor mask. ``ClassicSegmenter`` (OpenCV GrabCut seeded from the lower image) runs everywhere;
   ``Sam2Segmenter`` calls a SAM 2 endpoint with a point prompt on the floor. Furniture and rugs fall outside the
   mask, so they stay in front of the new floor (occlusion).
3. ``floor_quad``: four corners of the floor plane (far left, far right, near right, near left), suggested from the
   mask and editable by the user. With the floor's approximate width and depth they fix the texture scale.
4. ``render``: the product texture is laid out in floor coordinates (real plank or tile size, pattern, direction),
   warped by the homography into the photo, shaded by the original floor's lighting, and blended inside the mask.

Previews are illustrative: production uses authorized product textures, and color is confirmed with physical
samples. A single photo never measures the floor (see services/measurement.py).
"""

from __future__ import annotations

import base64
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass

import cv2
import numpy as np

PX_PER_FT = 48  # texture resolution in floor space


class VisionError(ValueError):
    pass


# ---------------------------------------------------------------------------------------------- images
def decode(data: bytes) -> np.ndarray:
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)  # applies EXIF orientation
    if img is None:
        raise VisionError("not a readable image")
    return img


def sanitize(data: bytes, max_side: int = 2400, quality: int = 90) -> tuple[bytes, int, int]:
    """Re-encode without metadata (EXIF/GPS), oriented and downscaled. Returns JPEG bytes, width, height."""
    img = decode(data)
    h, w = img.shape[:2]
    s = min(1.0, max_side / max(h, w))
    if s < 1.0:
        img = cv2.resize(img, (round(w * s), round(h * s)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise VisionError("could not encode the image")
    return buf.tobytes(), img.shape[1], img.shape[0]


def jpeg(img: np.ndarray, quality: int = 88) -> bytes:
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])[1].tobytes()


def png(img: np.ndarray) -> bytes:
    return cv2.imencode(".png", img)[1].tobytes()


# ---------------------------------------------------------------------------------------------- segmentation
@dataclass
class FloorMask:
    mask: np.ndarray  # uint8 0/255, image size
    confidence: float
    method: str

    @property
    def share(self) -> float:
        return float((self.mask > 0).mean())


class Segmenter(ABC):
    name = "base"

    @abstractmethod
    def segment(self, img: np.ndarray, hint_point: tuple[int, int] | None = None) -> FloorMask: ...


def _clean(mask: np.ndarray) -> np.ndarray:
    """Keep the largest region touching the bottom third, fill small holes, smooth the edge."""
    h, w = mask.shape
    k = max(3, (min(h, w) // 150) | 1)
    m = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(m)
    best, best_area = 0, 0
    for i in range(1, n):
        x, y, bw, bh, a = stats[i]
        if y + bh >= h * 0.67 and a > best_area:
            best, best_area = i, a
    out = np.where(labels == best, 255, 0).astype(np.uint8) if best else np.zeros_like(mask)
    # fill holes smaller than ~1% of the image (seams, reflections), keep large ones (furniture)
    inv = cv2.bitwise_not(out)
    n2, lab2, st2, _ = cv2.connectedComponentsWithStats(inv)
    for i in range(1, n2):
        x, y, bw, bh, a = st2[i]
        touches_edge = x == 0 or y == 0 or x + bw >= w or y + bh >= h
        if not touches_edge and a < 0.01 * h * w:
            out[lab2 == i] = 255
    return out


class ClassicSegmenter(Segmenter):
    """Edge-aware region growing from seeds near the bottom of the photo (the floor is almost always there).

    The photo is smoothed with an edge-preserving filter, then flooded from several seeds with a floating
    tolerance, so gradual lighting changes stay inside the floor while the sharp edges of furniture, rugs and the
    wall base stop it. The tolerance grows until the region would leak into the upper photo; if region growing
    finds too little, GrabCut seeded from the lower image is the fallback. SAM 2 replaces all of this when an
    endpoint is configured."""

    name = "classic"

    def segment(self, img, hint_point=None):
        h, w = img.shape[:2]
        s = min(1.0, 640 / max(h, w))
        small = cv2.resize(img, (round(w * s), round(h * s)), interpolation=cv2.INTER_AREA) if s < 1 else img.copy()
        sh, sw = small.shape[:2]
        smooth = cv2.bilateralFilter(small, 9, 40, 9)
        seeds = [(int(sw * f), int(sh * 0.95)) for f in (0.3, 0.5, 0.7)]
        if hint_point is not None:
            seeds.append((int(hint_point[0] * s), int(hint_point[1] * s)))
        best = None
        for tol in (3, 4, 5, 6, 8, 10):
            ff = np.zeros((sh + 2, sw + 2), np.uint8)
            for seed in seeds:
                if ff[seed[1] + 1, seed[0] + 1] == 0:
                    cv2.floodFill(smooth, ff, seed, (0, 0, 0), (tol,) * 3, (tol,) * 3,
                                  4 | cv2.FLOODFILL_MASK_ONLY | (255 << 8))
            m = ff[1:-1, 1:-1]
            if (m[: int(sh * 0.2)] > 0).mean() > 0.02 or (m > 0).mean() > 0.8:
                break  # leaked into the ceiling or walls
            best = m.copy()
        method = "region"
        if best is None or (best > 0).mean() < 0.05:
            best = self._grabcut(small)
            method = "grabcut"
        k = max(3, (min(sh, sw) // 120) | 1)
        best = cv2.morphologyEx(best, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
        m = _clean(best)
        mask = cv2.resize(m, (w, h), interpolation=cv2.INTER_NEAREST) if s < 1 else m
        share = float((mask > 0).mean())
        bottom = float((mask[-max(2, h // 50):] > 0).mean())
        conf = 0.3 + 0.35 * min(1.0, bottom) + (0.15 if 0.1 <= share <= 0.7 else -0.2) + (0.1 if method == "region" else 0)
        return FloorMask(mask, round(max(0.05, min(0.9, conf)), 3), f"{self.name}:{method}")

    @staticmethod
    def _grabcut(small: np.ndarray) -> np.ndarray:
        sh, sw = small.shape[:2]
        gc = np.full((sh, sw), cv2.GC_PR_BGD, np.uint8)
        gc[: int(sh * 0.30), :] = cv2.GC_BGD
        gc[int(sh * 0.60):, :] = cv2.GC_PR_FGD
        gc[int(sh * 0.90):, int(sw * 0.3): int(sw * 0.7)] = cv2.GC_FGD
        bgd, fgd = np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64)
        cv2.grabCut(small, gc, None, bgd, fgd, 4, cv2.GC_INIT_WITH_MASK)
        return np.where((gc == cv2.GC_FGD) | (gc == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)


class Sam2Segmenter(Segmenter):  # pragma: no cover - needs a deployed SAM 2 endpoint
    """POST {"image_b64", "points": [[x, y]], "labels": [1]} to a SAM 2 service; expects {"mask_png_b64", "score"}."""

    name = "sam2"

    def __init__(self, endpoint: str, client=None):
        import httpx

        self.endpoint = endpoint
        self.http = client or httpx.Client(timeout=60)

    def segment(self, img, hint_point=None):
        h, w = img.shape[:2]
        point = hint_point or (w // 2, int(h * 0.9))
        r = self.http.post(self.endpoint, json={"image_b64": base64.b64encode(jpeg(img)).decode(),
                                                "points": [list(point)], "labels": [1]})
        r.raise_for_status()
        body = r.json()
        m = cv2.imdecode(np.frombuffer(base64.b64decode(body["mask_png_b64"]), np.uint8), cv2.IMREAD_GRAYSCALE)
        if m is None or m.shape != (h, w):
            raise VisionError("segmentation service returned an unusable mask")
        return FloorMask(_clean(np.where(m > 127, 255, 0).astype(np.uint8)), float(body.get("score", 0.8)), self.name)


def floor_quad(mask: np.ndarray) -> list[list[int]]:
    """Suggested floor-plane corners: far-left, far-right, near-right, near-left (image pixels)."""
    ys, xs = np.nonzero(mask)
    if len(xs) < 50:
        raise VisionError("no floor found; mark the floor corners by hand")
    h, w = mask.shape
    top = int(np.percentile(ys, 2))
    band = xs[(ys >= top) & (ys <= top + max(2, h // 60))]
    bottom = int(min(h - 1, np.percentile(ys, 99.5)))
    bband = xs[ys >= bottom - max(2, h // 60)]
    if len(band) == 0 or len(bband) == 0:
        raise VisionError("could not find the floor's edges")
    return [[int(band.min()), top], [int(band.max()), top], [int(bband.max()), bottom], [int(bband.min()), bottom]]


# ---------------------------------------------------------------------------------------------- textures
def _hex(color: str) -> tuple[int, int, int]:
    c = (color or "#a07850").lstrip("#")
    if len(c) != 6:
        c = "a07850"
    r, g, b = (int(c[i:i + 2], 16) for i in (0, 2, 4))
    return b, g, r  # BGR


def procedural_texture(category: str, color: str, width_ft: float, depth_ft: float, *, plank_len_in: float | None,
                       plank_w_in: float | None, pattern: str = "straight", direction_deg: float = 0.0,
                       seed: int = 7) -> np.ndarray:
    """A stand-in texture at real scale (no authorized texture uploaded): planks with stagger and grain variation,
    tiles with grout, carpet or epoxy. Laid out in floor coordinates, rotated by the installation direction."""
    rng = np.random.default_rng(seed)
    W, H = max(8, int(width_ft * PX_PER_FT)), max(8, int(depth_ft * PX_PER_FT))
    diag = int(math.hypot(W, H)) + 4
    base = np.array(_hex(color), np.float32)
    canvas = np.zeros((diag, diag, 3), np.float32)
    if category in ("carpet",):
        noise = rng.normal(0, 9, (diag, diag, 1)).astype(np.float32)
        canvas[:] = base + cv2.GaussianBlur(noise, (0, 0), 1.2)[..., None]
    elif category in ("epoxy",):
        canvas[:] = base
        flakes = rng.random((diag, diag)) < 0.02
        canvas[flakes] = np.clip(base + rng.normal(0, 60, (int(flakes.sum()), 3)), 0, 255)
    elif category.endswith("tile") or category == "natural_stone":
        tl = (plank_len_in or 24) / 12 * PX_PER_FT
        tw = (plank_w_in or 24) / 12 * PX_PER_FT
        grout = max(1, int(PX_PER_FT * 0.25 / 12 * 2))
        canvas[:] = base * 0.72  # grout
        y = 0.0
        row = 0
        while y < diag:
            x = -(tl / 2 if pattern == "brick" and row % 2 else 0)
            while x < diag:
                shade = base * (1 + rng.normal(0, 0.05)) + (rng.normal(0, 10, 3) if category == "natural_stone" else 0)
                cv2.rectangle(canvas, (int(x) + grout, int(y) + grout), (int(x + tl) - grout, int(y + tw) - grout),
                              tuple(float(c) for c in np.clip(shade, 0, 255)), -1)
                x += tl
            y += tw
            row += 1
    else:  # planks
        pl = (plank_len_in or 48) / 12 * PX_PER_FT
        pw = (plank_w_in or 7) / 12 * PX_PER_FT
        if pattern in ("herringbone", "chevron"):
            # Strips of planks at +45 / -45 degrees; herringbone offsets alternate strips by half a plank step
            # so the ends interlock, chevron keeps them aligned (mitred look).
            canvas[:] = base * 0.8
            sw = pl * 0.7071  # strip width: plank length projected at 45 degrees
            step = pw / 0.7071  # vertical step between planks in a strip
            for c in range(int(diag / sw) + 2):
                x0, x1 = c * sw, (c + 1) * sw
                d = 1 if c % 2 == 0 else -1
                off = (step / 2 if pattern == "herringbone" and c % 2 else 0) - sw
                y = off
                while y < diag + sw:
                    y0, y1 = (y, y + sw) if d > 0 else (y + sw, y)
                    pts = np.array([[x0, y0], [x1, y1], [x1, y1 + step - 1.5], [x0, y0 + step - 1.5]], np.int32)
                    shade = np.clip(base * (1 + rng.normal(0, 0.07)), 0, 255)
                    cv2.fillConvexPoly(canvas, pts, tuple(float(v) for v in shade))
                    y += step
        else:
            y, row = 0.0, 0
            while y < diag:
                offset = rng.uniform(0.2, 0.8) * pl if row else 0
                x = -offset
                while x < diag:
                    shade = np.clip(base * (1 + rng.normal(0, 0.07)), 0, 255)
                    cv2.rectangle(canvas, (int(x) + 1, int(y) + 1), (int(x + pl) - 1, int(y + pw) - 1),
                                  tuple(float(c) for c in shade), -1)
                    x += pl
                y += pw
                row += 1
        grain = cv2.GaussianBlur(rng.normal(0, 7, (diag, diag)).astype(np.float32), (0, 0), sigmaX=9, sigmaY=0.8)
        canvas += grain[..., None]
    rot = direction_deg + (45 if pattern == "diagonal" else 0)
    m = cv2.getRotationMatrix2D((diag / 2, diag / 2), rot, 1.0)
    canvas = cv2.warpAffine(canvas, m, (diag, diag), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    y0, x0 = (diag - H) // 2, (diag - W) // 2
    return np.clip(canvas[y0:y0 + H, x0:x0 + W], 0, 255).astype(np.uint8)


def tiled_texture(tile: np.ndarray, width_ft: float, depth_ft: float, tile_ft: float) -> np.ndarray:
    """An authorized product texture (one tile representing ``tile_ft`` feet) repeated over the floor at real scale."""
    W, H = max(8, int(width_ft * PX_PER_FT)), max(8, int(depth_ft * PX_PER_FT))
    side = max(4, int(tile_ft * PX_PER_FT))
    t = cv2.resize(tile, (side, side), interpolation=cv2.INTER_AREA)
    reps = (math.ceil(H / side), math.ceil(W / side), 1)
    return np.tile(t, reps)[:H, :W]


# ---------------------------------------------------------------------------------------------- render
def render(img: np.ndarray, mask: np.ndarray, quad: list[list[float]], texture: np.ndarray) -> np.ndarray:
    """Warp ``texture`` (floor coordinates: top edge = far side) onto the floor quad, keep the photo's lighting
    and anything outside the mask."""
    h, w = img.shape[:2]
    th, tw = texture.shape[:2]
    src = np.float32([[0, 0], [tw, 0], [tw, th], [0, th]])
    dst = np.float32(quad)
    if dst.shape != (4, 2) or cv2.contourArea(dst) < 100:
        raise VisionError("the floor corners do not form a usable area")
    hmat = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(texture, hmat, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    shading = cv2.GaussianBlur(gray, (0, 0), sigmaX=max(3, w / 60))
    inside = mask > 0
    mean = float(shading[inside].mean()) if inside.any() else 128.0
    shading = np.clip(shading / max(mean, 1.0), 0.45, 1.6)
    lit = np.clip(warped.astype(np.float32) * shading[..., None], 0, 255)
    alpha = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (0, 0), sigmaX=1.5)[..., None]
    alpha[mask == 0] = 0  # never paint over furniture or walls
    out = img.astype(np.float32) * (1 - alpha) + lit * alpha
    return out.astype(np.uint8)


def before_after(before: np.ndarray, after: np.ndarray) -> np.ndarray:
    h = 360
    a = cv2.resize(before, (int(before.shape[1] * h / before.shape[0]), h))
    b = cv2.resize(after, (int(after.shape[1] * h / after.shape[0]), h))
    gap = np.full((h, 8, 3), 255, np.uint8)
    return np.hstack([a, gap, b])
