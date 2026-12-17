"""Technology budget (proposal section 11): $300/month ceiling, alerts at 50/80/100%, pause nonessential work."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clipflow.shared import audit
from clipflow.shared.config import get_settings
from clipflow.shared.models import OperationalCost, ReviewTask, SystemFlag, utcnow

ALERT_LEVELS = (50, 80, 100)
PAUSE_FLAG = "budget_pause"


def record_cost(session: Session, category: str, amount: Decimal, candidate_id: str | None = None, **detail) -> None:
    session.add(OperationalCost(category=category, amount=Decimal(amount), candidate_id=candidate_id, detail=detail))


def month_spend(session: Session) -> Decimal:
    start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    total = session.scalar(select(func.coalesce(func.sum(OperationalCost.amount), 0))
                           .where(OperationalCost.at >= start, OperationalCost.category != "review"))
    return Decimal(str(total)).quantize(Decimal("0.01"))


def status(session: Session) -> dict:
    cap = Decimal(str(get_settings().monthly_tech_budget_usd))
    spent = month_spend(session)
    pct = float(spent / cap * 100) if cap else 100.0
    return {"cap_usd": str(cap), "spent_usd": str(spent), "pct": round(pct, 1),
            "alert_level": max([lvl for lvl in ALERT_LEVELS if pct >= lvl], default=0),
            "nonessential_paused": paused(session)}


def paused(session: Session) -> bool:
    flag = session.get(SystemFlag, PAUSE_FLAG)
    return bool(flag and flag.enabled)


def enforce(session: Session) -> dict:
    """Raise alerts once per level per month and pause nonessential jobs at 100%."""
    st = status(session)
    month = utcnow().strftime("%Y-%m")
    for lvl in ALERT_LEVELS:
        if st["pct"] >= lvl:
            key = f"budget_{lvl}_{month}"
            exists = session.scalar(select(ReviewTask).where(ReviewTask.kind == "budget_alert", ReviewTask.ref_id == key))
            if not exists:
                session.add(ReviewTask(kind="budget_alert", ref_type="budget", ref_id=key,
                                       title=f"Technology spend at {st['pct']}% of ${st['cap_usd']} ({month})", detail=st))
                audit.record(session, "bot:master", "budget.alert", "budget", key, level=lvl)
    flag = session.get(SystemFlag, PAUSE_FLAG) or SystemFlag(name=PAUSE_FLAG)
    should_pause = st["pct"] >= 100
    if flag.enabled != should_pause:
        flag.enabled = should_pause
        flag.reason = f"spend {st['pct']}% of cap" if should_pause else None
        flag.set_by = "bot:master"
        session.add(flag)
        audit.record(session, "bot:master", "budget.pause" if should_pause else "budget.resume", "budget", month)
    st["nonessential_paused"] = should_pause
    return st
