"""Commercial offerings (workflow overview section 04) and the features each unlocks.

Prices are the overview's proposed prices: planning figures to validate with customers, not measured results.
The founder's own agency is the 'internal' plan. Add-ons and per-use prices are set by the platform operator
(``PUT /platform/tenants/{id}/commercial``), never by the agency itself.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

_CORE = {"sourcing", "evidence", "outreach", "scheduling"}
_PRO = _CORE | {"assessments", "ats", "verification", "analytics", "govcon"}

# AI Recruiter SaaS tiers ($299 / $999 / $2,499) and the managed recruitment workforce ($4,999+).
PLANS = {
    "starter": {"price_usd": 299, "features": _CORE, "max_employers": 3},
    "professional": {"price_usd": 999, "features": _PRO, "max_employers": 15},
    "enterprise": {"price_usd": 2499, "features": _PRO | {"white_label"}, "max_employers": None},
    "managed": {"price_usd": 4999, "features": "all", "max_employers": None},  # "$4,999+": priced per client
    "internal": {"price_usd": 0, "features": "all", "max_employers": None},
}

# Every offering in the overview, with its proposed price range.
PRODUCTS = {
    "ai_recruiter": {"title": "AI Recruiter SaaS", "unit": "month", "tiers": {"starter": 299, "professional": 999,
                                                                             "enterprise": 2499}},
    "direct_hire": {"title": "Direct-hire agency", "unit": "placement", "fee_percent": (12, 20)},
    "managed": {"title": "Managed recruitment workforce", "unit": "month", "min": 4999},
    "talentverify": {"title": "TalentVerify", "unit": "verification", "range": (25, 150), "default": 75},
    "talentassess": {"title": "TalentAssess", "unit": "assessment", "range": (49, 199), "default": 99},
    "govtalent": {"title": "GovTalent AI", "unit": "month", "range": (999, 4999), "features": {"govcon"},
                  "tiers": {"team": 999, "program": 2499, "enterprise": 4999}},
    "careerai": {"title": "CareerAI", "unit": "month", "range": (29, 149),
                 "tiers": {"basic": 29, "plus": 79, "pro": 149}},
}
ADDONS = {"govtalent"}  # add-ons an agency can hold on top of any plan
METERED = {"talentverify", "talentassess"}


def has_feature(plan: str, feature: str, addons: list[str] | None = None) -> bool:
    p = PLANS.get(plan) or PLANS["starter"]
    if p["features"] == "all" or feature in p["features"]:
        return True
    return any(feature in PRODUCTS[a].get("features", set()) for a in (addons or []) if a in PRODUCTS)


def require_feature(tenant, feature: str) -> None:
    if tenant.subscription_status not in ("active", "trialing"):
        raise HTTPException(402, f"the agency's subscription is {tenant.subscription_status}")
    if not has_feature(tenant.plan, feature, tenant.addons):
        raise HTTPException(402, f"'{feature}' is not included in the {tenant.plan} plan")


def validate_unit_prices(prices: dict) -> dict[str, str]:
    out = {}
    for product, value in prices.items():
        if product not in METERED:
            raise ValueError(f"{product} is not a per-use product")
        lo, hi = PRODUCTS[product]["range"]
        amount = Decimal(str(value))
        if not lo <= amount <= hi:
            raise ValueError(f"{product} must be priced between ${lo} and ${hi}")
        out[product] = str(amount.quantize(Decimal("0.01")))
    return out


def unit_price(tenant, product: str) -> Decimal:
    return Decimal(str((tenant.unit_prices or {}).get(product, PRODUCTS[product]["default"])))


def meter(session, tenant, product: str, ref_type: str, ref_id: str) -> bool:
    """Record one billable unit for a SaaS agency. The founder's own agency ('internal') is not metered. Returns
    False when the unit was already recorded (a retried job never bills twice)."""
    from recruitops.models import UsageRecord

    if tenant.plan == "internal" or product not in METERED:
        return False
    try:
        with session.begin_nested():
            session.add(UsageRecord(tenant_id=tenant.id, product=product, ref_type=ref_type, ref_id=ref_id,
                                    unit_price=unit_price(tenant, product), period=date.today().strftime("%Y-%m")))
    except IntegrityError:
        return False
    return True
