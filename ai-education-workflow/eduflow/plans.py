"""Commercial model (section 07): teacher plans with enforced limits, and institutional contracts.

Prices are the plan's proposed prices, to validate with pilots. Institutional limits come from the signed contract
(``Tenant.settings["contract"]``), set by the platform operator.
"""

from __future__ import annotations

from datetime import date

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

TEACHER_PLANS = {
    "free": {"price_usd": 0, "students": 15, "pages": 30, "grading": "limited", "graded_per_month": 5, "assessments": "limited",
             "generations_per_month": 2, "dashboards": "basic", "tutoring": 0, "lms": False, "parent_reports": False},
    "teacher_pro": {"price_usd": 19.99, "students": 150, "pages": 500, "grading": "yes", "assessments": "yes",
                    "dashboards": "advanced", "tutoring": 300, "lms": True, "parent_reports": True},
    "premium": {"price_usd": 39.99, "students": 300, "pages": 1500, "grading": "yes", "assessments": "yes",
                "dashboards": "advanced", "tutoring": 2000, "lms": True, "parent_reports": True},
}
INSTITUTIONAL = {
    "tutoring_center": {"monthly_usd": (199, 499)},
    "school_small": {"monthly_usd": (499, 999), "label": "Small private school"},
    "school_mid": {"monthly_usd": (999, 2499), "label": "Mid-sized school"},
    "school_large": {"monthly_usd": (2499, 4999), "label": "Large school"},
    "district": {"annual_usd": (15000, 150000), "label": "District (annual, 150,000+ by scope)"},
}
IMPLEMENTATION = {"implementation": (2500, 15000), "white_label": "custom"}
INSTITUTIONAL_DEFAULTS = {"grading": "yes", "assessments": "yes", "dashboards": "advanced", "lms": True,
                          "parent_reports": True, "tutoring_per_student": 50}


def plan(tenant) -> dict:
    if tenant.plan in TEACHER_PLANS:
        return TEACHER_PLANS[tenant.plan]
    contract = (tenant.settings or {}).get("contract", {})
    return {**INSTITUTIONAL_DEFAULTS, "students": contract.get("students"), "pages": contract.get("pages"), **contract}


def require(tenant, feature: str) -> None:
    if tenant.subscription_status not in ("active", "trialing"):
        raise HTTPException(402, f"the subscription is {tenant.subscription_status}")
    value = plan(tenant).get(feature)
    if value in (False, 0, None, "no"):
        raise HTTPException(402, f"'{feature}' is not included in the {tenant.plan} plan")


def student_count(session: Session, tenant_id: str) -> int:
    from eduflow.models import Student

    return session.scalar(select(func.count(Student.id)).where(Student.tenant_id == tenant_id, Student.deleted_at.is_(None))) or 0


def check_students(session: Session, tenant, adding: int = 1) -> None:
    limit = plan(tenant).get("students")
    if limit is not None and student_count(session, tenant.id) + adding > limit:
        raise HTTPException(402, f"the {tenant.plan} plan includes {limit} students")


def pages_this_month(session: Session, tenant_id: str) -> int:
    from eduflow.models import PageUsage

    return session.scalar(select(func.coalesce(func.sum(PageUsage.pages), 0)).where(
        PageUsage.tenant_id == tenant_id, PageUsage.period == date.today().strftime("%Y-%m"))) or 0


def check_pages(session: Session, tenant, adding: int) -> None:
    limit = plan(tenant).get("pages")
    if limit is not None and pages_this_month(session, tenant.id) + adding > limit:
        raise HTTPException(402, f"the {tenant.plan} plan includes {limit} processed pages a month")


def check_monthly(session: Session, tenant, feature: str, count: int) -> None:
    limit = plan(tenant).get(feature)
    if limit is not None and isinstance(limit, int) and count >= limit:
        raise HTTPException(402, f"the {tenant.plan} plan includes {limit} of these a month")


def tutoring_allowance(tenant, session: Session) -> int | None:
    """Tutor replies a month for the organization: 0 none, None unlimited."""
    p = plan(tenant)
    if tenant.plan in TEACHER_PLANS:
        return int(p["tutoring"])
    per = p.get("tutoring_per_student")
    if per is None:
        return None
    return int(per) * max(1, student_count(session, tenant.id))


def catalog() -> dict:
    return {"teacher_plans": TEACHER_PLANS, "institutional": INSTITUTIONAL, "implementation": IMPLEMENTATION}
