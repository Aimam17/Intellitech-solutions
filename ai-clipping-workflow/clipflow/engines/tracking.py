"""Subject tracking for vertical reframing (proposal: MediaPipe for tracking).

Samples frames, finds the main face with MediaPipe's FaceDetector (BlazeFace short-range model), falls back
to OpenCV's Haar detector, and returns a smoothed horizontal track. ``crop_x_expression`` turns the track into
an FFmpeg expression so the crop follows the subject smoothly instead of using one fixed position.
Any failure here returns no track: the render falls back to a centred crop rather than failing.
"""

from __future__ import annotations

import logging
import os
import statistics
from dataclasses import dataclass

log = logging.getLogger("clipflow.tracking")


@dataclass
class Track:
    times: list[float]  # seconds from clip start
    xs: list[float]  # face centre, 0..1 of source width
    detector: str

    @property
    def median(self) -> float:
        return statistics.median(self.xs)


def track_subject(path: str, start: float, end: float, model_path: str | None = None, step_s: float = 0.5) -> Track | None:
    try:
        import cv2
    except ImportError:
        return None
    try:
        mp_det = None
        try:
            mp_det = _mediapipe_detector(model_path)
        except Exception as e:  # noqa: BLE001 - e.g. missing libEGL in the image: say so instead of degrading silently
            log.warning("MediaPipe unavailable (%s: %s); falling back", type(e).__name__, e)
        detect, name = mp_det or _haar_detector(cv2) or (None, None)
        if detect is None:
            return None
        cap = cv2.VideoCapture(path)
        times, xs, t = [], [], start
        try:
            while t <= end:
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
                ok, frame = cap.read()
                if not ok:
                    break
                x = detect(frame)
                if x is not None:
                    times.append(t - start)
                    xs.append(x)
                t += step_s
        finally:
            cap.release()
        if len(xs) < 2:
            return None
        return Track(times, smooth(xs), name)
    except Exception as e:  # noqa: BLE001 - tracking must never break a render
        log.warning("tracking failed (%s: %s); using a centred crop", type(e).__name__, e)
        return None


def _mediapipe_detector(model_path: str | None):
    if not model_path or not os.path.exists(model_path):
        return None
    import cv2
    import mediapipe as mp
    from mediapipe.tasks import python as mp_python
    from mediapipe.tasks.python import vision

    detector = vision.FaceDetector.create_from_options(vision.FaceDetectorOptions(
        base_options=mp_python.BaseOptions(model_asset_path=model_path), min_detection_confidence=0.5))

    def detect(frame):
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        res = detector.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb))
        if not res.detections:
            return None
        box = max((d.bounding_box for d in res.detections), key=lambda b: b.width * b.height)
        return (box.origin_x + box.width / 2) / frame.shape[1]

    return detect, "mediapipe"


def _haar_detector(cv2):
    data_dir = getattr(getattr(cv2, "data", None), "haarcascades", "")
    if not data_dir or not hasattr(cv2, "CascadeClassifier"):
        return None
    cascade = cv2.CascadeClassifier(data_dir + "haarcascade_frontalface_default.xml")
    if cascade.empty():
        return None

    def detect(frame):
        faces = cascade.detectMultiScale(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), scaleFactor=1.1, minNeighbors=6,
                                         minSize=(60, 60))
        if not len(faces):
            return None
        x, _, w, _ = max(faces, key=lambda f: f[2] * f[3])
        return (x + w / 2) / frame.shape[1]

    return detect, "opencv-haar"


def smooth(xs: list[float], alpha: float = 0.35, deadzone: float = 0.04) -> list[float]:
    """Exponential smoothing plus a dead zone, so the camera holds still through small head movements."""
    out, cur = [], xs[0]
    for x in xs:
        target = cur + alpha * (x - cur)
        if abs(target - cur) >= deadzone * alpha:
            cur = target
        out.append(round(cur, 4))
    return out


def crop_x_expression(track: Track, src_w: int, crop_w: int, max_points: int = 40) -> str:
    """Piecewise-linear FFmpeg expression in ``t`` for the crop's x offset, clamped to the frame."""
    pts = list(zip(track.times, track.xs, strict=True))
    if len(pts) > max_points:  # thin evenly; keep first and last
        step = (len(pts) - 1) / (max_points - 1)
        pts = [pts[round(i * step)] for i in range(max_points)]

    def px(x: float) -> int:
        return int(max(0, min(src_w - crop_w, x * src_w - crop_w / 2)))

    expr = str(px(pts[-1][1]))
    for (t0, x0), (t1, x1) in reversed(list(zip(pts, pts[1:], strict=False))):
        a, b = px(x0), px(x1)
        seg = f"{a}+({b - a})*(t-{t0:.2f})/{max(t1 - t0, 0.01):.2f}" if a != b else str(a)
        expr = f"if(lt(t,{t1:.2f}),{seg},{expr})"
    return f"if(lt(t,{pts[0][0]:.2f}),{px(pts[0][1])},{expr})"
