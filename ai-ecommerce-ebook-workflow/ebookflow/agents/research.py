"""Agent 01 — trend discovery.

Weighted opportunity score (0-100):
    demand × 25% + low competition × 20% + growth × 20% + profitability × 15% + seasonality × 10% + brand × 10%
80+ prioritize, 65-79 investigate, below 65 deprioritize. Rights and safety checks are mandatory whatever the score:
a topic that names someone else's characters or brands, or a theme unsuitable for young children, is blocked.
"""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func, select

from ebookflow import content
from ebookflow.agents.base import AgentContext, handles
from ebookflow.importers import parse_trends, read_table
from ebookflow.models import (
    Franchise,
    Product,
    Report,
    SalesMetric,
    Story,
    StoryIdea,
    TrendImport,
    TrendSignal,
    utcnow,
)

WEIGHTS = {"demand": 0.25, "competition": 0.20, "growth": 0.20, "profitability": 0.15, "seasonality": 0.10, "brand": 0.10}
DEFAULT_COST = {"2-4": Decimal("40"), "3-6": Decimal("50"), "4-6": Decimal("55"), "6-8": Decimal("70"), "8-10": Decimal("90")}


def weighted_score(f: dict) -> float:
    """``competition`` here is *low competition* (100 = no competitors)."""
    return round(sum(float(f.get(k, 50)) * w for k, w in WEIGHTS.items()), 1)


def band(score: float) -> str:
    return "prioritize" if score >= 80 else "investigate" if score >= 65 else "deprioritize"


def clamp(x: float) -> float:
    return max(0.0, min(100.0, x))


def topic_checks(topic: str) -> dict:
    found = content.scan(topic)
    return {"rights": sorted(set(found.ip + found.style)), "safety": sorted(set(found.blocked + found.unsafe))}


@handles("trend.import", "trend")
def import_trends(ctx: AgentContext) -> dict:
    imp = ctx.owned(TrendImport, ctx.payload["import_id"])
    raw = ctx.store.get(ctx.payload["storage_key"])
    signals = parse_trends(read_table(raw, ctx.payload["ext"]))
    for s in signals:
        ctx.session.add(TrendSignal(tenant_id=ctx.tenant_id, import_id=imp.id, source=imp.source, topic=s.topic,
                                    metric=s.metric, value=s.value, period=s.period))
    imp.rows = len(signals)
    ctx.store.delete(ctx.payload["storage_key"])  # raw upload no longer needed: the signals are the record
    ctx.audit("trend.imported", "trend_import", imp.id, rows=len(signals), source=imp.source)
    ctx.enqueue("trend.score", "trend", {}, key=f"score-after:{imp.id}")
    return {"signals": len(signals)}


def _category_margins(ctx: AgentContext) -> dict[str, float]:
    """Margin by story category from the studio's own sales: net less direct cost, over net."""
    out: dict[str, list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0)])
    for m in ctx.session.scalars(select(SalesMetric).where(SalesMetric.tenant_id == ctx.tenant_id)):
        for sid in m.story_ids or []:
            story = ctx.session.get(Story, sid)
            if story and story.category:
                out[story.category.lower()][0] += m.net - m.direct_cost
                out[story.category.lower()][1] += m.net
    return {k: float(v[0] / v[1] * 100) for k, v in out.items() if v[1] > 0}


def _brand_fit(topic: str, franchises: list[Franchise]) -> tuple[float, str | None]:
    words = set(re.findall(r"[a-z]{4,}", topic.lower()))
    best, name = 55.0, None
    for f in franchises:
        vocab = set(re.findall(r"[a-z]{4,}", f"{f.name} {f.theme} {f.description}".lower()))
        overlap = len(words & vocab)
        if overlap and 70 + 12 * overlap > best:
            best, name = min(95.0, 70 + 12 * overlap), f.name
    return best, name


@handles("trend.score", "trend")
def score_topics(ctx: AgentContext) -> dict:
    """Score every topic with recent signals and propose ideas for the strongest (an editor approves them)."""
    signals = list(ctx.session.scalars(select(TrendSignal).where(TrendSignal.tenant_id == ctx.tenant_id)
                                       .order_by(TrendSignal.created_at)))
    by_topic: dict[str, dict[str, list[TrendSignal]]] = defaultdict(lambda: defaultdict(list))
    for s in signals:
        by_topic[s.topic][s.metric].append(s)
    if not by_topic:
        return {"scored": 0}
    max_units = max([s.value for t in by_topic.values() for s in t.get("units", [])] or [1])
    margins = _category_margins(ctx)
    franchises = list(ctx.session.scalars(select(Franchise).where(Franchise.tenant_id == ctx.tenant_id)))
    scored = []
    for topic, metrics in by_topic.items():
        latest = {m: v[-1] for m, v in metrics.items()}  # newest signal per metric
        demand = latest["interest"].value if "interest" in latest else (
            latest["units"].value / max_units * 100 if "units" in latest else 50)
        competition = 100 - latest["competition"].value if "competition" in latest else 50
        growth = 50 + latest["growth"].value / 2 if "growth" in latest else 50
        profit = latest["profitability"].value if "profitability" in latest else margins.get(topic, 60)
        season = latest["season"].value if "season" in latest else 50
        brand_score, franchise = _brand_fit(topic, franchises)
        factors = {"demand": clamp(demand), "competition": clamp(competition), "growth": clamp(growth),
                   "profitability": clamp(profit), "seasonality": clamp(season), "brand": clamp(brand_score)}
        evidence = [{"source": s.source, "metric": s.metric, "value": s.value, "period": s.period,
                     "import_id": s.import_id} for s in latest.values()]
        scored.append({"topic": topic, "factors": factors, "score": weighted_score(factors), "evidence": evidence,
                       "franchise": franchise, "checks": topic_checks(topic)})
    scored.sort(key=lambda x: x["score"], reverse=True)
    eligible = [s for s in scored if not (s["checks"]["rights"] or s["checks"]["safety"]) and s["score"] >= 65]
    existing = {i.topic for i in ctx.session.scalars(select(StoryIdea).where(StoryIdea.tenant_id == ctx.tenant_id))}
    fresh = [s for s in eligible if s["topic"] not in existing][:10]
    proposals = ctx.llm.propose_ideas([{"topic": s["topic"], "score": s["score"], "evidence": s["evidence"]} for s in fresh],
                                      [{"name": f.name, "theme": f.theme} for f in franchises], n=len(fresh)) if fresh else []
    by_name = {f.name: f for f in franchises}
    created = 0
    for s in scored:
        blocked = bool(s["checks"]["rights"] or s["checks"]["safety"])
        if s["topic"] in existing or (not blocked and s not in fresh):
            continue
        prop = next((p for p in proposals if p["topic"].lower() == s["topic"]), None)
        age = prop["age_band"] if prop else "3-6"
        f = by_name.get((prop or {}).get("franchise") or s["franchise"] or "")
        ctx.session.add(StoryIdea(
            tenant_id=ctx.tenant_id, title=(prop or {}).get("title") or s["topic"].title(), topic=s["topic"],
            premise=(prop or {}).get("premise", ""), age_band=age, franchise_id=f.id if f else None, origin="trend",
            factors=s["factors"], score=s["score"], band=band(s["score"]), evidence=s["evidence"],
            estimated_cost_usd=DEFAULT_COST.get(age, Decimal("50")), checks=s["checks"],
            status="blocked" if blocked else "proposed"))
        created += 1
        if blocked:
            ctx.audit("idea.blocked", "topic", None, topic=s["topic"], checks=s["checks"])
    ctx.enqueue("trend.report", "trend", {}, key=f"trend-report:{utcnow():%G-W%V}")
    return {"scored": len(scored), "ideas_created": created}


@handles("trend.report", "trend")
def weekly_top_ten(ctx: AgentContext) -> dict:
    ideas = list(ctx.session.scalars(select(StoryIdea).where(StoryIdea.tenant_id == ctx.tenant_id,
                                                             StoryIdea.status.in_(["proposed", "approved"]))
                                     .order_by(StoryIdea.score.desc()).limit(10)))
    period = f"{utcnow():%G-W%V}"
    published = ctx.session.scalar(select(func.count(Product.id)).where(Product.tenant_id == ctx.tenant_id,
                                                                        Product.status == "active")) or 0
    body = {"period": period, "active_products": published, "formula": WEIGHTS, "ideas": [
        {"id": i.id, "title": i.title, "topic": i.topic, "score": i.score, "band": i.band, "factors": i.factors,
         "evidence": i.evidence, "estimated_cost_usd": str(i.estimated_cost_usd), "status": i.status} for i in ideas]}
    existing = ctx.session.scalar(select(Report).where(Report.tenant_id == ctx.tenant_id, Report.kind == "trend_top10",
                                                       Report.period == period))
    if existing:
        existing.body = body
    else:
        ctx.session.add(Report(tenant_id=ctx.tenant_id, kind="trend_top10", period=period, body=body))
    return {"ideas": len(ideas)}
