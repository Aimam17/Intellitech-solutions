"""Agency packages, the agents each one switches on, its limits, and the other commercial offerings.

Prices are the overview's proposed prices: planning figures to validate with customers, not measured results.
The founder's own agency is the 'internal' plan. Add-ons and per-use prices are set by the platform operator
(``PUT /platform/tenants/{id}/commercial``), never by the agency itself.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

# ---------------------------------------------------------------------------------------------- agency packages
# Three packages (build plan, "Three agency packages"). Each includes everything below it plus more agents.
# Prices and limits are proposed test figures to validate with pilot agencies, not confirmed pricing.
_STARTER_AGENTS = frozenset({"orchestrator", "intake", "sourcing", "qualification", "communication", "interview"})
_GROWTH_AGENTS = _STARTER_AGENTS | {"discovery", "brief", "assessment", "contracts", "monitoring"}
_SCALE_AGENTS = _GROWTH_AGENTS | {"verification", "ats", "client_assistant", "govtalent"}

PACKAGES: dict[str, dict[str, Any]] = {
    "starter": {"title": "Starter", "price_usd": 299, "agents": _STARTER_AGENTS, "seats": 2, "open_roles": 5,
                "clients": 3, "ai_budget_usd": 50, "contracts": False, "white_label": False},
    "growth": {"title": "Growth", "price_usd": 999, "agents": _GROWTH_AGENTS, "seats": 10, "open_roles": 25,
               "clients": 15, "ai_budget_usd": 200, "contracts": True, "white_label": False},
    "scale": {"title": "Scale", "price_usd": 2499, "agents": _SCALE_AGENTS, "seats": 30, "open_roles": None,
              "clients": None, "ai_budget_usd": 600, "contracts": True, "white_label": True},
}
SELF_SERVE = tuple(PACKAGES)  # what an agency may choose for itself
# Not packages an agency picks: the founder's own agency, and the done-for-you service priced per client.
_UNLIMITED: dict[str, Any] = {"agents": _SCALE_AGENTS, "seats": None, "open_roles": None, "clients": None, "ai_budget_usd": None,
              "contracts": True, "white_label": True}
SPECIAL: dict[str, dict[str, Any]] = {"internal": {"title": "Internal", "price_usd": 0, **_UNLIMITED},
           "managed": {"title": "Managed", "price_usd": 4999, **_UNLIMITED}}  # "$4,999+": priced per client
# Earlier plan names, still accepted and stored by older agencies.
ALIASES = {"professional": "growth", "enterprise": "scale"}
PLAN_NAMES = (*PACKAGES, *SPECIAL, *ALIASES)
ORDER = {"starter": 1, "growth": 2, "scale": 3}

# API features (require_feature) and the agent each one needs.
FEATURE_AGENT = {"sourcing": "sourcing", "evidence": "qualification", "outreach": "communication",
                 "scheduling": "interview", "assessments": "assessment", "ats": "ats", "verification": "verification",
                 "analytics": "monitoring", "govcon": "govtalent", "discovery": "discovery", "briefs": "brief",
                 "client_assistant": "client_assistant"}
# Jobs every agency needs whatever its package: retention and privacy duties, notices, health checks, billing.
ALWAYS_ON_JOBS = {"compliance.retention_sweep", "compliance.ai_notice", "compliance.adverse_explanation",
                  "monitoring.daily", "billing.report_usage", "orchestrator.plan_sweep"}


def canonical(plan: str | None) -> str:
    plan = ALIASES.get(plan or "", plan or "starter")
    return plan if plan in PACKAGES or plan in SPECIAL else "starter"


def package(plan: str | None) -> dict:
    name = canonical(plan)
    return {"name": name, **(PACKAGES.get(name) or SPECIAL[name])}


def agents_for(plan: str | None, addons: list[str] | None = None) -> set[str]:
    agents = set(package(plan)["agents"])
    for a in addons or []:
        agents |= PRODUCTS.get(a, {}).get("agents", set())
    return agents


def agent_allowed(tenant, agent: str, job_type: str) -> bool:
    return job_type in ALWAYS_ON_JOBS or agent in agents_for(tenant.plan, tenant.addons)


def cheapest_with(agent: str) -> str | None:
    return next((name for name, p in PACKAGES.items() if agent in p["agents"]), None)


def has_feature(plan: str, feature: str, addons: list[str] | None = None) -> bool:
    if feature in ("white_label", "contracts"):
        return bool(package(plan)[feature])
    agent = FEATURE_AGENT.get(feature)
    return agent is not None and agent in agents_for(plan, addons)


def require_feature(tenant, feature: str) -> None:
    require_active(tenant)
    if not has_feature(tenant.plan, feature, tenant.addons):
        need = cheapest_with(FEATURE_AGENT.get(feature, "")) or ("scale" if feature == "white_label" else "growth")
        raise HTTPException(402, f"'{feature}' is not included in the {package(tenant.plan)['title']} package; "
                                 f"it is included from {PACKAGES[need]['title']}")


def require_active(tenant) -> None:
    if tenant.subscription_status not in ("active", "trialing"):
        raise HTTPException(402, f"the agency's subscription is {tenant.subscription_status}")


def require_capacity(session, tenant, kind: str) -> None:
    """Refuse (402) when a package limit would be passed: seats, open roles or clients."""
    from sqlalchemy import func, select

    from recruitops.models import Employer, Membership, Requisition

    limit = package(tenant.plan)[kind]
    if limit is None:
        return
    count_q = {"seats": select(func.count(Membership.id)).where(Membership.tenant_id == tenant.id),
               "open_roles": select(func.count(Requisition.id)).where(Requisition.tenant_id == tenant.id,
                                                                     Requisition.status == "open"),
               "clients": select(func.count(Employer.id)).where(Employer.tenant_id == tenant.id)}[kind]
    if (session.scalar(count_q) or 0) >= limit:
        label = {"seats": "staff seats", "open_roles": "open roles at once", "clients": "clients"}[kind]
        raise HTTPException(402, f"the {package(tenant.plan)['title']} package covers {limit} {label}")


def ai_budget(tenant, default: float | Decimal, month: str | None = None) -> Decimal:
    """The agency's AI budget this month: its package's allowance plus owner-approved top-ups. Internal and managed
    agencies use the platform default."""
    from recruitops.config import get_settings

    allowance = package(tenant.plan)["ai_budget_usd"]
    if allowance is None:
        budget = Decimal(str(default))
    else:
        month = month or date.today().strftime("%Y-%m")
        topups = ((tenant.settings or {}).get("ai_topups") or {}).get(month, [])
        budget = Decimal(allowance) + sum((Decimal(str(t["usd"])) for t in topups), Decimal(0))
    ceiling = get_settings().llm_budget_ceiling_usd
    return min(budget, Decimal(str(ceiling))) if ceiling is not None else budget


def describe(plan: str | None, addons: list[str] | None = None) -> dict:
    p = package(plan)
    return {"package": p["name"], "title": p["title"], "price_usd": p["price_usd"],
            "agents": sorted(agents_for(plan, addons)),
            "limits": {k: p[k] for k in ("seats", "open_roles", "clients", "ai_budget_usd")},
            "contracts": p["contracts"], "white_label": p["white_label"]}


# Monthly price per plan name (finance reports), old names included.
PLANS = {name: {"price_usd": package(name)["price_usd"]} for name in PLAN_NAMES}

# Every offering in the overview, with its proposed price range.
PRODUCTS: dict[str, dict[str, Any]] = {
    "ai_recruiter": {"title": "AI Recruiter SaaS", "unit": "month",
                     "tiers": {name: p["price_usd"] for name, p in PACKAGES.items()}},
    "direct_hire": {"title": "Direct-hire agency", "unit": "placement", "fee_percent": (12, 20)},
    "managed": {"title": "Managed recruitment workforce", "unit": "month", "min": 4999},
    "talentverify": {"title": "TalentVerify", "unit": "verification", "range": (25, 150), "default": 75},
    "talentassess": {"title": "TalentAssess", "unit": "assessment", "range": (49, 199), "default": 99},
    "govtalent": {"title": "GovTalent AI", "unit": "month", "range": (999, 4999), "agents": {"govtalent"},
                  "tiers": {"team": 999, "program": 2499, "enterprise": 4999}},
    "careerai": {"title": "Candidate career plan", "unit": "month", "price_usd": "9.99", "trial_days": 30,
                 "tiers": {"monthly": "9.99"}},
}
ADDONS = {"govtalent"}  # add-ons an agency can hold on top of any package
METERED = {"talentverify", "talentassess"}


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
