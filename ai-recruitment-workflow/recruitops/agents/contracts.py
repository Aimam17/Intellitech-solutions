"""Contracts and finance agent: invoices and supplier bills from approved weeks, and the daily reserve check."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select

from recruitops.agents.base import AgentContext, handles
from recruitops.models import Task, Timesheet


@handles("contracts.invoice", "contracts")
def invoice(ctx: AgentContext) -> dict:
    from recruitops.contracts import invoice_timesheet

    ts = ctx.owned(Timesheet, ctx.payload["timesheet_id"])
    if ts is None:
        return {"skipped": "timesheet not found"}
    return invoice_timesheet(ctx.session, ts)


@handles("contracts.reserve_check", "contracts")
def reserve_check(ctx: AgentContext) -> dict:
    """Flags a projected shortfall on the founder dashboard (one task a day). It never moves money."""
    from recruitops.contracts import reserve, usd

    r = reserve(ctx.session, ctx.tenant_id)
    if not r["cash_entered"] or r["shortfall_cents"] <= 0:
        return {"shortfall": "0.00", "cash_entered": r["cash_entered"]}
    title = f"Cash reserve shortfall projected ({date.today():%Y-%m-%d})"
    if ctx.session.scalar(select(Task.id).where(Task.tenant_id == ctx.tenant_id, Task.kind == "reserve_shortfall",
                                                Task.title == title)) is None:
        ctx.session.add(Task(tenant_id=ctx.tenant_id, kind="reserve_shortfall", title=title,
                             detail={"shortfall": usd(r["shortfall_cents"]),
                                     "next_month_obligations": usd(r["next_month_obligations_cents"]),
                                     "cash_after_payments": usd(r["cash_after_payments_cents"])}))
    return {"shortfall": usd(r["shortfall_cents"])}
