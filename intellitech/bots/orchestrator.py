"""Bot 1: master orchestrator. Routes work, enforces policy, waits for downstream confirmation, composes
the status reply, and escalates anything it cannot finish.

Routing is deterministic code. The model's classification picks from a fixed label set; it never
decides which systems are touched.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from intellitech import queue as q
from intellitech.bots.base import BotContext, handles
from intellitech.models import (
    Approval,
    ApprovalStatus,
    Document,
    EmailMessage,
    Job,
    JobStatus,
    StagedTransaction,
    utcnow,
)

BOT = "master"
TERMINAL = {JobStatus.succeeded, JobStatus.dead, JobStatus.cancelled}
DOC_CATEGORIES = {"receipts_or_statements", "vendor_invoice"}
MAX_WAIT = timedelta(hours=6)


@handles("orchestrator.route", BOT)
def route(ctx: BotContext) -> dict:
    p = ctx.payload
    email = ctx.session.get(EmailMessage, p["email_id"])
    categories: list[str] = p.get("categories", [])
    client = ctx.client(email.client_id)
    plan: list[str] = []
    notes: list[str] = []

    if "irs_correspondence" in categories:
        ctx.decide("irs.correspondence")
        ctx.create_task("irs_review", f"URGENT: IRS correspondence from {email.sender}: {email.subject}",
                        client_id=email.client_id, assignee=client.assigned_accountant if client else None,
                        detail={"email_id": email.id})
        plan.append("irs_review_task")

    if client is None:
        # No verified client: touch no records, file nothing, and hand to staff.
        ctx.create_task("identify_sender", f"Unverified sender {email.sender}: {email.subject}",
                        detail={"email_id": email.id, "categories": categories})
        ctx.audit("route.unverified_sender", "email", email.id)
        return {"plan": plan + ["identify_sender_task"], "client_verified": False}

    if "financial_advice" in categories:
        ctx.decide("tax.advice")
        ctx.create_task("accountant_review", f"Advice question from {client.name}: {email.subject}",
                        assignee=client.assigned_accountant, detail={"email_id": email.id})
        notes.append(f"{client.assigned_accountant or 'Your accountant'} will reply to your question personally.")
        plan.append("accountant_review_task")

    if DOC_CATEGORIES & set(categories) or p.get("attachments"):
        for att in p.get("attachments", []):
            ctx.enqueue("document.process", "document",
                        {"email_id": email.id, "attachment_index": att["index"], "filename": att["filename"]},
                        key=f"doc:{email.id}:{att['index']}", client_id=client.id)
            plan.append(f"document.process:{att['filename']}")
        if not p.get("attachments") and DOC_CATEGORIES & set(categories):
            notes.append("We did not find any attachments on your email; please resend the documents.")

    if "appointment_request" in categories:
        ctx.enqueue("secretary.propose_meeting", "secretary", {"email_id": email.id},
                    key=f"meet:{email.id}", client_id=client.id)
        plan.append("secretary.propose_meeting")

    if "missing_documents" in categories:
        ctx.enqueue("secretary.missing_documents", "secretary", {"email_id": email.id},
                    key=f"missing:{email.id}", client_id=client.id)
        plan.append("secretary.missing_documents")

    sensitive = False
    if "tax_return_status" in categories:
        if client.approved_return_status:
            notes.append(f"Tax return status: {client.approved_return_status}")
            sensitive = True
        else:
            ctx.create_task("return_status", f"{client.name} asked for tax return status",
                            assignee=client.assigned_accountant, detail={"email_id": email.id})
            notes.append("We are confirming the status of your return and will update you shortly.")
        plan.append("tax_return_status")

    if not plan:
        ctx.create_task("review_email", f"Review email from {client.name}: {email.subject}",
                        assignee=client.assigned_accountant, detail={"email_id": email.id})
        plan.append("review_email_task")

    ctx.enqueue("orchestrator.finalize", BOT, {
        "email_id": email.id, "notes": notes, "sensitive": sensitive,
        "requested_items": p.get("requested_items", []), "started_at": utcnow().isoformat(),
    }, key=f"finalize:{email.id}", client_id=client.id, delay_seconds=0, priority=8)
    ctx.audit("route.planned", "email", email.id, plan=plan)
    return {"plan": plan}


def _workflow_jobs(ctx: BotContext) -> list[Job]:
    return list(ctx.session.scalars(select(Job).where(
        Job.tenant_id == ctx.tenant_id, Job.correlation_id == ctx.job.correlation_id, Job.id != ctx.job.id)))


@handles("orchestrator.finalize", BOT)
def finalize(ctx: BotContext) -> dict:
    """Wait until every downstream job in this request is confirmed, run the monitoring check, then
    compose the client's status reply from verified facts only."""
    from datetime import datetime

    jobs = _workflow_jobs(ctx)
    waiting = [j for j in jobs if j.status not in TERMINAL and not j.type.startswith("email.")]
    started = datetime.fromisoformat(ctx.payload["started_at"])
    timed_out = utcnow() - started > MAX_WAIT
    if waiting and not timed_out:
        raise q.Reschedule(5, f"waiting on {len(waiting)} job(s)")

    monitor = next((j for j in jobs if j.type == "monitoring.check_workflow"), None)
    if monitor is None:
        ctx.enqueue("monitoring.check_workflow", "monitoring", {"correlation_id": ctx.job.correlation_id},
                    key=f"monitor:{ctx.job.correlation_id}", priority=4)
        raise q.Reschedule(1, "monitoring check queued", keep_changes=True)
    if monitor.status not in TERMINAL and not timed_out:
        raise q.Reschedule(3, "waiting on monitoring check")

    email = ctx.session.get(EmailMessage, ctx.payload["email_id"])
    facts = _facts(ctx, email, jobs)
    facts += ctx.payload.get("notes", [])
    if timed_out:
        ctx.create_task("workflow_timeout", f"Request from {email.sender} did not finish within {MAX_WAIT}",
                        detail={"waiting": [j.id for j in waiting]})
        facts.append("Some items are still being processed; we will follow up once they are complete.")

    dead = [j for j in jobs if j.status == JobStatus.dead]
    if dead:
        ctx.audit("workflow.has_failures", "email", email.id, dead_jobs=[j.id for j in dead])

    ctx.enqueue("email.prepare_reply", "email", {
        "email_id": email.id, "facts": facts, "sensitive": bool(ctx.payload.get("sensitive")),
    }, key=f"reply:{email.id}", priority=5)
    ctx.audit("workflow.finalized", "email", email.id, facts=len(facts), dead_jobs=len(dead))
    return {"facts": facts, "dead_jobs": [j.id for j in dead]}


def _facts(ctx: BotContext, email: EmailMessage, jobs: list[Job]) -> list[str]:
    facts: list[str] = []
    docs = list(ctx.session.scalars(select(Document).where(Document.source_email_id == email.id)))
    dup_jobs = [j for j in jobs if j.type == "document.process" and (j.result or {}).get("duplicate")]
    filed = [d for d in docs if d.status in ("filed", "extracted")]
    review = [d for d in docs if d.status == "needs_review"]
    rejected = [j for j in jobs if j.type == "document.process" and (j.result or {}).get("rejected")]
    if filed:
        facts.append(f"We received and securely filed {len(filed)} document(s): "
                     + ", ".join(d.filename for d in filed) + ".")
    if dup_jobs:
        facts.append(f"{len(dup_jobs)} document(s) had already been received earlier, so we did not file them twice.")
    if review:
        facts.append(f"{len(review)} document(s) need a closer look by our team: " + ", ".join(d.filename for d in review) + ".")
    if rejected:
        names = ", ".join((j.result or {}).get("filename", "file") for j in rejected)
        facts.append(f"We could not accept {names}; please send it as a PDF, CSV or image.")

    doc_ids = [d.id for d in docs]
    if doc_ids:
        txns = list(ctx.session.scalars(select(StagedTransaction).where(StagedTransaction.document_id.in_(doc_ids))))
        if txns:
            facts.append(f"{len(txns)} transaction(s) were added to your bookkeeping workpapers for review.")
        recon = next((j for j in jobs if j.type == "accounting.reconcile" and j.status == JobStatus.succeeded), None)
        if recon and recon.result:
            r = recon.result
            if r.get("matched"):
                facts.append(f"{r['matched']} bank transaction(s) were matched to receipts.")
            if r.get("unmatched_bank"):
                facts.append(f"{r['unmatched_bank']} bank transaction(s) have no receipt yet; we will list them for you.")
        pending = ctx.session.scalars(select(Approval).where(
            Approval.tenant_id == ctx.tenant_id, Approval.status == ApprovalStatus.pending,
            Approval.action.in_(["transaction.categorize_uncertain", "accounting.post"]))).all()
        pending = [a for a in pending if a.payload.get("correlation_id") == ctx.job.correlation_id]
        if pending:
            facts.append("Your accountant is reviewing the proposed expense updates before they are recorded.")

    meet = next((j for j in jobs if j.type == "secretary.propose_meeting" and j.status == JobStatus.succeeded), None)
    if meet and meet.result and meet.result.get("slots"):
        facts.append("Available meeting times: " + "; ".join(meet.result["slots"])
                     + ". Reply with the one that suits you and we will send an invite.")
    elif meet:
        facts.append("We will send you meeting options shortly.")

    missing = next((j for j in jobs if j.type == "secretary.missing_documents" and j.status == JobStatus.succeeded), None)
    if missing and missing.result and missing.result.get("missing"):
        facts.append("We still need: " + ", ".join(missing.result["missing"]) + ".")
    return facts
