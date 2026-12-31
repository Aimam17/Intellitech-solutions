"""Analytics, the admin/finance report and the platform's revenue view.

The planning scenarios and budgets below are the workflow overview's planning assumptions (section 06), shown
next to actual figures for comparison. They are not forecasts and nothing in the platform treats them as results.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from recruitops import compliance, plans
from recruitops.models import (
    Application,
    Approval,
    ApprovalStatus,
    CareerSubscription,
    Expense,
    Job,
    JobStatus,
    LlmUsage,
    Placement,
    Requisition,
    SatisfactionResponse,
    StageEvent,
    Tenant,
    UsageRecord,
    utcnow,
)

EXPENSE_CATEGORIES = ("cloud", "ai", "data", "communications", "crm", "monitoring", "marketing", "recruitment_support",
                      "administration", "legal", "branding", "development", "security", "other")

PLANNING = {
    "note": "Planning assumptions from the workflow overview, not validated forecasts.",
    "scenarios": {"conservative": {"revenue": 174000, "expenses": 130000, "surplus": 44000},
                  "base": {"revenue": 720000, "expenses": 300000, "surplus": 420000},
                  "aggressive": {"revenue": 2080000, "expenses": 950000, "surplus": 1130000}},
    "base_case_build": {"placements": {"count": 24, "fee": 20000, "revenue": 480000},
                        "saas": {"clients": 20, "monthly": 1000, "months": 6, "revenue": 120000},
                        "managed": {"clients": 4, "monthly": 5000, "months": 6, "revenue": 120000}},
    "lean_monthly_overhead": 5100,
    "growth_stage_monthly_line_items": 25000,
    "initial_budget": {"legal": 2000, "branding": 1000, "frontend": 3000, "backend": 3000, "agents": 3000,
                       "integrations": 2000, "cloud_setup": 500, "security": 1500, "marketing": 2500, "contingency": 1500},
    "stage_milestones": {"agency": "2 placements/month at $20k = $40k/month",
                         "saas": "50 clients at $999 = $49,950/month",
                         "managed": "20 clients at $4,999 = $99,980/month"},
    "also_account_for": ["founder compensation", "refunds", "churn", "taxes", "cash collection timing"],
}

FUNNEL = ["sourced", "contacted", "interested", "screening", "assessment", "interview", "submitted",
          "employer_interview", "offer", "placed"]


def _money(x) -> str:
    return str(Decimal(str(x or 0)).quantize(Decimal("0.01")))


def month_start(d: date | None = None) -> datetime:
    d = d or date.today()
    return datetime(d.year, d.month, 1)


def analytics(s: Session, tenant_id: str) -> dict:
    funnel = dict(s.execute(select(Application.stage, func.count()).where(Application.tenant_id == tenant_id)
                            .group_by(Application.stage)).all())
    total = s.scalar(select(func.count(Application.id)).where(Application.tenant_id == tenant_id)) or 0
    reached = {stage: s.scalar(select(func.count(func.distinct(StageEvent.application_id))).where(
        StageEvent.tenant_id == tenant_id, StageEvent.to_stage == stage)) or 0 for stage in FUNNEL[1:]}
    reached["sourced"] = total
    conversion = {}
    prev = "sourced"
    for stage in FUNNEL[1:]:
        if reached[stage]:
            base = reached[prev] or total
            conversion[f"{prev}->{stage}"] = round(reached[stage] / base, 3) if base else None
            prev = stage
    filled = list(s.scalars(select(Requisition).where(Requisition.tenant_id == tenant_id, Requisition.filled_at.is_not(None))))
    ttf = sorted((r.filled_at - r.opened_at).days for r in filled if r.opened_at)
    placements = list(s.scalars(select(Placement).where(Placement.tenant_id == tenant_id)))
    today = date.today()
    matured = [pl for pl in placements if pl.guarantee_until < today]
    retained = [pl for pl in matured if pl.status in ("started", "accepted")]
    lost = [pl for pl in placements if pl.status in ("fell_off", "refunded")]
    sat = s.execute(select(SatisfactionResponse.respondent, func.avg(SatisfactionResponse.score), func.count())
                    .where(SatisfactionResponse.tenant_id == tenant_id).group_by(SatisfactionResponse.respondent)).all()
    since = month_start()
    spend = dict(s.execute(select(LlmUsage.bot, func.sum(LlmUsage.cost_usd)).where(
        LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= since).group_by(LlmUsage.bot)).all())
    usage = dict(s.execute(select(UsageRecord.product, func.sum(UsageRecord.unit_price)).where(
        UsageRecord.tenant_id == tenant_id, UsageRecord.period == today.strftime("%Y-%m")).group_by(UsageRecord.product)).all())
    report = compliance.impact_ratios(s, tenant_id)
    return {
        "funnel": funnel,
        "conversion": conversion,
        "requisitions_filled": len(filled),
        "median_time_to_fill_days": ttf[len(ttf) // 2] if ttf else None,
        "placements": len(placements),
        "placement_fees_invoiced": _money(sum((pl.fee_amount for pl in placements if pl.invoice_id), Decimal(0))),
        "placement_fees_paid": _money(sum((pl.fee_amount for pl in placements if pl.invoice_status == "paid"), Decimal(0))),
        "retention": {"past_guarantee": len(matured), "retained": len(retained), "fell_off_or_refunded": len(lost),
                      "rate": round(len(retained) / len(matured), 3) if matured else None},
        "satisfaction": {r: {"average": round(float(avg), 2), "responses": n} for r, avg, n in sat},
        "cost_this_month": {"ai_by_agent": {k: _money(v) for k, v in spend.items()},
                            "ai_total": _money(sum(spend.values(), Decimal(0))),
                            "per_use_charges": {k: _money(v) for k, v in usage.items()}},
        "workflow_health": {
            "dead_jobs": s.scalar(select(func.count(Job.id)).where(Job.tenant_id == tenant_id, Job.status == JobStatus.dead)),
            "pending_approvals": s.scalar(select(func.count(Approval.id)).where(Approval.tenant_id == tenant_id,
                                                                                Approval.status == ApprovalStatus.pending))},
        "fairness": {"stages_below_threshold": len(compliance.low_impact_ratios(report, 0.8)),
                     "detail": "compliance officers: GET /compliance/bias-report"},
    }


def finance_report(s: Session, tenant_id: str, year: int) -> dict:
    start, end = datetime(year, 1, 1), datetime(year + 1, 1, 1)
    months = [f"{year}-{m:02d}" for m in range(1, 13)]
    revenue = defaultdict(lambda: {"placements_invoiced": Decimal(0), "placements_paid": Decimal(0)})
    for pl in s.scalars(select(Placement).where(Placement.tenant_id == tenant_id, Placement.created_at >= start,
                                                Placement.created_at < end)):
        m = pl.created_at.strftime("%Y-%m")
        if pl.invoice_id:
            revenue[m]["placements_invoiced"] += pl.fee_amount
        if pl.invoice_status == "paid":
            revenue[m]["placements_paid"] += pl.fee_amount
        if pl.status == "refunded":
            revenue[m]["placements_invoiced"] -= pl.fee_amount
    costs = defaultdict(lambda: defaultdict(Decimal))
    for e in s.scalars(select(Expense).where(Expense.tenant_id == tenant_id, Expense.spent_on >= start.date(),
                                             Expense.spent_on < end.date())):
        costs[e.spent_on.strftime("%Y-%m")][e.category] += e.amount
    for u in s.scalars(select(LlmUsage).where(LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= start,
                                              LlmUsage.created_at < end)):
        costs[u.created_at.strftime("%Y-%m")]["ai"] += Decimal(str(u.cost_usd))
    rows = []
    for m in months:
        inv = revenue[m]["placements_invoiced"]
        spent = sum(costs[m].values(), Decimal(0))
        rows.append({"month": m, "revenue_invoiced": _money(inv), "revenue_collected": _money(revenue[m]["placements_paid"]),
                     "expenses": _money(spent), "by_category": {k: _money(v) for k, v in sorted(costs[m].items())},
                     "surplus": _money(inv - spent)})
    tot_rev = sum((Decimal(r["revenue_invoiced"]) for r in rows), Decimal(0))
    tot_exp = sum((Decimal(r["expenses"]) for r in rows), Decimal(0))
    return {"year": year, "months": rows,
            "totals": {"revenue_invoiced": _money(tot_rev), "expenses": _money(tot_exp), "surplus": _money(tot_rev - tot_exp)},
            "planning": PLANNING}


def platform_finance(s: Session) -> dict:
    """Recurring revenue across the platform: SaaS plans, add-ons, CareerAI, metered usage and the founder's own
    placements. Monthly figures are list prices for active subscriptions (Stripe holds the invoiced truth)."""
    by_plan: dict[str, int] = defaultdict(int)
    mrr = Decimal(0)
    addons: dict[str, int] = defaultdict(int)
    for t in s.scalars(select(Tenant).where(Tenant.subscription_status.in_(["active", "trialing"]))):
        if t.plan == "internal":
            continue
        by_plan[t.plan] += 1
        if t.subscription_status == "active":  # a free trial is not revenue
            mrr += Decimal(plans.PLANS[t.plan]["price_usd"])
        for a in t.addons or []:
            addons[a] += 1
            mrr += Decimal(min(plans.PRODUCTS[a]["tiers"].values()))
    career = dict(s.execute(select(CareerSubscription.tier, func.count()).where(CareerSubscription.status == "active")
                            .group_by(CareerSubscription.tier)).all())
    price = Decimal(plans.PRODUCTS["careerai"]["price_usd"])  # one plan; older tiers count at today's price
    career_mrr = sum((price * n for n in career.values()), Decimal(0))
    since = (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    usage = dict(s.execute(select(UsageRecord.product, func.sum(UsageRecord.unit_price)).where(UsageRecord.period >= since)
                           .group_by(UsageRecord.product)).all())
    internal = [t.id for t in s.scalars(select(Tenant).where(Tenant.plan == "internal"))]
    year_start = datetime(date.today().year, 1, 1)
    fees = s.scalar(select(func.coalesce(func.sum(Placement.fee_amount), 0)).where(
        Placement.tenant_id.in_(internal or [""]), Placement.created_at >= year_start, Placement.invoice_id.is_not(None)))
    return {"saas": {"clients_by_plan": dict(by_plan), "addons": dict(addons), "monthly_list_revenue": _money(mrr)},
            "careerai": {"subscribers_by_tier": career, "monthly_list_revenue": _money(career_mrr)},
            "usage_last_two_months": {k: _money(v) for k, v in usage.items()},
            "agency_placement_fees_ytd": _money(fees),
            "planning": PLANNING, "updated_at": utcnow().isoformat()}
