import os

import numpy as np
import pytest

from clipflow.engines import tracking

MODEL = os.environ.get("CLIPFLOW_MEDIAPIPE_FACE_MODEL", "/opt/models/blaze_face_short_range.tflite")


def test_smoothing_holds_still_through_jitter():
    xs = tracking.smooth([0.5, 0.51, 0.49, 0.5, 0.52, 0.5])
    assert max(xs) - min(xs) < 0.01
    moving = tracking.smooth([0.2, 0.3, 0.5, 0.7, 0.8])
    assert moving == sorted(moving) and moving[-1] > 0.5


def test_crop_expression_is_clamped_to_frame():
    tr = tracking.Track([0, 2, 4], [0.0, 0.5, 1.0], "t")
    expr = tracking.crop_x_expression(tr, 1920, 608)
    assert expr.startswith("if(lt(t,0.00),0,") and "1312" in expr   # 0 at the left edge, 1920-608 at the right


@pytest.mark.skipif(not os.path.exists(MODEL), reason="MediaPipe face model not present (CI downloads it)")
def test_mediapipe_detector_loads_and_runs():
    detect, name = tracking._mediapipe_detector(MODEL)
    assert name == "mediapipe"
    assert detect(np.zeros((720, 1280, 3), dtype=np.uint8)) is None   # no face in a black frame


def test_tracking_failure_falls_back_to_none(tmp_path):
    assert tracking.track_subject(str(tmp_path / "missing.mp4"), 0, 5, MODEL) is None
