"""SaaS plans (proposal section 04) and the features each unlocks. The founder's own agency is 'internal'."""

from __future__ import annotations

from fastapi import HTTPException

PLANS = {
    "starter": {"price_usd": 299, "features": {"sourcing", "evidence", "outreach", "scheduling"}, "max_employers": 3},
    "professional": {"price_usd": 999, "features": {"sourcing", "evidence", "outreach", "scheduling", "assessments",
                                                    "ats", "verification", "analytics", "govcon"}, "max_employers": 15},
    "enterprise": {"price_usd": 2499, "features": {"sourcing", "evidence", "outreach", "scheduling", "assessments",
                                                   "ats", "verification", "analytics", "govcon", "white_label"},
                   "max_employers": None},
    "managed": {"price_usd": 4999, "features": "all", "max_employers": None},
    "internal": {"price_usd": 0, "features": "all", "max_employers": None},
}


def has_feature(plan: str, feature: str) -> bool:
    p = PLANS.get(plan) or PLANS["starter"]
    return p["features"] == "all" or feature in p["features"]


def require_feature(tenant, feature: str) -> None:
    if tenant.subscription_status not in ("active", "trialing"):
        raise HTTPException(402, f"the agency's subscription is {tenant.subscription_status}")
    if not has_feature(tenant.plan, feature):
        raise HTTPException(402, f"'{feature}' is not included in the {tenant.plan} plan")
