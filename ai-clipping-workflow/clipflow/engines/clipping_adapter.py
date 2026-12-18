"""Replaceable highlight engine (proposal section 07) and the benchmark gate used to choose one.

The built-in engine wraps ``highlight_detection``. Other engines (OpenShorts, Chopify, AutoClip or a commercial
baseline) plug in behind ``HighlightEngine``. No engine is adopted until ``benchmark`` says so on 20
authorized, labeled sources.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from clipflow.engines import highlight_detection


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
    name = "builtin-" + highlight_detection.DETECTOR_VERSION

    def propose(self, media_path, segments, duration_s, chat=None, audio=None):
        evs = highlight_detection.detect(segments=segments, duration_s=duration_s, audio=audio, chat=chat)
        return [Interval(e.context_start_s, e.end_s, e.confidence) for e in evs]


class OpenShortsEngine(HighlightEngine):
    """Self-hosted OpenShorts (github.com/mutonby/openshorts, MIT core) as a benchmark or replacement engine.

    Uses its documented agent flow: POST /api/uploads to reserve a slot, PUT the raw video to the returned
    upload_url, POST /api/process with the upload_id, then poll GET /api/status/{job_id} until it completes and
    read result.clips[*].start/end. Only authorized footage is ever sent; ``acknowledged`` is OpenShorts' own
    rights acknowledgement. Its moment picker needs a Gemini key (X-Gemini-Key) or an OpenAI-compatible local
    server (LLM_BASE_URL, e.g. Ollama) configured on the OpenShorts side.
    """

    name = "openshorts"

    def __init__(self, base_url: str, *, api_key: str | None = None, gemini_key: str | None = None,
                 min_s: int = 15, max_s: int = 60, poll_s: float = 5.0, timeout_s: float = 3600, http=None):
        import httpx

        self.base = base_url.rstrip("/")
        self.http = http or httpx.Client(timeout=httpx.Timeout(60, read=600))
        self.headers = {}
        if api_key:
            self.headers["Authorization"] = f"Bearer {api_key}"
        if gemini_key:
            self.headers["X-Gemini-Key"] = gemini_key
        self.min_s, self.max_s, self.poll_s, self.timeout_s = min_s, max_s, poll_s, timeout_s

    def propose(self, media_path, segments, duration_s, chat=None, audio=None):
        import time
        from pathlib import Path

        slot = self.http.post(f"{self.base}/api/uploads", json={"filename": Path(media_path).name}, headers=self.headers)
        slot.raise_for_status()
        slot = slot.json()
        with open(media_path, "rb") as fh:
            self.http.put(slot["upload_url"], content=fh.read(), headers=self.headers).raise_for_status()
        job = self.http.post(f"{self.base}/api/process", headers=self.headers, json={
            "upload_id": slot["upload_id"], "acknowledged": True, "clip_min_seconds": self.min_s,
            "clip_max_seconds": self.max_s, "auto_hook": False})
        job.raise_for_status()
        job_id = job.json()["job_id"]
        waited = 0.0
        while True:
            st = self.http.get(f"{self.base}/api/status/{job_id}", headers=self.headers)
            st.raise_for_status()
            st = st.json()
            if st["status"] in ("completed", "done"):
                break
            if st["status"] in ("failed", "error", "cancelled"):
                raise RuntimeError(f"OpenShorts job {job_id} {st['status']}: {(st.get('logs') or [''])[-1]}")
            if waited >= self.timeout_s:
                raise TimeoutError(f"OpenShorts job {job_id} still {st['status']} after {waited:.0f}s")
            time.sleep(self.poll_s)
            waited += self.poll_s
        clips = ((st.get("result") or {}).get("clips")) or []
        out = []
        for i, c in enumerate(clips):
            start, end = c.get("start", c.get("start_time")), c.get("end", c.get("end_time"))
            if start is None or end is None:
                continue
            out.append(Interval(float(start), float(end), confidence=1.0 - i / max(len(clips), 1)))  # ranked best-first
        return out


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
