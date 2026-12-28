"""Attribution, funnel and unit metrics (proposal sections 06-07).

Attribution connects CRM, analytics and payments through campaign codes (utm_campaign = Campaign.code):
* a revenue event that carries a campaign code is credited to that campaign;
* otherwise the contact's touches within the attribution window before the event decide: ``last_touch`` (default)
  or ``first_touch``;
* revenue with no qualifying touch is "unattributed" and shown as such.

Revenue/spend is not profit or causal lift. Comparisons below the minimum sample sizes are labelled "too early to
tell", and recommendations are suggestions a person decides on; spend is never shifted automatically.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mktflow.config import get_settings
from mktflow.models import (
    Approval,
    ApprovalStatus,
    Campaign,
    Event,
    Job,
    JobStatus,
    Lead,
    Meeting,
    Proposal,
    Spend,
    Subscription,
    Tenant,
    Touch,
)

REVENUE_EVENTS = ("sale.completed", "subscription.started", "subscription.renewed")
QUALIFIED_STAGES = {"qualified", "outreach_approved", "contacted", "responded", "demo_booked", "proposal_sent", "negotiation",
                    "closed_won", "retention"}
D0 = Decimal("0")


def _day_after(end: datetime):
    """Spend is per day: a period ending mid-day includes that day; one ending at midnight does not."""
    return end.date() if end.time() == datetime.min.time() else end.date() + timedelta(days=1)


def _money(x) -> Decimal:
    return Decimal(str(x or 0)).quantize(Decimal("0.01"))


def campaign_channels(session: Session, tenant_id: str) -> dict[str, tuple[str, str]]:
    """code -> (campaign id, primary channel)."""
    return {c.code: (c.id, (c.channels or ["other"])[0]) for c in session.scalars(select(Campaign).where(Campaign.tenant_id == tenant_id))}


def attribute(session: Session, tenant_id: str, start: datetime, end: datetime, model: str = "last_touch") -> list[dict]:
    """One row per revenue event in [start, end): amount, campaign code, channel, how it was attributed."""
    window = timedelta(days=get_settings().attribution_window_days)
    codes = campaign_channels(session, tenant_id)
    out = []
    for ev in session.scalars(select(Event).where(Event.tenant_id == tenant_id, Event.type.in_(REVENUE_EVENTS),
                                                  Event.occurred_at >= start, Event.occurred_at < end)):
        code, how = ev.campaign_code if ev.campaign_code in codes else None, "campaign code on the event"
        if code is None and ev.contact_id:
            touches = list(session.scalars(select(Touch).where(
                Touch.tenant_id == tenant_id, Touch.contact_id == ev.contact_id, Touch.campaign_code.is_not(None),
                Touch.occurred_at <= ev.occurred_at, Touch.occurred_at >= ev.occurred_at - window).order_by(Touch.occurred_at)))
            touches = [t for t in touches if t.campaign_code in codes]
            if touches:
                code, how = (touches[-1] if model == "last_touch" else touches[0]).campaign_code, model.replace("_", " ")
        channel = codes[code][1] if code else (ev.channel or "unattributed")
        out.append({"event_id": ev.id, "type": ev.type, "amount": _money(ev.amount), "campaign_code": code,
                    "channel": channel if code else "unattributed", "how": how if code else "no touch in window"})
    return out


def _lead_channel(lead: Lead, by_id: dict[str, str]) -> str:
    return by_id.get(lead.campaign_id or "", "unattributed" if lead.source != "inbound" else "direct / organic")


def channel_report(session: Session, tenant_id: str, start: datetime, end: datetime, model: str = "last_touch") -> dict:
    s = get_settings()
    by_id = {cid: ch for cid, ch in campaign_channels(session, tenant_id).values()}
    rows: dict[str, dict] = defaultdict(lambda: {"spend": D0, "revenue": D0, "leads": 0, "qualified": 0, "demos": 0, "customers": 0})
    for sp in session.scalars(select(Spend).where(Spend.tenant_id == tenant_id, Spend.day >= start.date(), Spend.day < _day_after(end))):
        rows[sp.channel]["spend"] += _money(sp.amount)
    for a in attribute(session, tenant_id, start, end, model):
        rows[a["channel"]]["revenue"] += a["amount"]
    leads = list(session.scalars(select(Lead).where(Lead.tenant_id == tenant_id, Lead.created_at >= start, Lead.created_at < end)))
    for ld in leads:
        r = rows[_lead_channel(ld, by_id)]
        r["leads"] += 1
        r["qualified"] += ld.stage in QUALIFIED_STAGES or (ld.score or 0) >= 60
        r["customers"] += ld.stage in ("closed_won", "retention")
    lead_ch = {ld.id: _lead_channel(ld, by_id) for ld in session.scalars(select(Lead).where(Lead.tenant_id == tenant_id))}
    for m in session.scalars(select(Meeting).where(Meeting.tenant_id == tenant_id, Meeting.created_at >= start, Meeting.created_at < end)):
        rows[lead_ch.get(m.lead_id or "", "unattributed")]["demos"] += 1
    table, totals = [], {"spend": D0, "revenue": D0, "leads": 0, "qualified": 0, "demos": 0, "customers": 0}
    for ch, r in sorted(rows.items()):
        for k in totals:
            totals[k] += r[k]
        table.append({"channel": ch, **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in r.items()},
                      **_ratios(r, s)})
    return {"period": {"start": start.isoformat(), "end": end.isoformat()}, "model": model,
            "window_days": s.attribution_window_days, "channels": table,
            "totals": {**{k: (str(v) if isinstance(v, Decimal) else v) for k, v in totals.items()}, **_ratios(totals, s)},
            "note": "Revenue/spend is not profit or causal lift. Small samples are noisy; delayed conversions arrive later."}


def _ratios(r: dict, s) -> dict:
    spend, rev = r["spend"], r["revenue"]
    early = r["leads"] < s.min_sample_leads or r["customers"] < s.min_sample_customers
    return {"cost_per_lead": str(_money(spend / r["leads"])) if r["leads"] and spend else None,
            "qualified_rate": round(r["qualified"] / r["leads"], 4) if r["leads"] else None,
            "cac": str(_money(spend / r["customers"])) if r["customers"] and spend else None,
            "revenue_per_spend": round(float(rev / spend), 2) if spend else None,
            "sample": "too early to tell" if early else "ok"}


def kpis(session: Session, tenant_id: str, start: datetime, end: datetime) -> dict:
    rep = channel_report(session, tenant_id, start, end)
    tot = rep["totals"]
    props = list(session.scalars(select(Proposal).where(Proposal.tenant_id == tenant_id, Proposal.decided_at >= start,
                                                        Proposal.decided_at < end)))
    won = [p for p in props if p.status == "won"]
    closed = list(session.scalars(select(Lead).where(Lead.tenant_id == tenant_id, Lead.stage == "closed_won",
                                                     Lead.closed_at >= start, Lead.closed_at < end)))
    cycle = [(ld.closed_at - ld.created_at).days for ld in closed if ld.closed_at]
    subs = list(session.scalars(select(Subscription).where(Subscription.tenant_id == tenant_id)))
    active_at_start = [x for x in subs if x.started_at < start and (x.cancelled_at is None or x.cancelled_at >= start)]
    churned = [x for x in active_at_start if x.cancelled_at and start <= x.cancelled_at < end]
    mrr = sum((_money(x.mrr) for x in subs if x.status in ("active", "trialing")), D0)
    new_mrr = sum((_money(x.mrr) for x in subs if start <= x.started_at < end), D0)
    churn = len(churned) / len(active_at_start) if active_at_start else None
    active = [x for x in subs if x.status == "active"]
    arpa = (mrr / len(active)) if active else None
    margin = Decimal(str(session.get(Tenant, tenant_id).profile.get("gross_margin", 0.75)))
    ltv = _money(arpa * margin / Decimal(str(churn))) if arpa and churn else None
    backlog = session.scalar(select(func.count(Approval.id)).where(Approval.tenant_id == tenant_id,
                                                                   Approval.status == ApprovalStatus.pending)) or 0
    jobs = dict(session.execute(select(Job.status, func.count()).where(Job.tenant_id == tenant_id, Job.updated_at >= start)
                                .group_by(Job.status)).all())
    done = sum(jobs.values()) or 0
    return {"period": rep["period"], "attributed_revenue": tot["revenue"], "marketing_expense": tot["spend"],
            "leads": tot["leads"], "qualified_leads": tot["qualified"], "demos_booked": tot["demos"],
            "new_customers": tot["customers"], "cost_per_lead": tot["cost_per_lead"], "cac": tot["cac"],
            "revenue_per_spend": tot["revenue_per_spend"], "qualified_rate": tot["qualified_rate"],
            "proposal_win_rate": round(len(won) / len(props), 4) if props else None,
            "sales_cycle_days": round(sum(cycle) / len(cycle), 1) if cycle else None,
            "mrr": str(mrr), "new_mrr": str(new_mrr), "churn_rate": round(churn, 4) if churn is not None else None,
            "ltv": str(ltv) if ltv else None, "approval_backlog": backlog,
            "agent_failure_rate": round((jobs.get(JobStatus.dead, 0) + jobs.get(JobStatus.failed, 0)) / done, 4) if done else None,
            "channels": rep["channels"], "note": rep["note"]}


def portfolio(session: Session, tenants: list[Tenant], start: datetime, end: datetime) -> dict:
    rows, tot = [], {"revenue": D0, "spend": D0, "leads": 0, "qualified": 0, "demos": 0, "customers": 0}
    for t in tenants:
        r = channel_report(session, t.id, start, end)["totals"]
        rows.append({"tenant_id": t.id, "business": t.name, "revenue": r["revenue"], "spend": r["spend"], "leads": r["leads"],
                     "qualified": r["qualified"], "demos": r["demos"], "customers": r["customers"], "paused": t.paused})
        for k in tot:
            tot[k] += Decimal(r[k]) if k in ("revenue", "spend") else r[k]
    return {"businesses": rows, "totals": {k: str(v) if isinstance(v, Decimal) else v for k, v in tot.items()},
            "cost_per_lead": str(_money(tot["spend"] / tot["leads"])) if tot["leads"] and tot["spend"] else None,
            "revenue_per_spend": round(float(tot["revenue"] / tot["spend"]), 2) if tot["spend"] else None}


def monthly_trend(session: Session, tenant_ids: list[str], months: int, end: datetime) -> list[dict]:
    out = []
    first = end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    starts = []
    for _ in range(months):
        starts.insert(0, first)
        first = (first - timedelta(days=1)).replace(day=1)
    for i, st in enumerate(starts):
        en = starts[i + 1] if i + 1 < len(starts) else end
        rev = spend = D0
        for tid in tenant_ids:
            rev += sum((a["amount"] for a in attribute(session, tid, st, en)), D0)
            spend += _money(session.scalar(select(func.coalesce(func.sum(Spend.amount), 0)).where(
                Spend.tenant_id == tid, Spend.day >= st.date(), Spend.day < _day_after(en))))
        out.append({"month": st.strftime("%Y-%m"), "revenue": str(rev), "spend": str(spend)})
    return out


def recommendations(report: dict) -> list[dict]:
    """Suggestions for a person to decide on. Never applied automatically."""
    rows = [r for r in report["channels"] if r["channel"] not in ("unattributed",)]
    ready = [r for r in rows if r["sample"] == "ok" and r["revenue_per_spend"] is not None]
    out = []
    if not ready:
        out.append({"kind": "too_early", "title": "Too early to compare channels",
                    "body": "No channel has enough leads and customers yet. Keep tests running at their approved caps.",
                    "evidence": {"channels": [{"channel": r["channel"], "leads": r["leads"], "customers": r["customers"]} for r in rows]}})
        return out
    best = max(ready, key=lambda r: r["revenue_per_spend"])
    worst = min(ready, key=lambda r: r["revenue_per_spend"])
    if best is not worst:
        out.append({"kind": "budget", "title": f"Consider testing more budget on {best['channel']}",
                    "body": f"{best['channel']} returned {best['revenue_per_spend']}x revenue per dollar spent against "
                            f"{worst['revenue_per_spend']}x for {worst['channel']} in this period. Before shifting budget, check "
                            "customer quality, margin, delayed conversions and attribution uncertainty; any change stays within "
                            "the approved caps and needs approval.",
                    "evidence": {"best": best, "worst": worst, "model": report["model"]}})
    for r in ready:
        if r["qualified_rate"] is not None and r["qualified_rate"] < 0.15:
            out.append({"kind": "test", "title": f"Low qualified rate on {r['channel']}",
                        "body": "Fewer than 15% of leads qualify. Review the audience selector and ICP filters before adding spend.",
                        "evidence": r})
    return out
