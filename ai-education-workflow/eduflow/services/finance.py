"""Budget, projections and live revenue (section 08) and the productivity illustration (section 09).

The figures below are the plan's planning assumptions, shown beside live numbers for comparison: they are not
forecasts, vendor quotes or results. The plan's own caveats apply: scenarios exclude churn, refunds and collection
failures, and teachers covered by school or district contracts must not be counted twice.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from eduflow import plans
from eduflow.models import LlmUsage, PageUsage, Tenant, utcnow

PLANNING = {
    "note": "Planning assumptions from the business plan; ambitious and unvalidated.",
    "mvp_budget": {"business formation / legal; UX": 4000, "teacher/student portals; backend": 10000,
                   "AI agents; OCR and grading": 9000, "LMS integrations; curriculum knowledge base": 4500,
                   "cloud; security and privacy": 4000, "educational consultant / QA; marketing": 4500, "contingency": 4000},
    "initial_funding": {"development": 40000, "six_month_lean_reserve": 39000, "total": 79000},
    "monthly": {"lean": {"aws": 300, "ai_models": 500, "ocr": 200, "database_storage": 150, "monitoring_security": 150,
                         "integrations": 200, "support": 1500, "educational_consultants": 1000, "marketing_sales": 1500,
                         "legal_insurance": 750, "misc": 250},
                "growth": {"aws": 1500, "ai_models": 4000, "ocr": 2000, "database_storage": 750, "monitoring_security": 750,
                           "integrations": 1000, "support": 6000, "educational_consultants": 3000, "marketing_sales": 8000,
                           "legal_insurance": 2000, "misc": 1000}},
    "scenarios": {"conservative": {"teachers": 500, "schools": 5, "districts": 0, "revenue": 117000, "opex": 140000},
                  "base": {"teachers": 2000, "schools": 20, "districts": 2, "revenue": 504000, "opex": 300000},
                  "aggressive": {"teachers": 6000, "schools": 60, "districts": 5, "revenue": 1848000, "opex": 900000}},
    "base_composition": {"teachers": "2,000 x $24 x 6 paid months = $288,000", "schools": "20 x $1,200 x 6 = $144,000",
                         "districts": "2 x $36,000 recognized = $72,000"},
    "base_exit": {"exit_mrr": 78000, "arr_full_retention": 936000, "surplus_after_startup": 164000,
                  "if_districts_deliver_6_months": {"revenue": 468000, "surplus_before_startup": 168000}},
    "scale_milestone_mrr": {"teachers": "10,000 x $24 = $240,000", "schools": "100 x $1,200 = $120,000",
                            "districts": "10 x $5,000 = $50,000", "total": 410000, "annualized": 4920000},
    "expansion": {"stage_1": "months 1-3: mathematics grading and teacher dashboard, $15K-$25K",
                  "stage_2": "months 3-6: targeted assessments, student portal, supervised tutoring, classroom integrations; $40K cumulative",
                  "stage_3": "months 6-18: parent and mobile portals, school/district analytics, multilingual, white-label"},
    "future_products": ["AI Grader", "Assessment Studio", "Tutor", "Classroom Analytics", "School Intelligence",
                        "District Intelligence", "test preparation", "corporate training", "education API"],
    "exclusions": ["churn", "refunds", "collection failures", "founder pay", "taxes"],
}


def scenario_table() -> list[dict]:
    out = []
    for name, s in PLANNING["scenarios"].items():
        surplus = s["revenue"] - s["opex"]
        out.append({"scenario": name, **s, "surplus": surplus, "margin": round(100 * surplus / s["revenue"], 1)})
    return out


def productivity(hours_per_week: float = 10, saving: float = 0.65, weeks: int = 36, hourly: float = 35) -> dict:
    """Section 09's illustration: 10 h/week x 65% = 6.5 h/week, 234 h over 36 weeks, $8,190 at $35/h. Productivity
    value, not necessarily payroll savings."""
    saved = hours_per_week * saving
    total = saved * weeks
    return {"hours_saved_per_week": round(saved, 2), "hours_saved": round(total, 1), "value_usd": round(total * hourly, 2)}


def live_revenue(session: Session) -> dict:
    """List-price recurring revenue from active subscriptions (Stripe holds the invoiced truth)."""
    mrr = Decimal(0)
    by_plan: dict[str, int] = {}
    for t in session.scalars(select(Tenant).where(Tenant.subscription_status.in_(["active", "trialing"]))):
        by_plan[t.plan] = by_plan.get(t.plan, 0) + 1
        if t.plan in plans.TEACHER_PLANS:
            mrr += Decimal(str(plans.TEACHER_PLANS[t.plan]["price_usd"]))
        else:
            c = (t.settings or {}).get("contract", {})
            if c.get("monthly_usd"):
                mrr += Decimal(str(c["monthly_usd"]))
            elif c.get("annual_usd"):
                mrr += Decimal(str(c["annual_usd"])) / 12
    return {"subscriptions_by_plan": by_plan, "mrr": str(mrr.quantize(Decimal("0.01"))),
            "arr_if_retained": str((mrr * 12).quantize(Decimal("0.01"))), "as_of": utcnow().isoformat()}


def usage_costs(session: Session, tenant_id: str | None = None) -> dict:
    start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    q = select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(LlmUsage.created_at >= start)
    p = select(func.coalesce(func.sum(PageUsage.pages), 0)).where(PageUsage.period == date.today().strftime("%Y-%m"))
    if tenant_id:
        q, p = q.where(LlmUsage.tenant_id == tenant_id), p.where(PageUsage.tenant_id == tenant_id)
    return {"ai_cost_this_month_usd": str(Decimal(str(session.scalar(q) or 0)).quantize(Decimal("0.01"))),
            "pages_this_month": int(session.scalar(p) or 0)}
