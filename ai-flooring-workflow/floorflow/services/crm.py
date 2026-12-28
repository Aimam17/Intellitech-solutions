"""Flooring Command Center metrics (overview section 07), computed from the company's own records for a reporting
period, so the KPI tiles and the funnel reconcile (the overview's note: "reconcile by reporting period").

* Booked revenue: totals of proposals accepted in the period.
* Active projects: the company's projects and leads not yet completed or lost.
* New leads: leads and own inquiries created in the period.
* Outstanding proposals: latest sent or viewed proposal per project, any age, not yet decided or expired.
* Proposal conversion: of proposals sent in the period, the share accepted (so far).
* Estimated gross margin: on proposals accepted in the period, (overhead + markup) / pre-tax price; where job costs
  exist, the actual margin (price less recorded costs) is shown beside it.
* Funnel: of projects that entered the period as inquiries, how many reached measurement, design, proposal, acceptance.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from floorflow.models import DesignOption, Estimate, Installation, JobCost, Lead, Project, Proposal, RoomModel

ACTIVE_LEAD = ("new", "contacted", "site_visit", "proposal")
ACTIVE_STAGE = ("inquiry", "measuring", "designing", "estimating", "proposal", "accepted", "scheduled", "installing")


def company_project_ids(session: Session, tenant_id: str) -> list[str]:
    own = select(Project.id).where(Project.tenant_id == tenant_id)
    leads = select(Lead.project_id).where(Lead.tenant_id == tenant_id)
    return list(session.scalars(own.union(leads)))


def kpis(session: Session, tenant_id: str, start: datetime, end: datetime) -> dict:
    pids = company_project_ids(session, tenant_id)
    props = list(session.scalars(select(Proposal).where(Proposal.tenant_id == tenant_id)))
    est = {e.id: e for e in session.scalars(select(Estimate).where(Estimate.tenant_id == tenant_id))}
    accepted = [p for p in props if p.status == "accepted" and p.decided_at and start <= p.decided_at < end]
    booked = sum((est[p.estimate_id].total for p in accepted), Decimal(0))
    latest: dict[str, Proposal] = {}
    for p in sorted(props, key=lambda x: x.created_at):
        latest[p.project_id] = p
    outstanding = [p for p in latest.values() if p.status in ("sent", "viewed")]
    sent = [p for p in props if p.sent_at and start <= p.sent_at < end]
    conv = sum(1 for p in sent if p.status == "accepted") / len(sent) if sent else None
    margins, actual = [], []
    for p in accepted:
        e = est[p.estimate_id]
        t = e.totals or {}
        pre = Decimal(t.get("pre_tax", "0"))
        if pre:
            margins.append((Decimal(t.get("overhead", "0")) + Decimal(t.get("markup", "0"))) / pre)
            costs = session.scalar(select(func.coalesce(func.sum(JobCost.amount), 0)).where(JobCost.tenant_id == tenant_id,
                                                                                           JobCost.project_id == p.project_id))
            if costs:
                actual.append((pre - Decimal(str(costs))) / pre)
    active_projects = session.scalar(select(func.count()).select_from(Project).where(Project.tenant_id == tenant_id,
                                                                                    Project.stage.in_(ACTIVE_STAGE))) or 0
    active_leads = session.scalar(select(func.count()).select_from(Lead).where(Lead.tenant_id == tenant_id,
                                                                              Lead.status.in_(ACTIVE_LEAD))) or 0
    # won marketplace work stays active until its installation is completed
    done = select(Installation.project_id).where(Installation.tenant_id == tenant_id, Installation.status == "completed")
    active_leads += session.scalar(select(func.count()).select_from(Lead).where(Lead.tenant_id == tenant_id, Lead.status == "won",
                                                                               Lead.project_id.not_in(done))) or 0
    new_leads = (session.scalar(select(func.count()).select_from(Lead).where(Lead.tenant_id == tenant_id, Lead.created_at >= start,
                                                                            Lead.created_at < end)) or 0) + \
        (session.scalar(select(func.count()).select_from(Project).where(Project.tenant_id == tenant_id, Project.source == "contractor",
                                                                        Project.created_at >= start, Project.created_at < end)) or 0)
    return {"period": {"start": start.isoformat(), "end": end.isoformat()},
            "booked_revenue": str(booked.quantize(Decimal("0.01"))), "active_projects": active_projects + active_leads,
            "new_leads": new_leads,
            "outstanding_proposals": str(sum((est[p.estimate_id].total for p in outstanding), Decimal(0)).quantize(Decimal("0.01"))),
            "outstanding_count": len(outstanding),
            "proposal_conversion": round(conv, 4) if conv is not None else None, "proposals_sent": len(sent),
            "estimated_gross_margin": round(float(sum(margins) / len(margins)), 4) if margins else None,
            "actual_gross_margin": round(float(sum(actual) / len(actual)), 4) if actual else None,
            "funnel": funnel(session, tenant_id, pids, start, end)}


def funnel(session: Session, tenant_id: str, pids: list[str], start: datetime, end: datetime) -> dict:
    lead_dates = dict(session.execute(select(Lead.project_id, Lead.created_at).where(Lead.tenant_id == tenant_id)).all())
    own = dict(session.execute(select(Project.id, Project.created_at).where(Project.tenant_id == tenant_id)).all())
    entered = [pid for pid in pids if start <= (lead_dates.get(pid) or own.get(pid) or datetime.min) < end]
    if not entered:
        return {"inquiries": 0, "measurements": 0, "designs": 0, "proposals": 0, "accepted": 0}

    def having(model, *cond) -> int:
        return len(set(session.scalars(select(model.project_id).where(model.project_id.in_(entered), *cond))))

    return {"inquiries": len(entered), "measurements": having(RoomModel),
            "designs": having(DesignOption), "proposals": having(Proposal, Proposal.tenant_id == tenant_id, Proposal.sent_at.is_not(None)),
            "accepted": having(Proposal, Proposal.tenant_id == tenant_id, Proposal.status == "accepted")}


def project_rows(session: Session, tenant_id: str, limit: int = 50) -> list[dict]:
    """Recent projects with value and status for the command center table (no contact details)."""
    pids = company_project_ids(session, tenant_id)
    rows = []
    for p in session.scalars(select(Project).where(Project.id.in_(pids or [""])).order_by(Project.updated_at.desc()).limit(limit)):
        prop = session.scalar(select(Proposal).where(Proposal.tenant_id == tenant_id, Proposal.project_id == p.id)
                              .order_by(Proposal.created_at.desc()).limit(1))
        lead = session.scalar(select(Lead).where(Lead.tenant_id == tenant_id, Lead.project_id == p.id))
        value = session.get(Estimate, prop.estimate_id).total if prop else None
        status = prop.status.replace("_", " ") if prop else (lead.status if lead else p.stage)
        rows.append({"project_id": p.id, "title": p.title, "value": str(value) if value is not None else None, "status": status,
                     "source": lead.source if lead else p.source, "updated_at": p.updated_at})
    return rows

