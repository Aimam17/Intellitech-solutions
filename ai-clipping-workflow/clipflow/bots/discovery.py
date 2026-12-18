"""Bot 2: discovery & viral intelligence. Rights-gated ingestion, transcription, signal analysis and event detection."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from clipflow.engines import dedupe, highlight_detection
from clipflow.engines.transcription import transcriber_for
from clipflow.shared import budget, gpu
from clipflow.shared import licensing as rights
from clipflow.shared.models import ClipCandidate, ContentRight, Creator, Event, SignalSnapshot, SourceVideo, utcnow
from clipflow.shared.queue import JobContext, PolicyBlocked, job

BOT = "discovery"


def creator_baseline(ctx: JobContext, creator: Creator) -> dict | None:
    """Rolling chat baseline from the last 14 days of per-minute snapshots, if there is enough data."""
    since = utcnow() - timedelta(days=14)
    vals = sorted(v for v in ctx.session.scalars(select(SignalSnapshot.value).where(
        SignalSnapshot.creator_id == creator.id, SignalSnapshot.source == "twitch_chat", SignalSnapshot.at >= since)))
    if len(vals) < 60:
        return creator.baseline or None
    med = vals[len(vals) // 2]
    mad = sorted(abs(v - med) for v in vals)[len(vals) // 2] * 1.4826 or 1.0
    creator.baseline = {"chat_median": med, "chat_mad": mad, "samples": len(vals)}
    return creator.baseline


@job("discovery.analyze_source", BOT, timeout_s=1800)
def analyze_source(ctx: JobContext) -> dict:
    sv = ctx.session.get(SourceVideo, ctx.payload["source_video_id"])
    creator = ctx.session.get(Creator, sv.creator_id)
    right = ctx.session.get(ContentRight, sv.right_id)
    gate = rights.check(right, ai_editing=True)
    if not gate.allowed:
        sv.status = "blocked"
        raise PolicyBlocked("ingestion refused: " + "; ".join(gate.reasons))

    if ctx.settings.transcriber == "faster_whisper" and ctx.settings.gpu_backend != "cpu" and not sv.transcript:
        segments = gpu.await_task(ctx, "transcribe", {"source_key": sv.storage_key})["segments"]
    else:
        segments = transcriber_for(ctx.settings.transcriber).transcribe(ctx.storage.local_path(sv.storage_key), sv.transcript)
    path = ctx.storage.local_path(sv.storage_key)
    sv.transcript = segments
    audio = highlight_detection.audio_levels(path, ctx.settings.ffmpeg_bin)
    events = highlight_detection.detect(segments=segments, duration_s=sv.duration_s or 0, audio=audio,
                                    chat=sv.chat_signal, baseline=creator_baseline(ctx, creator),
                                    tags=sorted(set(sv.tags or []) | set(creator.tags or [])))
    minutes = Decimal(str((sv.duration_s or 0) / 60))
    budget.record_cost(ctx.session, "gpu", minutes * Decimal(str(ctx.settings.processing_cost_per_source_min)),
                       source_video_id=sv.id, step="analysis")

    created = 0
    recent = list(ctx.session.scalars(select(Event).where(Event.creator_id == creator.id,
                                                          Event.created_at >= utcnow() - timedelta(days=2))))
    for de in events:
        dup = next((e for e in recent if dedupe.transcript_similarity(e.transcript_excerpt, de.excerpt) >= 0.6
                    or (e.source_video_id == sv.id and abs(e.start_s - de.start_s) < 5)), None)
        if dup:
            continue
        ev = Event(creator_id=creator.id, source_video_id=sv.id, start_s=de.start_s, end_s=de.end_s,
                   context_start_s=de.context_start_s, context_end_s=de.context_end_s,
                   triggers=[{"t": t.t, "kind": t.kind, "strength": round(t.strength, 3), **t.detail} for t in de.triggers],
                   confidence=de.confidence, transcript_excerpt=de.excerpt, tags=de.tags,
                   detector_version=highlight_detection.DETECTOR_VERSION)
        ctx.session.add(ev)
        ctx.session.flush()
        recent.append(ev)
        cand = ClipCandidate(event_id=ev.id, creator_id=creator.id, right_id=right.id,
                             features={"chat_peak_ratio": de.chat_peak_ratio})
        ctx.session.add(cand)
        ctx.session.flush()
        ctx.dispatch("master.route", {"candidate_id": cand.id}, key=f"route:{cand.id}")
        created += 1
    sv.status = "analyzed"
    ctx.audit("source.analyzed", "source_video", sv.id, events=len(events), candidates=created)
    return {"events": len(events), "candidates": created}
