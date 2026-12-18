"""Bot 6: analytics & learning. Snapshots at 1h / 6h / 24h / 72h / 7d, the daily report, and a strategy
proposal the master applies within bounds (major changes wait for a person)."""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from clipflow.integrations.publishers import publisher_for
from clipflow.shared import budget
from clipflow.shared.models import (
    Account,
    Brand,
    ClipCandidate,
    Creator,
    OperationalCost,
    PerformanceMetric,
    Publication,
    QCReview,
    RenderedClip,
    StrategyVersion,
    Submission,
    utcnow,
)
from clipflow.shared.queue import JobContext, job

BOT = "analytics"
BUCKETS = {"1h": timedelta(hours=1), "6h": timedelta(hours=6), "24h": timedelta(hours=24),
           "72h": timedelta(hours=72), "7d": timedelta(days=7)}
MAX_DAILY_SHIFT = 0.10  # the master may move at most 10 points of allocation per brand per day


@job("analytics.collect_due", BOT, essential=False)
def collect_due(ctx: JobContext) -> dict:
    s, now, taken = ctx.session, utcnow(), 0
    for pub in s.scalars(select(Publication).where(Publication.state.in_(["verified", "monitoring"]))):
        acct = s.get(Account, pub.account_id)
        publisher = publisher_for(acct.platform, acct.id, ctx.settings) if acct.publish_mode == "api" else None
        if publisher is None or not pub.published_at:
            continue  # manual platforms: metrics entered by a person
        have = set(s.scalars(select(PerformanceMetric.age_bucket).where(PerformanceMetric.publication_id == pub.id)))
        due = [b for b, age in BUCKETS.items() if b not in have and now - pub.published_at >= age]
        if not due:
            continue
        m = publisher.metrics(pub.platform_id)
        for b in due[-1:]:  # only the newest due bucket reflects the metric's real age
            s.add(PerformanceMetric(publication_id=pub.id, age_bucket=b, views=m.get("views"), likes=m.get("likes"),
                                    comments=m.get("comments"), shares=m.get("shares"), source="api"))
            taken += 1
        pub.state = "monitoring"
    return {"snapshots": taken}


def _median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def build_report(session, days: int = 1) -> dict:
    since = utcnow() - timedelta(days=days)
    rows = defaultdict(lambda: {"approved": 0, "rejected": 0, "publications": 0, "views_24h": [], "settled": Decimal("0"),
                                "takedowns": 0})
    reviews = session.scalars(select(QCReview).where(QCReview.created_at >= since)).all()
    for r in reviews:
        clip = session.get(RenderedClip, r.clip_id)
        cand = session.get(ClipCandidate, clip.candidate_id)
        brand = session.get(Brand, cand.brand_id)
        for key in (f"brand:{brand.slug}", f"creator:{session.get(Creator, cand.creator_id).name}", f"template:{clip.template}"):
            rows[key]["approved" if r.decision == "approve" else "rejected"] += 1
    for pub in session.scalars(select(Publication).where(Publication.published_at.is_not(None))):
        clip = session.get(RenderedClip, pub.clip_id)
        cand = session.get(ClipCandidate, clip.candidate_id)
        brand = session.get(Brand, cand.brand_id)
        m24 = session.scalar(select(PerformanceMetric).where(PerformanceMetric.publication_id == pub.id,
                                                            PerformanceMetric.age_bucket == "24h"))
        settled = sum((sub.payable_amount or Decimal("0")) for sub in session.scalars(
            select(Submission).where(Submission.publication_id == pub.id, Submission.status == "settled")))
        for key in (f"brand:{brand.slug}", f"creator:{session.get(Creator, cand.creator_id).name}", f"template:{clip.template}"):
            r = rows[key]
            r["publications"] += 1
            r["views_24h"].append(m24.views if m24 else None)
            r["settled"] += settled
            r["takedowns"] += pub.state == "taken_down"
    approved_total = session.scalar(select(func.count()).select_from(QCReview).where(
        QCReview.decision == "approve", QCReview.created_at >= since)) or 0
    tech = Decimal(str(session.scalar(select(func.coalesce(func.sum(OperationalCost.amount), 0)).where(
        OperationalCost.at >= since, OperationalCost.category != "review")) or 0))
    review_s = [r.review_seconds for r in reviews if r.review_seconds]
    out = {}
    for key, r in sorted(rows.items()):
        decided = r["approved"] + r["rejected"]
        out[key] = {"approved": r["approved"], "approval_rate": round(r["approved"] / decided, 3) if decided else None,
                    "publications": r["publications"], "median_views_24h": _median(r["views_24h"]),
                    "settled_revenue": str(r["settled"].quantize(Decimal("0.01"))), "takedowns": r["takedowns"]}
    return {
        "since": since.isoformat(),
        "segments": out,
        "approved_clips": approved_total,
        "tech_cost_usd": str(tech.quantize(Decimal("0.01"))),
        "tech_cost_per_approved_clip": str((tech / approved_total).quantize(Decimal("0.01"))) if approved_total else None,
        "median_review_seconds": _median(review_s),
        "budget": budget.status(session),
    }


def propose_strategy(session, report: dict, explore_share: float) -> StrategyVersion | None:
    from clipflow.bots.master import active_strategy

    current = active_strategy(session)
    brands = [b.slug for b in session.scalars(select(Brand).where(Brand.active.is_(True)))]
    perf = {b: (report["segments"].get(f"brand:{b}", {}).get("median_views_24h") or 0) for b in brands}
    if not brands or sum(perf.values()) == 0:
        return None  # not enough evidence yet
    total = sum(perf.values())
    target = {b: perf[b] / total for b in brands}
    new = {}
    for b in brands:
        cur = current.allocations.get(b, 0)
        step = max(-MAX_DAILY_SHIFT, min(MAX_DAILY_SHIFT, target[b] - cur))
        new[b] = max(0.05, cur + step)  # keep every active brand alive
    norm = sum(new.values())
    new = {b: round(v / norm, 3) for b, v in new.items()}
    shift = max(abs(new[b] - current.allocations.get(b, 0)) for b in brands)
    if shift < 0.01:
        return None
    major = set(brands) != set(current.allocations) or shift > MAX_DAILY_SHIFT + 1e-9
    sv = StrategyVersion(allocations=new, explore_share=explore_share, major_change=major,
                         status="proposed" if major else "active",
                         rationale={"median_views_24h": perf, "previous": current.allocations})
    if not major:
        current.status = "superseded"
        sv.approved_by = "bot:master (within daily bounds)"
    session.add(sv)
    return sv


@job("analytics.daily_report", BOT, essential=False)
def daily_report(ctx: JobContext) -> dict:
    report = build_report(ctx.session)
    sv = propose_strategy(ctx.session, report, ctx.settings.explore_share)
    if sv is not None:
        ctx.session.flush()
        report["strategy"] = {"id": sv.id, "status": sv.status, "allocations": sv.allocations}
        if sv.status == "proposed":
            ctx.review_task("strategy_change", "Major allocation change needs approval", "strategy", str(sv.id),
                            allocations=sv.allocations)
    ctx.audit("report.daily", approved=report["approved_clips"], cost=report["tech_cost_usd"])
    return report


@job("analytics.weekly_strategy", BOT, essential=False)
def weekly_strategy(ctx: JobContext) -> dict:
    """Advisory memo from a higher-capability model, only when configured and there is enough data."""
    model = ctx.llm.strategy()
    pubs = ctx.session.scalar(select(func.count()).select_from(Publication).where(
        Publication.published_at >= utcnow() - timedelta(days=7))) or 0
    if model is None:
        return {"skipped": "no strategy model configured"}
    if pubs < ctx.settings.strategy_min_publications:
        return {"skipped": f"only {pubs} publications this week (< {ctx.settings.strategy_min_publications})"}
    report = build_report(ctx.session, days=7)
    memo = model.memo(report)
    ctx.review_task("strategy_memo", "Weekly strategy memo (advisory)", "report", None, memo=memo)
    ctx.audit("report.weekly_memo", model=f"{model.name}:{model.model}", publications=pubs)
    return {"memo": memo}
