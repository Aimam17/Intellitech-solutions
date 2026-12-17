"""Opportunity scoring and expected contribution (proposal section 05).

Transparent weighted heuristics; every feature and decision is logged. Missing data is reported as
missing (and excluded from the weighted average) rather than invented. Rights, safety, campaign rules
and account eligibility are separate gates and are never overridden by a high score.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

WEIGHTS = {
    "velocity": 0.20,
    "highlight_emotion": 0.20,
    "revenue_opportunity": 0.15,
    "engagement_shareability": 0.15,
    "low_competition": 0.10,
    "creator_outperformance": 0.10,
    "historical_niche": 0.05,
    "freshness": 0.05,
}
SCORER_VERSION = "weights-2026-12"
CENT = Decimal("0.01")


@dataclass
class Score:
    score: float
    breakdown: dict[str, float]
    missing: list[str]
    coverage: float  # share of total weight backed by real data
    priority: str


def clamp(v: float) -> float:
    return max(0.0, min(100.0, v))


def build_features(*, chat_z: float | None, emotion: float | None, hook: float | None, stands_alone: bool | None,
                   confidence: float, contribution: Decimal | None, contribution_target: Decimal,
                   similar_candidates: int | None, outperformance_ratio: float | None,
                   niche_percentile: float | None, age_hours: float) -> dict[str, float | None]:
    """Normalize raw signals to 0-100. None = not measured."""
    f: dict[str, float | None] = {}
    f["velocity"] = clamp(chat_z * 15) if chat_z is not None else None
    parts = [p for p in (emotion, hook) if p is not None]
    f["highlight_emotion"] = clamp(0.6 * (sum(parts) / len(parts)) + 40 * confidence) if parts else clamp(confidence * 100)
    if contribution is None:
        f["revenue_opportunity"] = None
    else:
        f["revenue_opportunity"] = clamp(float(contribution / contribution_target * 100)) if contribution > 0 else 0.0
    if stands_alone is None and hook is None:
        f["engagement_shareability"] = None
    else:
        f["engagement_shareability"] = clamp((hook or 50) * 0.7 + (30 if stands_alone else 0))
    f["low_competition"] = clamp(100 - similar_candidates * 25) if similar_candidates is not None else None
    f["creator_outperformance"] = clamp((outperformance_ratio - 1) * 25) if outperformance_ratio is not None else None
    f["historical_niche"] = clamp(niche_percentile) if niche_percentile is not None else None
    f["freshness"] = clamp(100 - age_hours * (100 / 48))
    return f


def score(features: dict[str, float | None], high: float = 80, review: float = 65) -> Score:
    present = {k: v for k, v in features.items() if v is not None and k in WEIGHTS}
    missing = sorted(k for k in WEIGHTS if features.get(k) is None)
    wsum = sum(WEIGHTS[k] for k in present)
    total = sum(WEIGHTS[k] * v for k, v in present.items()) / wsum if wsum else 0.0
    breakdown = {k: round(WEIGHTS[k] * v / wsum, 2) for k, v in present.items()} if wsum else {}
    s = round(total, 1)
    priority = "high" if s >= high else "review" if s >= review else "defer"
    return Score(s, breakdown, missing, round(wsum, 2), priority)


def expected_contribution(*, p_approval: float, expected_views: int, rate_per_1k: Decimal, fee_pct: Decimal,
                          per_post_cap: Decimal | None, budget_remaining: Decimal | None, incremental_cost: Decimal,
                          eligible: bool) -> Decimal:
    """P(approval) x qualifying views x net rate / 1,000, capped, minus incremental cost.

    Unverified eligibility counts as zero campaign revenue, as the proposal requires."""
    if not eligible:
        return (-incremental_cost).quantize(CENT, ROUND_HALF_UP)
    net_rate = Decimal(rate_per_1k) * (Decimal("1") - Decimal(fee_pct) / Decimal("100"))
    gross = Decimal(str(p_approval)) * Decimal(expected_views) * net_rate / Decimal(1000)
    caps = [c for c in (per_post_cap, budget_remaining) if c is not None]
    if caps:
        gross = min([gross, *caps])
    return (gross - incremental_cost).quantize(CENT, ROUND_HALF_UP)


def payable(verified_views: int, rate_per_1k: Decimal, fee_pct: Decimal, per_post_cap: Decimal | None) -> Decimal:
    """What a settled submission should pay, for reconciliation."""
    gross = Decimal(verified_views) * Decimal(rate_per_1k) / Decimal(1000)
    if per_post_cap is not None:
        gross = min(gross, per_post_cap)
    return (gross * (Decimal("1") - Decimal(fee_pct) / Decimal("100"))).quantize(CENT, ROUND_HALF_UP)
