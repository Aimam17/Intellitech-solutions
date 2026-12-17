"""Replaceable highlight engine (proposal section 07) and the benchmark gate used to choose one.

The built-in engine wraps ``event_detection``. Other engines (OpenShorts, Chopify, AutoClip or a commercial
baseline) plug in behind ``HighlightEngine``. No engine is adopted until ``benchmark`` says so on 20
authorized, labeled sources.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from clipflow.engines import event_detection


@dataclass
class Interval:
    start: float
    end: float
    confidence: float = 1.0


class HighlightEngine(ABC):
    name = "base"

    @abstractmethod
    def propose(self, media_path: str, segments: list[dict], duration_s: float, chat: list[dict] | None = None,
                audio: list | None = None) -> list[Interval]: ...


class BuiltinEngine(HighlightEngine):
    name = "builtin-" + event_detection.DETECTOR_VERSION

    def propose(self, media_path, segments, duration_s, chat=None, audio=None):
        evs = event_detection.detect(segments=segments, duration_s=duration_s, audio=audio, chat=chat)
        return [Interval(e.context_start_s, e.end_s, e.confidence) for e in evs]


class HttpEngine(HighlightEngine):
    """Adapter for a self-hosted engine with an HTTP API (e.g. OpenShorts). The request/response mapping must be
    confirmed against the engine's current API during the benchmark; this is the integration seam, not a
    tested client."""

    name = "http"

    def __init__(self, base_url: str, path: str = "/api/highlights"):
        self.base_url, self.path = base_url.rstrip("/"), path

    def propose(self, media_path, segments, duration_s, chat=None, audio=None):
        import httpx

        with open(media_path, "rb") as fh:
            r = httpx.post(self.base_url + self.path, files={"file": fh}, timeout=600)
        r.raise_for_status()
        return [Interval(float(h["start"]), float(h["end"]), float(h.get("score", 1))) for h in r.json().get("highlights", [])]


def iou(a: Interval, b: Interval) -> float:
    inter = max(0.0, min(a.end, b.end) - max(a.start, b.start))
    union = max(a.end, b.end) - min(a.start, b.start)
    return inter / union if union else 0.0


def benchmark(proposed: list[Interval], reference: list[Interval], iou_min: float = 0.3) -> dict:
    """Precision / recall of proposed highlights against human-labeled reference highlights."""
    matched_ref, tp = set(), 0
    for p in proposed:
        best = max(range(len(reference)), key=lambda i: iou(p, reference[i]), default=None)
        if best is not None and best not in matched_ref and iou(p, reference[best]) >= iou_min:
            matched_ref.add(best)
            tp += 1
    precision = tp / len(proposed) if proposed else 0.0
    recall = tp / len(reference) if reference else 0.0
    return {"proposed": len(proposed), "reference": len(reference), "true_positives": tp,
            "precision": round(precision, 3), "recall": round(recall, 3)}
