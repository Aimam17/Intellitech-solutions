"""Bot 4: production. Editorial template, render, QC, then the human review queue."""

from __future__ import annotations

import tempfile
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from clipflow.engines import dedupe, rendering
from clipflow.shared import budget, rights
from clipflow.shared.models import (
    Account,
    Campaign,
    ClipCandidate,
    ContentRight,
    Creator,
    Event,
    QCReview,
    RenderedClip,
    SourceVideo,
)
from clipflow.shared.queue import JobContext, PermanentError, PolicyBlocked, job
from clipflow.shared.states import transition

BOT = "production"

# Editorial templates (proposal section 07)
TEMPLATES = {
    "irl": {"layout": "crop", "note": "reaction plus the setup that explains it"},
    "podcast": {"layout": "fit", "note": "verified quote with explanatory framing"},
    "gta": {"layout": "fit", "note": "event setup, gameplay context and original analysis"},
}


def template_for(tags: list[str]) -> str:
    t = {x.lower() for x in tags}
    if t & {"gta", "gta6", "gta5"}:
        return "gta"
    if t & {"podcast", "interview", "celebrity"}:
        return "podcast"
    return "irl"


def destination_max_seconds(session, brand_id: str) -> float:
    limits = [(a.format_rules or {}).get("max_seconds") for a in session.scalars(select(Account).where(Account.brand_id == brand_id))]
    limits = [x for x in limits if x]
    return float(min(limits)) if limits else 60.0


@job("production.render", BOT, timeout_s=1800)
def render(ctx: JobContext) -> dict:
    s = ctx.session
    cand = s.get(ClipCandidate, ctx.payload["candidate_id"])
    if cand.state not in ("queued", "rejected", "processing"):
        return {"skipped": cand.state}
    ev = s.get(Event, cand.event_id)
    sv = s.get(SourceVideo, ev.source_video_id)
    creator = s.get(Creator, cand.creator_id)
    gate = rights.check(s.get(ContentRight, cand.right_id), ai_editing=True)
    if not gate.allowed:
        transition(s, cand, "blocked", ctx.actor, "; ".join(gate.reasons))
        raise PolicyBlocked("render refused: " + "; ".join(gate.reasons))
    if sv.status == "expired":
        raise PermanentError("source footage has expired under retention policy")
    transition(s, cand, "processing", ctx.actor)

    tpl = template_for(ev.tags + (creator.tags or []))
    camp = s.get(Campaign, cand.campaign_id) if cand.campaign_id else None
    brief = (camp.brief or {}) if camp else {}
    max_s = min(destination_max_seconds(s, cand.brand_id), float(brief.get("max_s") or 1e9))
    start = ev.context_start_s
    end = min(ev.context_end_s, start + max_s)
    if end < ev.end_s:  # keep the moment itself; trim lead-in instead
        start = max(0.0, ev.end_s - max_s)
        end = ev.end_s
    if brief.get("min_s") and end - start < brief["min_s"]:
        end = min(sv.duration_s or end, start + brief["min_s"])

    version = (s.scalar(select(RenderedClip.version).where(RenderedClip.candidate_id == cand.id)
                        .order_by(RenderedClip.version.desc())) or 0) + 1
    layout = ctx.payload.get("layout") or TEMPLATES[tpl]["layout"]
    title = (cand.assessment or {}).get("title") or f"{creator.name} live moment"
    src_path = ctx.storage.local_path(sv.storage_key)
    with tempfile.TemporaryDirectory() as tmp:
        out = str(Path(tmp) / f"{cand.id}_v{version}.mp4")
        info = rendering.render(src_path, out, start, end, segments=sv.transcript or [], title=title, layout=layout,
                                font=ctx.settings.caption_font, ffmpeg=ctx.settings.ffmpeg_bin, ffprobe=ctx.settings.ffprobe_bin,
                                work_dir=tmp)
        qc = rendering.quality_check(out, end - start, info["captions"], max_s=max_s, min_s=brief.get("min_s"),
                                     ffmpeg=ctx.settings.ffmpeg_bin, ffprobe=ctx.settings.ffprobe_bin)
        from clipflow.integrations.storage import sha256_file

        digest = sha256_file(out)
        phash = dedupe.phash_png(rendering.keyframe_png(out, min(2.0, (end - start) / 2), ctx.settings.ffmpeg_bin))
        key = f"out/{cand.brand_id}/{cand.id}_v{version}.mp4"
        ctx.storage.put_file(key, out)
        ctx.storage.put_file(f"work/{cand.id}_v{version}.ass", info["ass"])
    budget.record_cost(s, "gpu", Decimal(str(ctx.settings.render_cost_per_output_min)) * Decimal(str((end - start) / 60)),
                       candidate_id=cand.id, step="render")

    desc_lines = [ev.transcript_excerpt[:300] + ("..." if len(ev.transcript_excerpt) > 300 else ""),
                  f"Clip from {creator.name}, used with permission."]
    if (cand.assessment or {}).get("context_note"):
        desc_lines.insert(0, cand.assessment["context_note"])
    disclosure = camp.disclosure_text if camp and camp.disclosure_text else None
    if disclosure:
        desc_lines.insert(0, disclosure)
    clip = RenderedClip(candidate_id=cand.id, version=version, template=tpl, source_intervals=[[start, end]],
                        storage_key=key, sha256=digest, phash=phash, duration_s=qc["duration_s"], width=qc["width"],
                        height=qc["height"], title=title, description="\n\n".join(desc_lines),
                        hashtags=list(brief.get("hashtags", [])), disclosure=disclosure, qc={**qc, "render": {
                            k: v for k, v in info.items() if k != "ass"}}, status="awaiting_review" if qc["passed"] else "qc")
    s.add(clip)
    s.flush()
    transition(s, cand, "quality_check", ctx.actor)
    if not qc["passed"]:
        if layout == "crop" and version == 1:
            ctx.dispatch("production.render", {"candidate_id": cand.id, "layout": "fit"}, key=f"render:{cand.id}:fit")
            transition(s, cand, "processing", ctx.actor, "QC failed; re-rendering with fit layout")
        else:
            ctx.review_task("qc_failed", f"QC failed for {creator.name} clip: {'; '.join(qc['failures'])}", "clip", clip.id)
    ctx.audit("clip.rendered", "clip", clip.id, qc_passed=qc["passed"], template=tpl, version=version)
    return {"clip_id": clip.id, "qc": qc}


REQUIRED_CHECKS = ("context_ok", "quote_verified", "rights_ok")


def review(session, clip: RenderedClip, *, reviewer: str, approve: bool, checks: dict, notes: str | None = None,
           review_seconds: int | None = None) -> QCReview:
    """Human sign-off on editorial context and destination eligibility (pilot rule)."""
    from clipflow.shared import audit
    from clipflow.shared.queue import dispatch

    cand = session.get(ClipCandidate, clip.candidate_id)
    if clip.status != "awaiting_review":
        raise ValueError(f"clip is {clip.status}, not awaiting review")
    if approve and not all(checks.get(c) for c in REQUIRED_CHECKS):
        raise ValueError(f"approval requires confirming: {', '.join(REQUIRED_CHECKS)}")
    r = QCReview(clip_id=clip.id, reviewer=reviewer, decision="approve" if approve else "reject", checks=checks,
                 notes=notes, review_seconds=review_seconds)
    session.add(r)
    if approve:
        clip.status = "approved"
        transition(session, cand, "human_approved", f"user:{reviewer}")
        dispatch(session, "master.schedule", {"clip_id": clip.id}, key=f"schedule:{clip.id}")
    else:
        clip.status = "rejected"
        transition(session, cand, "rejected", f"user:{reviewer}", notes)
    if review_seconds:  # review labour is tracked separately from the technology budget
        budget.record_cost(session, "review", Decimal(review_seconds) / Decimal(3600) * Decimal(30), candidate_id=cand.id)
    audit.record(session, f"user:{reviewer}", "clip.reviewed", "clip", clip.id, decision=r.decision, checks=checks)
    return r
