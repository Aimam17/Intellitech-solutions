"""Unit economics scenarios (proposal section 11). Scenarios, not forecasts: validate retention, paid conversion, full
CAC and gross margin with real pilots. ARR is a point-in-time run rate, not first-year realized revenue."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def _d(x) -> Decimal:
    return Decimal(str(x))


def cohort(prospects: int, qualified_rate: float, close_rate: float, price_monthly: float, months: int,
           acquisition_spend: float, gross_margin: float) -> dict:
    """The proposal's example: 1,000 x 10% x 10% = 10 customers; $499/mo -> $4,990 MRR; 6 months -> $29,940;
    $1,500 spend -> $150 CAC; 75% margin -> $20,955 contribution after that spend."""
    customers = (_d(prospects) * _d(qualified_rate) * _d(close_rate)).to_integral_value(ROUND_HALF_UP)
    mrr = customers * _d(price_monthly)
    gross = mrr * months
    cac = (_d(acquisition_spend) / customers).quantize(Decimal("0.01")) if customers else None
    contribution = (gross * _d(gross_margin) - _d(acquisition_spend)).quantize(Decimal("0.01"))
    return {"customers": int(customers), "mrr": str(mrr.quantize(Decimal("0.01"))), "gross_revenue": str(gross.quantize(Decimal("0.01"))),
            "spend_only_cac": str(cac) if cac is not None else None, "contribution_after_spend": str(contribution),
            "note": "Scenario, not a forecast; excludes fixed costs and other acquisition expenses."}


def arr_table(price_monthly: float, customer_counts: list[int]) -> list[dict]:
    return [{"customers": n, "arr": str((_d(price_monthly) * 12 * n).quantize(Decimal("0.01")))} for n in customer_counts]


def split_budget(total_cap: Decimal, channel_caps: dict[str, float], channels: list[str], weights: dict[str, float] | None = None) -> dict:
    """Deterministic budget split for a campaign plan: equal (or weighted) shares, never above each channel's
    monthly cap or the total. The strategy agent proposes channels; this decides the numbers; a person approves."""
    if not channels:
        return {}
    w = {c: float((weights or {}).get(c, 1.0)) for c in channels}
    total_w = sum(w.values()) or 1.0
    out, left = {}, _d(total_cap)
    for c in channels:
        share = (_d(total_cap) * _d(w[c] / total_w)).quantize(Decimal("0.01"))
        cap = _d(channel_caps.get(c, total_cap))
        out[c] = str(min(share, cap, left).quantize(Decimal("0.01")))
        left -= Decimal(out[c])
    return out
