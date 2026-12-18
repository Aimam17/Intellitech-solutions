"""Bot 1: master orchestrator. Policy gates, scoring and routing, capacity and budget, scheduling, retention.

Bounded autonomy: it may route, prioritize and schedule within configured limits. It never changes code,
deploys, raises spending limits, creates accounts or decides licenses; publishing needs human approval.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from clipflow.bots import campaign as campaign_bot
from clipflow.engines import dedupe, scoring
from clipflow.shared import budget
from clipflow.shared import licensing as rights
from clipflow.shared.models import (
    Account,
    Brand,
    Campaign,
    ClipCandidate,
    ContentRight,
    Creator,
    Event,
    Publication,
    RenderedClip,
    SourceVideo,
    StrategyVersion,
    utcnow,
)
from clipflow.shared.queue import JobContext, PolicyBlocked, Reschedule, job
from clipflow.shared.states import transition

BOT = "master"
KILL_SWITCH = "kill_switch"


def active_strategy(session) -> StrategyVersion:
    sv = session.scalar(select(StrategyVersion).where(StrategyVersion.status == "active").order_by(StrategyVersion.id.desc()))
    if sv:
        return sv
    brands = session.scalars(select(Brand).where(Brand.active.is_(True))).all()
    share = round(1 / len(brands), 3) if brands else 0
    sv = StrategyVersion(allocations={b.slug: share for b in brands}, explore_share=0.2, status="active",
                         rationale={"note": "initial equal split across active brands"}, approved_by="system")
    session.add(sv)
    session.flush()
    return sv


def pick_brand(session, tags: list[str]) -> Brand | None:
    brands = session.scalars(select(Brand).where(Brand.active.is_(True))).all()
    scored = [(len(set(b.tags or []) & set(tags)), b) for b in brands]
    scored = [x for x in scored if x[0] > 0]
    return max(scored, key=lambda x: x[0])[1] if scored else None


def _queued_today(session, brand_id: str, lane: str | None = None) -> int:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    stmt = select(func.count()).select_from(ClipCandidate).where(
        ClipCandidate.brand_id == brand_id, ClipCandidate.updated_at >= start,
        ClipCandidate.state.not_in(["discovered", "rights_verified", "scored", "deferred", "blocked"]))
    if lane:
        stmt = stmt.where(ClipCandidate.lane == lane)
    return session.scalar(stmt) or 0


@job("master.route", BOT)
def route(ctx: JobContext) -> dict:
    s = ctx.session
    cand = s.get(ClipCandidate, ctx.payload["candidate_id"])
    if cand.state != "discovered":
        return {"state": cand.state, "skipped": True}
    ev = s.get(Event, cand.event_id)
    creator = s.get(Creator, cand.creator_id)
    right = s.get(ContentRight, cand.right_id)

    gate = rights.check(right, ai_editing=True)
    if not gate.allowed:
        transition(s, cand, "blocked", ctx.actor, "; ".join(gate.reasons))
        return {"state": "blocked", "reasons": gate.reasons}
    transition(s, cand, "rights_verified", ctx.actor)

    # First pass on every event (local model or rule screen); review model only for the hard cases.
    kw = dict(creator=creator.name, excerpt=ev.transcript_excerpt, triggers=[t["kind"] for t in ev.triggers], tags=ev.tags)
    a = ctx.llm.first_pass(**kw)

    duration = ev.end_s - ev.context_start_s
    camp, contribution = campaign_bot.best_campaign(s, cand, right, ev.tags, duration, ctx.settings)
    cand.campaign_id = camp.id if camp else None
    cand.expected_contribution = contribution

    sc, feats = _score(ctx, cand, ev, a, camp, contribution)
    reason = ctx.llm.needs_review(a, sc.score)
    if reason:
        a = ctx.llm.escalate(a, **kw)
        ctx.audit("candidate.escalated", "candidate", cand.id, reason=reason, prelim_score=sc.score,
                  reviewed_by=a.reviewed_by)
        sc, feats = _score(ctx, cand, ev, a, camp, contribution)
    cand.assessment = a.as_dict()
    cand.model_version = a.model if not a.reviewed_by else f"{a.model} + {a.reviewed_by}"
    cand.features = {**(cand.features or {}), **feats}
    cand.missing_features, cand.score, cand.score_breakdown, cand.priority = sc.missing, sc.score, sc.breakdown, sc.priority
    transition(s, cand, "scored", ctx.actor)
    ctx.audit("candidate.scored", "candidate", cand.id, score=sc.score, priority=sc.priority, missing=sc.missing,
              coverage=sc.coverage, campaign_id=cand.campaign_id, contribution=str(contribution), scorer=scoring.SCORER_VERSION)

    # Near-duplicates of an existing candidate are not produced twice.
    for other in s.scalars(select(ClipCandidate).where(ClipCandidate.creator_id == cand.creator_id, ClipCandidate.id != cand.id,
                                                       ClipCandidate.state.not_in(["blocked", "deferred"]))):
        oev = s.get(Event, other.event_id)
        if dedupe.transcript_similarity(oev.transcript_excerpt, ev.transcript_excerpt) >= 0.6:
            cand.dedupe_of = other.id
            transition(s, cand, "deferred", ctx.actor, f"near-duplicate of {other.id}")
            return {"state": "deferred", "reason": "duplicate"}

    if a.sensitive:
        ctx.review_task("sensitive_content", f"Review before production: {creator.name} ({', '.join(a.sensitive)})",
                        "candidate", cand.id, flags=a.sensitive, excerpt=ev.transcript_excerpt[:600])
        transition(s, cand, "deferred", ctx.actor, "sensitive content: editorial review required")
        return {"state": "deferred", "reason": "sensitive"}

    if sc.priority == "defer":
        transition(s, cand, "deferred", ctx.actor, f"score {sc.score} below review threshold")
        return {"state": "deferred", "score": sc.score}

    brand = pick_brand(s, sorted(set(ev.tags) | set(creator.tags or [])))
    if brand is None:
        transition(s, cand, "deferred", ctx.actor, "no active brand covers this content")
        return {"state": "deferred", "reason": "no brand"}
    cand.brand_id = brand.id
    strat = active_strategy(s)
    cand.strategy_version = strat.id
    quota = max(1, round(strat.allocations.get(brand.slug, 0) * ctx.settings.daily_clip_capacity))
    explore_quota = max(1, round(quota * strat.explore_share))
    published_before = s.scalar(select(func.count()).select_from(ClipCandidate).where(
        ClipCandidate.creator_id == creator.id, ClipCandidate.state.in_(["published", "monitored"]))) or 0
    cand.lane = "proven" if published_before >= 5 else "explore"
    if _queued_today(s, brand.id) >= quota or (cand.lane == "explore" and _queued_today(s, brand.id, "explore") >= explore_quota):
        transition(s, cand, "deferred", ctx.actor, f"daily capacity reached for {brand.slug} ({cand.lane})")
        return {"state": "deferred", "reason": "capacity"}

    if ctx.llm.review is not None and not a.reviewed_by:  # titles for produced clips come from the review model
        cand.assessment = {**cand.assessment, "title": ctx.llm.title(a, creator=creator.name, excerpt=ev.transcript_excerpt)}
    transition(s, cand, "queued", ctx.actor)
    ctx.dispatch("production.render", {"candidate_id": cand.id}, key=f"render:{cand.id}:1",
                 priority=2 if sc.priority == "high" else 4)
    return {"state": "queued", "score": sc.score, "priority": sc.priority, "brand": brand.slug, "lane": cand.lane}


def _score(ctx: JobContext, cand: ClipCandidate, ev: Event, a, camp, contribution):
    chat_z = max((t.get("z", 0) for t in ev.triggers if t["kind"] == "chat_spike"), default=None)
    similar = ctx.session.scalar(select(func.count()).select_from(ClipCandidate).where(
        ClipCandidate.creator_id == cand.creator_id, ClipCandidate.id != cand.id,
        ClipCandidate.created_at >= utcnow() - timedelta(hours=6)))
    feats = scoring.build_features(
        chat_z=chat_z, emotion=a.emotion, hook=a.hook_quality, stands_alone=a.stands_alone, confidence=ev.confidence,
        contribution=contribution if camp else None,
        contribution_target=Decimal(str(ctx.settings.contribution_target_usd)),
        similar_candidates=similar, outperformance_ratio=(cand.features or {}).get("chat_peak_ratio"),
        niche_percentile=None, age_hours=(utcnow() - ev.created_at).total_seconds() / 3600)
    return scoring.score(feats, ctx.settings.score_high, ctx.settings.score_review), feats


def destination_reasons(s, clip: RenderedClip, cand: ClipCandidate, acct: Account, brand: Brand, tags: list[str],
                        global_kill: bool) -> list[str]:
    reasons = []
    if global_kill:
        reasons.append("global kill switch is on")
    if acct.kill_switch:
        reasons.append("account kill switch is on")
    if not acct.authorized:
        reasons.append("account publishing access not verified")
    gate = rights.check(s.get(ContentRight, cand.right_id), platform=acct.platform, commercial=brand.monetized,
                        campaign=bool(cand.campaign_id), tags=tags)
    reasons += gate.reasons
    max_s = (acct.format_rules or {}).get("max_seconds")
    if max_s and clip.duration_s > max_s + 0.5:
        reasons.append(f"longer than {acct.platform} limit {max_s}s")
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    count = s.scalar(select(func.count()).select_from(Publication).where(
        Publication.account_id == acct.id, Publication.created_at >= today)) or 0
    if count >= acct.daily_limit:
        reasons.append(f"daily limit {acct.daily_limit} reached for {acct.handle}")
    # never post the same (or a near-identical) asset to two accounts on one platform
    for p in s.scalars(select(Publication).join(Account, Account.id == Publication.account_id).where(
            Account.platform == acct.platform, Publication.state.not_in(["failed", "cancelled"]))):
        other = s.get(RenderedClip, p.clip_id)
        if p.asset_sha256 == clip.sha256 or (other.phash and clip.phash and other.id != clip.id
                                             and dedupe.phash_distance(other.phash, clip.phash) <= 6
                                             and other.candidate_id == clip.candidate_id):
            reasons.append(f"already scheduled on {acct.platform}")
            break
    return reasons


@job("master.schedule", BOT)
def schedule(ctx: JobContext) -> dict:
    s = ctx.session
    clip = s.get(RenderedClip, ctx.payload["clip_id"])
    cand = s.get(ClipCandidate, clip.candidate_id)
    if clip.status != "approved" or cand.state != "human_approved":
        raise PolicyBlocked("only human-approved clips can be scheduled")
    if ctx.flag(KILL_SWITCH):
        raise Reschedule(3600, "kill switch on; holding scheduling")
    brand = s.get(Brand, cand.brand_id)
    tags = s.get(Event, cand.event_id).tags
    global_kill = False
    camp = s.get(Campaign, cand.campaign_id) if cand.campaign_id else None
    planned, skipped = [], {}
    slot = utcnow() + timedelta(minutes=2)
    for acct in s.scalars(select(Account).where(Account.brand_id == brand.id).order_by(Account.platform)):
        reasons = destination_reasons(s, clip, cand, acct, brand, tags, global_kill)
        camp_id = None
        if camp:
            creasons = campaign_bot.eligibility(camp, s.get(ContentRight, cand.right_id), platform=acct.platform,
                                                duration_s=clip.duration_s, tags=tags)
            camp_id = camp.id if not creasons else None
        if reasons:
            skipped[f"{acct.platform}:{acct.handle}"] = reasons
            continue
        pub = Publication(clip_id=clip.id, account_id=acct.id, campaign_id=camp_id, state="scheduled",
                          asset_sha256=clip.sha256, scheduled_for=slot, idempotency_key=f"pub:{clip.id}:{acct.id}")
        s.add(pub)
        s.flush()
        delay = max(0.0, (slot - utcnow()).total_seconds())
        ctx.dispatch("publishing.publish", {"publication_id": pub.id}, key=f"publish:{pub.id}", delay_s=delay)
        planned.append({"account": acct.handle, "platform": acct.platform, "campaign": bool(camp_id)})
        slot += timedelta(minutes=15)
    if not planned:
        ctx.review_task("no_destination", f"Approved clip '{clip.title}' has no eligible destination", "clip", clip.id,
                        reasons=skipped)
        return {"planned": [], "skipped": skipped}
    transition(s, cand, "scheduled", ctx.actor)
    ctx.audit("clip.scheduled", "clip", clip.id, planned=planned, skipped=skipped)
    return {"planned": planned, "skipped": skipped}


@job("master.budget_check", BOT)
def budget_check(ctx: JobContext) -> dict:
    return budget.enforce(ctx.session)


@job("master.retention", BOT)
def retention(ctx: JobContext) -> dict:
    """Raw footage 3-7 days, intermediates 24-48 hours, outputs 30-90 days. Audit records are kept."""
    s, st, now = ctx.session, ctx.storage, utcnow()
    removed = {"raw": 0, "work": 0, "out": 0}
    for sv in s.scalars(select(SourceVideo).where(SourceVideo.status != "expired")):
        if sv.created_at < now - timedelta(days=ctx.settings.retain_raw_days):
            st.delete(sv.storage_key)
            sv.status = "expired"
            removed["raw"] += 1
    for prefix, days in (("work/", ctx.settings.retain_intermediate_days), ("out/", ctx.settings.retain_output_days)):
        for key, mtime in st.list(prefix):
            if mtime < now - timedelta(days=days):
                st.delete(key)
                removed[prefix.rstrip("/")] += 1
    ctx.audit("retention.run", **removed)
    return removed


@job("master.gpu_autoscale", BOT)
def gpu_autoscale(ctx: JobContext) -> dict:
    """Start the RunPod GPU pod when GPU work is waiting; stop it after it has been idle. Never leave a GPU on."""
    from clipflow.integrations.runpod import RunPodClient
    from clipflow.shared import gpu
    from clipflow.shared.models import GpuSession

    st = ctx.settings
    if st.gpu_backend != "runpod":
        return {"skipped": f"gpu_backend={st.gpu_backend}"}
    if not (st.runpod_api_key and st.runpod_pod_id):
        raise PolicyBlocked("CLIPFLOW_RUNPOD_API_KEY and CLIPFLOW_RUNPOD_POD_ID are required for gpu_backend=runpod")
    rp = RunPodClient(st.runpod_api_key, st.runpod_api_url)
    pod = rp.get_pod(st.runpod_pod_id)
    status = pod.get("status")
    waiting = gpu.outstanding(ctx.session)
    session = ctx.session.scalar(select(GpuSession).where(GpuSession.stopped_at.is_(None)).order_by(GpuSession.id.desc()))
    now = utcnow()

    if waiting and status in ("EXITED", "ERROR", "TERMINATED", None):
        if budget.paused(ctx.session):
            ctx.review_task("gpu_blocked", f"{waiting} GPU task(s) waiting but the monthly budget is exhausted")
            return {"action": "none", "reason": "budget exhausted", "waiting": waiting}
        if status == "TERMINATED":
            raise PolicyBlocked("RunPod pod is terminated; create a new pod and update CLIPFLOW_RUNPOD_POD_ID")
        rp.action(st.runpod_pod_id, "start", stop_at=now + timedelta(minutes=st.runpod_max_session_minutes))
        if session is None:
            ctx.session.add(GpuSession(pod_id=st.runpod_pod_id, started_at=now,
                                       hourly_usd=Decimal(str(pod.get("cost") or 0))))
        ctx.audit("gpu.pod_started", "pod", st.runpod_pod_id, waiting=waiting)
        return {"action": "start", "waiting": waiting}

    if status == "RUNNING" and not waiting:
        last = gpu.last_activity(ctx.session) or (session.started_at if session else now)
        if now - last >= timedelta(minutes=st.runpod_idle_minutes):
            rp.action(st.runpod_pod_id, "stop")
            _close_session(ctx, session, now)
            ctx.audit("gpu.pod_stopped", "pod", st.runpod_pod_id, idle_minutes=round((now - last).total_seconds() / 60, 1))
            return {"action": "stop"}
    if status in ("EXITED", "ERROR") and session is not None:  # stopped by its stopAt safety net or by hand
        _close_session(ctx, session, now)
    return {"action": "none", "status": status, "waiting": waiting}


def _close_session(ctx: JobContext, session, now) -> None:
    if session is None:
        return
    session.stopped_at = now
    hours = Decimal(str((now - session.started_at).total_seconds() / 3600))
    session.cost_usd = (hours * (session.hourly_usd or Decimal("0"))).quantize(Decimal("0.0001"))
    budget.record_cost(ctx.session, "gpu", session.cost_usd, pod_id=session.pod_id, hours=str(hours.quantize(Decimal("0.01"))))
