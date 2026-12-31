"""Lifecycle steps around the core pipeline: agreements (step 2), interview rescheduling (9), offers (10),
retention and satisfaction follow-ups (12), outreach follow-ups, usage billing and escalation."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from recruitops import templates
from recruitops.agents.base import AgentContext, NotAuthorized, handles
from recruitops.agents.communication import is_suppressed, queue_message, sender_name
from recruitops.auth import issue_portal_link
from recruitops.models import (
    Application,
    Approval,
    ApprovalStatus,
    Candidate,
    Employer,
    EmployerContact,
    FollowUp,
    Interview,
    Message,
    Placement,
    Requisition,
    Tenant,
    UsageRecord,
    utcnow,
)


# ------------------------------------------------------------------------------------------ step 2: agreement
@handles("employer.apply_agreement", "orchestrator")
def apply_agreement(ctx: AgentContext) -> dict:
    """Apply fee and terms exactly as the owner approved them (read from the approval record, not the job)."""
    ctx.require_authorization("employer.agreement")
    appr = ctx.session.get(Approval, ctx.payload["approval_id"])
    terms = appr.payload["terms"]
    emp = ctx.owned(Employer, appr.payload["employer_id"])
    if emp is None:
        raise NotAuthorized("employer.agreement", "employer not found")
    emp.fee_percent = Decimal(terms["fee_percent"])
    emp.guarantee_days = int(terms["guarantee_days"])
    emp.payment_terms_days = int(terms["payment_terms_days"])
    emp.agreement_ref = terms.get("agreement_ref")
    emp.agreement_signed_on = date.fromisoformat(terms["agreement_signed_on"]) if terms.get("agreement_signed_on") else None
    emp.agreement_status, emp.agreement_approved_by, emp.agreement_approved_at = "approved", appr.decided_by, utcnow()
    if emp.status == "prospect":
        emp.status = "active"
    ctx.audit("employer.agreement_applied", "employer", emp.id, **terms, approved_by=appr.decided_by)
    return {"employer_id": emp.id, "fee_percent": terms["fee_percent"]}


# ------------------------------------------------------------------------------------------ step 9: rescheduling
@handles("interview.reschedule", "interview")
def reschedule(ctx: AgentContext) -> dict:
    itv = ctx.owned(Interview, ctx.payload["interview_id"])
    if itv is None or itv.status not in ("proposed", "scheduled"):
        return {"skipped": "not reschedulable"}
    if itv.calendar_event_id:
        ctx.calendar.cancel_event(itv.calendar_event_id)
    itv.calendar_event_id, itv.start_at, itv.status = None, None, "proposed"
    itv.reschedule_count += 1
    app = ctx.session.get(Application, itv.application_id)
    req = ctx.session.get(Requisition, app.requisition_id)
    from recruitops.agents.assessment import _slots

    itv.proposed_slots = _slots(ctx, itv.duration_minutes)
    ctx.enqueue("communication.template", "communication",
                {"candidate_id": app.candidate_id, "template": "interview_rescheduled", "with_portal_link": True,
                 "values": {"role": req.title, "kind": itv.kind.replace("_", " ")},
                 "key": f"rescheduled:{itv.id}:{itv.reschedule_count}"},
                key=f"rescheduled-job:{itv.id}:{itv.reschedule_count}", candidate_id=app.candidate_id)
    ctx.audit("interview.rescheduled", "interview", itv.id, by=ctx.payload.get("by"), count=itv.reschedule_count)
    return {"slots": itv.proposed_slots}


# ------------------------------------------------------------------------------------------ step 12: follow-up
MILESTONES = (("day30", 30), ("day60", 60), ("day90", 90))


@handles("followup.sweep", "communication")
def followup_sweep(ctx: AgentContext) -> dict:
    """Retention check-ins and satisfaction requests at day 30/60/90 after the start date, and a guarantee-end
    confirmation for the recruiter. Each milestone runs once; missed milestones older than two weeks are skipped
    rather than sent late."""
    today = date.today()
    sent = 0
    placements = ctx.session.scalars(select(Placement).where(Placement.tenant_id == ctx.tenant_id,
                                                             Placement.status.in_(["accepted", "started"])))
    for pl in placements:
        due = [(m, pl.start_date + timedelta(days=d)) for m, d in MILESTONES]
        due.append(("guarantee_end", pl.guarantee_until))
        for milestone, on in due:
            if not (on <= today < on + timedelta(days=14)):
                continue
            if ctx.session.scalar(select(FollowUp.id).where(FollowUp.placement_id == pl.id, FollowUp.milestone == milestone)):
                continue
            ctx.session.add(FollowUp(tenant_id=ctx.tenant_id, placement_id=pl.id, milestone=milestone, due_on=on))
            ctx.session.flush()
            _checkin(ctx, pl, milestone, (on - pl.start_date).days)
            sent += 1
    return {"follow_ups": sent}


def _checkin(ctx: AgentContext, pl: Placement, milestone: str, days: int) -> None:
    app = ctx.session.get(Application, pl.application_id)
    req = ctx.session.get(Requisition, app.requisition_id)
    if milestone == "guarantee_end":
        ctx.create_task("guarantee_end", f"Guarantee period for {req.title} ends today: confirm the hire is still in role",
                        application_id=app.id, assignee=pl.recruiter, due=pl.guarantee_until,
                        detail={"placement_id": pl.id})
        return
    ctx.enqueue("communication.template", "communication",
                {"candidate_id": app.candidate_id, "template": "retention_checkin", "with_portal_link": True,
                 "values": {"role": req.title, "days": days}, "key": f"checkin:{pl.id}:{milestone}"},
                key=f"checkin-job:{pl.id}:{milestone}", candidate_id=app.candidate_id)
    agency = (ctx.tenant.branding or {}).get("display_name") or ctx.tenant.name
    for contact in ctx.session.scalars(select(EmployerContact).where(EmployerContact.employer_id == pl.employer_id)):
        if is_suppressed(ctx.session, ctx.tenant_id, contact.email):
            continue
        subject, body = templates.render("employer_checkin", contact_name=contact.name.split()[0], role=req.title,
                                         days=days, agency=agency, sender=sender_name(ctx),
                                         link=issue_portal_link(ctx.session, ctx.tenant_id, "employer_contact", contact.id))
        queue_message(ctx, to=contact.email, subject=subject, body=body, purpose="employer_checkin",
                      employer_contact_id=contact.id, key=f"employer-checkin:{pl.id}:{milestone}:{contact.id}")
    ctx.create_task("retention_checkin", f"{days}-day check-in for {req.title}", application_id=app.id,
                    assignee=pl.recruiter, due=date.today() + timedelta(days=3), detail={"placement_id": pl.id})


# ------------------------------------------------------------------------------------------ outreach follow-ups
@handles("communication.follow_up_sweep", "communication")
def outreach_follow_up(ctx: AgentContext) -> dict:
    """One polite follow-up after a first contact that got no reply. It is reviewed like first contact, and
    never sent to anyone who opted out or replied."""
    cutoff = utcnow() - timedelta(days=ctx.settings.outreach_follow_up_days)
    firsts = ctx.session.scalars(select(Message).where(Message.tenant_id == ctx.tenant_id, Message.purpose == "first_outreach",
                                                       Message.status == "sent", Message.sent_at <= cutoff,
                                                       Message.sent_at >= cutoff - timedelta(days=14)))
    drafted = 0
    for first in firsts:
        cand = ctx.owned(Candidate, first.candidate_id)
        if cand is None or cand.do_not_contact or is_suppressed(ctx.session, ctx.tenant_id, cand.email):
            continue
        replied = ctx.session.scalar(select(Message.id).where(Message.candidate_id == cand.id, Message.direction == "in",
                                                              Message.created_at >= first.sent_at).limit(1))
        followed = ctx.session.scalar(select(Message.id).where(Message.candidate_id == cand.id,
                                                               Message.purpose == "follow_up").limit(1))
        still_open = ctx.session.scalar(select(Application.id).where(Application.candidate_id == cand.id,
                                                                     Application.stage == "contacted").limit(1))
        if replied or followed or not still_open:
            continue
        app = ctx.session.get(Application, still_open)
        req = ctx.session.get(Requisition, app.requisition_id)
        subject, body = templates.render("outreach_follow_up", first_name=cand.first_name, role=req.title,
                                         sender=sender_name(ctx))
        queue_message(ctx, to=cand.email, subject=subject, body=body, purpose="follow_up", candidate_id=cand.id,
                      key=f"follow-up:{first.id}")
        drafted += 1
    return {"drafted": drafted}


# ------------------------------------------------------------------------------------------ usage billing
@handles("billing.report_usage", "orchestrator")
def report_usage(ctx: AgentContext) -> dict:
    """Report last month's metered units (TalentVerify, TalentAssess) to the agency's Stripe subscription as
    invoice items. Keys per agency, month and product make a retry harmless."""
    ctx.require_authorization("billing.report_usage")
    period = ctx.payload.get("period") or (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    rows = list(ctx.session.scalars(select(UsageRecord).where(UsageRecord.tenant_id == ctx.tenant_id,
                                                              UsageRecord.period == period,
                                                              UsageRecord.reported_at.is_(None))))
    if not rows:
        return {"reported": 0}
    tenant: Tenant = ctx.tenant
    if not tenant.stripe_customer_id:
        ctx.create_task("billing", f"Usage for {period} could not be billed: the agency has no Stripe customer",
                        detail={"period": period, "units": len(rows)})
        return {"reported": 0, "missing_customer": True}
    groups: dict[str, list[UsageRecord]] = defaultdict(list)
    for r in rows:
        groups[r.product].append(r)
    from recruitops.plans import PRODUCTS

    out = {}
    for product, items in groups.items():
        amount = sum((r.unit_price for r in items), Decimal(0))
        item_id = ctx.billing.usage_item(tenant.stripe_customer_id, amount,
                                         f"{PRODUCTS[product]['title']}: {len(items)} × {PRODUCTS[product]['unit']} ({period})",
                                         {"tenant_id": tenant.id, "product": product, "period": period},
                                         idempotency_key=f"usage:{tenant.id}:{period}:{product}")
        for r in items:
            r.reported_at, r.external_id = utcnow(), item_id
        out[product] = {"units": len(items), "amount": str(amount)}
    ctx.audit("billing.usage_reported", "tenant", tenant.id, period=period, **{k: v["amount"] for k, v in out.items()})
    return out


def stale_approvals(session, tenant_id: str, hours: int) -> int:
    return session.scalar(select(func.count(Approval.id)).where(
        Approval.tenant_id == tenant_id, Approval.status == ApprovalStatus.pending,
        Approval.created_at < utcnow() - timedelta(hours=hours))) or 0


# ------------------------------------------------------------------------------------------ CareerAI
@handles("careerai.resume_feedback", "communication")
def career_feedback(ctx: AgentContext) -> dict:
    """Advice for a CareerAI subscriber on their own résumé. Stored only on their subscription: recruiters never
    see it, and it is not evidence, a score or part of any application."""
    from recruitops.career import has_access
    from recruitops.models import CareerSubscription, Document
    from recruitops.redact import redact_text

    sub = ctx.owned(CareerSubscription, ctx.payload["subscription_id"])
    if not has_access(sub):
        return {"skipped": "no active subscription or trial"}
    cand = ctx.owned(Candidate, sub.candidate_id)
    doc = ctx.session.scalar(select(Document).where(Document.candidate_id == cand.id, Document.kind == "resume",
                                                    Document.scan_status == "clean", Document.text_key.is_not(None))
                             .order_by(Document.created_at.desc()).limit(1))
    if doc is None:
        return {"skipped": "no résumé text"}
    text = redact_text(ctx.store.get(doc.text_key).decode("utf-8", "replace"), names=[cand.first_name, cand.last_name])
    suggestions = ctx.llm.career_feedback(text[:30000])
    sub.feedback = [*(sub.feedback or [])[-9:], {"at": utcnow().isoformat(), "document_id": doc.id, "suggestions": suggestions}]
    return {"suggestions": len(suggestions)}
