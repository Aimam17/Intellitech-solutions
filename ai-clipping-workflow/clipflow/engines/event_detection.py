"""Low-cost event detection (proposal section 04).

Cheap detectors run on every authorized window: audio level spikes, chat velocity against the creator's
baseline, Twitch clip creation, and transcript cues (laughter, exclamations, a new speaker, named events).
Adjacent triggers merge into one event with a source timestamp, confidence and enough context before
and after the moment to avoid misleading edits. Only events go on to the more expensive model review.
"""

from __future__ import annotations

import re
import statistics
import subprocess
from dataclasses import dataclass, field

DETECTOR_VERSION = "rules-1.0"

_LAUGH = re.compile(r"\[(laugh|laughter|laughs)\]|\b(ha){2,}\b|\blmao\b|\blol\b", re.I)
_EXCLAIM = re.compile(r"\b(no way|oh my god|what the|let'?s go+|bro what|are you serious|i can'?t believe|"
                      r"he did it|she did it|it'?s over)\b", re.I)
_NAMED = {
    "gta": re.compile(r"\bgta\b|grand theft auto|vice city|leonida", re.I),
    "giveaway": re.compile(r"\bgiveaway\b", re.I),
    "guest": re.compile(r"\b(surprise guest|look who|special guest|pulled up)\b", re.I),
    "announcement": re.compile(r"\b(announce|announcement|breaking|just dropped)\b", re.I),
}


@dataclass
class Trigger:
    t: float
    kind: str
    strength: float  # 0..1
    detail: dict = field(default_factory=dict)


@dataclass
class DetectedEvent:
    start_s: float
    end_s: float
    context_start_s: float
    context_end_s: float
    triggers: list[Trigger]
    confidence: float
    tags: list[str]
    excerpt: str
    chat_peak_ratio: float | None = None


# ------------------------------------------------------------------ detectors
def audio_levels(path: str, ffmpeg: str = "ffmpeg", window_s: float = 0.5) -> list[tuple[float, float]]:
    """RMS level (dBFS) per window, via FFmpeg astats. Runs only on authorized media."""
    sr = 16000
    n = int(sr * window_s)
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-i", path, "-vn", "-af",
           f"aresample={sr},asetnsamples=n={n}:p=0,astats=metadata=1:reset=1,"
           "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-", "-f", "null", "-"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    levels, t = [], None
    for line in out.stdout.splitlines():
        m = re.search(r"pts_time:([\d.]+)", line)
        if m:
            t = float(m.group(1))
            continue
        m = re.search(r"RMS_level=(-?[\d.]+|-inf)", line)
        if m and t is not None:
            v = float(m.group(1)) if m.group(1) != "-inf" else -120.0
            levels.append((t, v))
    return levels


def audio_spikes(levels: list[tuple[float, float]], jump_db: float = 9.0, floor_db: float = -32.0) -> list[Trigger]:
    if len(levels) < 4:
        return []
    med = statistics.median(v for _, v in levels)
    out = []
    for t, v in levels:
        if v > floor_db and v - med >= jump_db:
            out.append(Trigger(t, "audio_spike", min(1.0, (v - med) / 24), {"db": round(v, 1), "median_db": round(med, 1)}))
    return out


def _robust_baseline(values: list[float]) -> tuple[float, float]:
    med = statistics.median(values)
    mad = statistics.median(abs(v - med) for v in values) or 1.0
    return med, mad * 1.4826


def chat_spikes(series: list[dict], baseline: dict | None = None, z_min: float = 3.0) -> tuple[list[Trigger], float | None]:
    """series: [{t, messages, clips?}] per interval. Baseline is the creator's rolling median/MAD if known."""
    if not series:
        return [], None
    rates = [float(p.get("messages", 0)) for p in series]
    if baseline and baseline.get("chat_median") is not None:
        med, sd = float(baseline["chat_median"]), float(baseline.get("chat_mad") or 1.0)
    else:
        med, sd = _robust_baseline(rates)
    trig, peak = [], None
    for p, r in zip(series, rates, strict=True):
        z = (r - med) / sd if sd else 0.0
        ratio = r / med if med else None
        if ratio is not None:
            peak = max(peak or 0.0, ratio)
        if z >= z_min:
            trig.append(Trigger(float(p["t"]), "chat_spike", min(1.0, z / 10), {"z": round(z, 1), "rate": r}))
        if p.get("clips", 0) >= 2:  # several viewers clipped the same moment
            trig.append(Trigger(float(p["t"]), "viewer_clips", min(1.0, p["clips"] / 6), {"clips": p["clips"]}))
    return trig, peak


def transcript_cues(segments: list[dict]) -> list[Trigger]:
    out, last_speaker = [], None
    for seg in segments:
        text, t = seg.get("text", ""), float(seg["start"])
        if _LAUGH.search(text):
            out.append(Trigger(t, "laughter", 0.6))
        if _EXCLAIM.search(text):
            out.append(Trigger(t, "reaction", 0.5, {"phrase": _EXCLAIM.search(text).group(0)}))
        for name, rx in _NAMED.items():
            if rx.search(text):
                out.append(Trigger(t, f"named:{name}", 0.4))
        spk = seg.get("speaker")
        if spk and last_speaker and spk != last_speaker and seg.get("new_speaker", False):
            out.append(Trigger(t, "new_speaker", 0.5, {"speaker": spk}))
        last_speaker = spk or last_speaker
    return out


# ------------------------------------------------------------------ merge
def merge(triggers: list[Trigger], segments: list[dict], duration_s: float, *, gap_s: float = 8.0,
          pre_s: float = 12.0, post_s: float = 6.0, min_conf: float = 0.45, base_tags: list[str] | None = None,
          chat_peak: float | None = None) -> list[DetectedEvent]:
    triggers = sorted(triggers, key=lambda tr: tr.t)
    groups: list[list[Trigger]] = []
    for tr in triggers:
        if groups and tr.t - groups[-1][-1].t <= gap_s:
            groups[-1].append(tr)
        else:
            groups.append([tr])
    events = []
    for g in groups:
        miss = 1.0
        for tr in g:
            miss *= 1 - tr.strength
        kinds = {tr.kind.split(":")[0] for tr in g}
        conf = 1 - miss
        conf = min(1.0, conf + 0.1 * (len(kinds) - 1))  # independent detectors agreeing
        if conf < min_conf:
            continue
        start = max(0.0, g[0].t - 2)
        end = min(duration_s, g[-1].t + 4)
        c_start, c_end = max(0.0, start - pre_s), min(duration_s, end + post_s)
        excerpt = " ".join(s["text"].strip() for s in segments if s["end"] > c_start and s["start"] < c_end)
        tags = sorted(set(base_tags or []) | {tr.kind.split(":")[1] for tr in g if tr.kind.startswith("named:")})
        events.append(DetectedEvent(start, end, c_start, c_end, g, round(conf, 3), tags, excerpt[:4000], chat_peak))
    return events


def detect(*, segments: list[dict], duration_s: float, audio: list[tuple[float, float]] | None = None,
           chat: list[dict] | None = None, baseline: dict | None = None, tags: list[str] | None = None) -> list[DetectedEvent]:
    trig = transcript_cues(segments)
    if audio:
        trig += audio_spikes(audio)
    peak = None
    if chat:
        ct, peak = chat_spikes(chat, baseline)
        trig += ct
    return merge(trig, segments, duration_s, base_tags=tags, chat_peak=peak)
