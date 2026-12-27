"""Submission, placement/billing, compliance and monitoring agents."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select

from recruitops import compliance, pipeline, providers
from recruitops.agents import lifecycle
from recruitops.agents.base import AgentContext, NotAuthorized, handles
from recruitops.agents.communication import queue_message, sender_name
from recruitops.auth import issue_portal_link
from recruitops.integrations.ats import SubmissionPackage
from recruitops.models import (
    AccessReview,
    Application,
    DataRequest,
    Document,
    Employer,
    EmployerContact,
    Job,
    JobStatus,
    LlmUsage,
    Membership,
    NoticeRecord,
    Placement,
    Requisition,
    StageEvent,
    Submission,
    Task,
    utcnow,
)

CENT = Decimal("0.01")


# ------------------------------------------------------------------------------------------ submission
@handles("submission.request_candidate_approval", "submission")
def request_candidate_approval(ctx: AgentContext) -> dict:
    sub = ctx.owned(Submission, ctx.payload["submission_id"])
    if sub is None or sub.status != "awaiting_candidate":
        return {"skipped": "not awaiting the candidate"}
    app = ctx.session.get(Application, sub.application_id)
    req = ctx.session.get(Requisition, app.requisition_id)
    emp = ctx.session.get(Employer, sub.employer_id)
    ctx.enqueue("communication.template", "communication",
                {"candidate_id": app.candidate_id, "template": "submission_approval", "with_portal_link": True,
                 "values": {"role": req.title, "employer": emp.name}, "key": f"sub-approval:{sub.id}"},
                key=f"sub-approval-job:{sub.id}", candidate_id=app.candidate_id)
    return {"requested": True}


@handles("submission.send", "submission")
def send_submission(ctx: AgentContext) -> dict:
    """Deliver the candidate to the employer's ATS or portal. Needs the recruiter's approval (checked here) and the
    candidate's recorded consent for this employer and role (checked here too, not just in the API)."""
    ctx.require_authorization("submission.send")
    sub = ctx.owned(Submission, ctx.payload["submission_id"])
    if sub is None:
        raise NotAuthorized("submission.send", "submission not found")
    if sub.status == "sent":
        return {"already_sent": sub.external_ids}
    app = ctx.session.get(Application, sub.application_id)
    req = ctx.session.get(Requisition, app.requisition_id)
    if not compliance.has_consent(ctx.session, app.candidate_id, f"submission:{req.id}"):
        raise NotAuthorized("submission.send", "the candidate has not approved this submission")
    cand = ctx.candidate(app.candidate_id)
    emp = ctx.session.get(Employer, sub.employer_id)
    if emp.agreement_status != "approved":
        raise NotAuthorized("submission.send", "the employer's fees and terms have not been approved")
    resume = ctx.session.scalar(select(Document).where(Document.candidate_id == cand.id, Document.kind == "resume",
                                                       Document.scan_status == "clean")
                                .order_by(Document.created_at.desc()).limit(1))
    pkg = SubmissionPackage(cand.first_name, cand.last_name, cand.email, cand.phone, cand.headline,
                            resume.filename if resume else None, ctx.store.get(resume.storage_key) if resume else None,
                            sub.summary, str((emp.ats_config or {}).get("jobs", {}).get(req.id, "")) or None)
    ats = providers.ats_for(emp, ctx.settings)
    sub.status = "sending"
    sub.external_ids = ats.submit(pkg, idempotency_key=f"submission:{sub.id}")
    sub.channel, sub.status, sub.sent_at = ats.channel, "sent", utcnow()
    pipeline.move(ctx.session, app, "submitted", f"user:{sub.recruiter_approved_by}", ctx.settings)
    for contact in ctx.session.scalars(select(EmployerContact).where(EmployerContact.employer_id == emp.id)):
        values = {"contact_name": contact.name.split()[0], "role": req.title,
                  "agency": (ctx.tenant.branding or {}).get("display_name") or ctx.tenant.name, "sender": sender_name(ctx),
                  "link": issue_portal_link(ctx.session, ctx.tenant_id, "employer_contact", contact.id)}
        from recruitops import templates

        subject, body = templates.render("employer_new_candidate", **values)
        queue_message(ctx, to=contact.email, subject=subject, body=body, purpose="status_update",
                      employer_contact_id=contact.id, key=f"employer-notify:{sub.id}:{contact.id}")
    ctx.audit("submission.sent", "submission", sub.id, channel=sub.channel)
    return {"external_ids": sub.external_ids}


# ------------------------------------------------------------------------------------------ placement & billing
def fee_for(base_salary: Decimal, fee_percent: Decimal) -> Decimal:
    return (base_salary * fee_percent / Decimal(100)).quantize(CENT, rounding=ROUND_HALF_UP)


@handles("placement.invoice", "billing")
def invoice(ctx: AgentContext) -> dict:
    ctx.require_authorization("placement.invoice")
    pl = ctx.owned(Placement, ctx.payload["placement_id"])
    if pl is None:
        raise NotAuthorized("placement.invoice", "placement not found")
    if pl.invoice_id:
        return {"already_invoiced": pl.invoice_id}
    emp = ctx.session.get(Employer, pl.employer_id)
    emp.stripe_customer_id = ctx.billing.ensure_customer(emp.name, emp.billing_email, {"employer_id": emp.id,
                                                                                       "tenant_id": ctx.tenant_id},
                                                         emp.stripe_customer_id)
    app = ctx.session.get(Application, pl.application_id)
    req = ctx.session.get(Requisition, app.requisition_id)
    res = ctx.billing.placement_invoice(emp.stripe_customer_id, pl.fee_amount,
                                        f"Placement fee: {req.title} ({pl.fee_percent}% of {pl.base_salary:,.2f}), "
                                        f"start {pl.start_date.isoformat()}", emp.payment_terms_days,
                                        {"placement_id": pl.id, "tenant_id": ctx.tenant_id},
                                        idempotency_key=f"placement-{pl.id}")
    pl.invoice_id, pl.invoice_status = res.invoice_id, res.status
    pl.invoice_due_on = date.today() + timedelta(days=emp.payment_terms_days)
    ctx.audit("placement.invoiced", "placement", pl.id, invoice=res.invoice_id, amount=str(pl.fee_amount))
    return {"invoice": res.invoice_id}


# ------------------------------------------------------------------------------------------ compliance
@handles("compliance.ai_notice", "compliance")
def ai_notice(ctx: AgentContext) -> dict:
    """Send the AI-use notice before any AI-assisted review, where the role's jurisdictions require one. Sets the
    date from which evidence extraction may run (NYC: 10 business days later)."""
    app = ctx.application()
    if app is None:
        return {"skipped": "not found"}
    req = ctx.session.get(Requisition, app.requisition_id)
    juris = req.jurisdictions or []
    if app.review_mode != "ai_assisted" or not compliance.notice_required(juris):
        return {"skipped": "no notice required"}
    if app.notice_sent_at:
        return {"already_sent": True}
    cand = ctx.candidate(app.candidate_id)
    link = issue_portal_link(ctx.session, ctx.tenant_id, "candidate", cand.id)
    agency = (ctx.tenant.branding or {}).get("display_name") or ctx.tenant.name
    wait = ctx.settings.aedt_notice_business_days if "NYC" in juris else 0
    body = compliance.ai_notice_text(agency, req.title, req.criteria, juris, link, wait)
    msg = queue_message(ctx, to=cand.email, subject=f"How we review applications for {req.title}", body=body,
                        purpose="notice", candidate_id=cand.id, key=f"notice:{app.id}")
    app.notice_sent_at = utcnow()
    app.ai_review_allowed_from = compliance.business_days_after(date.today(), wait) if wait else date.today()
    ctx.session.add(NoticeRecord(tenant_id=ctx.tenant_id, candidate_id=cand.id, application_id=app.id, kind="ai_use",
                                 jurisdictions=juris, content_version=compliance.NOTICE_VERSION, message_id=msg.id))
    return {"ai_review_allowed_from": app.ai_review_allowed_from.isoformat()}


@handles("compliance.adverse_explanation", "compliance")
def adverse_explanation(ctx: AgentContext) -> dict:
    """Draft the plain-language explanation after an adverse outcome; a lead approves it before it is sent."""
    app = ctx.application()
    if app is None or app.adverse_explanation_sent_at:
        return {"skipped": True}
    req = ctx.session.get(Requisition, app.requisition_id)
    cand = ctx.candidate(app.candidate_id)
    link = issue_portal_link(ctx.session, ctx.tenant_id, "candidate", cand.id, days=60)
    agency = (ctx.tenant.branding or {}).get("display_name") or ctx.tenant.name
    reason = pipeline.REJECTION_REASONS.get(app.rejection_reason or "", "the role's requirements").lower()
    body = compliance.adverse_explanation_text(agency, req.title, reason, link)
    msg = queue_message(ctx, to=cand.email, subject=f"Your application for {req.title}", body=body,
                        purpose="adverse_explanation", candidate_id=cand.id, key=f"explanation:{app.id}")
    return {"message_id": msg.id, "status": msg.status}


@handles("compliance.retention_sweep", "compliance")
def retention_sweep(ctx: AgentContext) -> dict:
    """Anonymize candidates with no activity for the retention period and no open application or talent-pool
    consent. Decision records (stage events, notices) stay for the legally required period."""
    from recruitops.models import Candidate

    cutoff = utcnow() - timedelta(days=ctx.settings.candidate_retention_days)
    open_stages = set(pipeline.STAGES) - {"rejected", "withdrawn", "placed"}
    done = 0
    for cand in ctx.session.scalars(select(Candidate).where(Candidate.tenant_id == ctx.tenant_id,
                                                            Candidate.anonymized_at.is_(None),
                                                            Candidate.last_activity_at < cutoff)).all():
        active = ctx.session.scalar(select(Application.id).where(Application.candidate_id == cand.id,
                                                                 Application.stage.in_(open_stages)).limit(1))
        if active or compliance.has_consent(ctx.session, cand.id, "talent_pool"):
            continue
        compliance.anonymize_candidate(ctx.session, cand, ctx.store, "agent:compliance", "retention period ended")
        done += 1
    return {"anonymized": done}


# ------------------------------------------------------------------------------------------ monitoring
@handles("monitoring.daily", "monitoring")
def daily(ctx: AgentContext) -> dict:
    today = date.today()
    since = utcnow() - timedelta(days=1)
    moves = dict(ctx.session.execute(select(StageEvent.to_stage, func.count()).where(
        StageEvent.tenant_id == ctx.tenant_id, StageEvent.created_at >= since).group_by(StageEvent.to_stage)).all())
    spend = ctx.month_spend()
    dead = ctx.session.scalar(select(func.count(Job.id)).where(Job.tenant_id == ctx.tenant_id, Job.status == JobStatus.dead))
    overdue_tasks = ctx.session.scalar(select(func.count(Task.id)).where(Task.tenant_id == ctx.tenant_id, Task.status == "open",
                                                                         Task.due_date < today))
    overdue_requests = ctx.session.scalar(select(func.count(DataRequest.id)).where(
        DataRequest.tenant_id == ctx.tenant_id, DataRequest.status == "open", DataRequest.due_on < today))
    overdue_explanations = ctx.session.scalar(select(func.count(Application.id)).where(
        Application.tenant_id == ctx.tenant_id, Application.adverse_explanation_due < today,
        Application.adverse_explanation_sent_at.is_(None)))
    guarantees = ctx.session.scalar(select(func.count(Placement.id)).where(
        Placement.tenant_id == ctx.tenant_id, Placement.status == "started", Placement.guarantee_until >= today,
        Placement.guarantee_until <= today + timedelta(days=14)))
    report = compliance.impact_ratios(ctx.session, ctx.tenant_id)
    bias_flags = compliance.low_impact_ratios(report, ctx.settings.impact_ratio_alert_threshold)
    if bias_flags:
        officers = list(ctx.session.scalars(select(Membership.email).where(Membership.tenant_id == ctx.tenant_id,
                                                                           Membership.compliance_officer.is_(True))))
        ctx.create_task("bias_review", "Impact ratio below threshold: review the screening stage",
                        assignee=officers[0] if officers else None, due=today + timedelta(days=7),
                        detail={"flags": bias_flags})
    stale = lifecycle.stale_approvals(ctx.session, ctx.tenant_id, ctx.settings.approval_escalation_hours)
    for issue, n in (("dead jobs", dead), ("overdue legal explanations", overdue_explanations),
                     ("overdue data requests", overdue_requests),
                     (f"approvals waiting more than {ctx.settings.approval_escalation_hours} hours", stale)):
        if n:
            ctx.create_task("ops", f"{n} {issue}", detail={"date": today.isoformat()})
    if dead or stale or overdue_explanations or bias_flags:  # escalate to the operators' Teams channel
        providers.alerts_for(ctx.settings).notify(
            f"RecruitOps daily check: {ctx.tenant.slug}",
            f"dead jobs {dead}; approvals waiting >{ctx.settings.approval_escalation_hours}h {stale}; overdue legal "
            f"explanations {overdue_explanations}; impact-ratio flags {len(bias_flags)}")
    last_review = ctx.session.scalar(select(func.max(AccessReview.completed_at)).where(AccessReview.tenant_id == ctx.tenant_id))
    open_review = ctx.session.scalar(select(AccessReview.id).where(AccessReview.tenant_id == ctx.tenant_id,
                                                                   AccessReview.status == "open"))
    access_review_due = not open_review and (last_review is None or
                                             last_review < utcnow() - timedelta(days=ctx.settings.access_review_days))
    if access_review_due:
        officers = list(ctx.session.scalars(select(Membership.email).where(Membership.tenant_id == ctx.tenant_id,
                                                                           Membership.compliance_officer.is_(True))))
        ctx.create_task("access_review", "Quarterly access review is due: confirm who has access and with which role",
                        assignee=officers[0] if officers else None, due=today + timedelta(days=14))
    calls = ctx.session.scalar(select(func.count(LlmUsage.id)).where(LlmUsage.tenant_id == ctx.tenant_id,
                                                                     LlmUsage.created_at >= since))
    return {"moves": moves, "llm_calls_24h": calls, "llm_spend_month": str(spend), "dead_jobs": dead,
            "overdue_tasks": overdue_tasks, "overdue_data_requests": overdue_requests,
            "overdue_explanations": overdue_explanations, "guarantees_ending_14d": guarantees, "bias_flags": bias_flags,
            "stale_approvals": stale, "access_review_due": access_review_due}
