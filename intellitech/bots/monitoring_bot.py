"""Bot 6: monitoring, QA & compliance. Checks each request for completeness and duplicates, produces the
daily metrics, watches the model budget, and escalates exceptions to the master and firm management."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from intellitech.bots.base import BotContext, handles
from intellitech.models import (
    Approval,
    ApprovalStatus,
    AuditEvent,
    Document,
    EmailMessage,
    FollowUpTask,
    Job,
    JobStatus,
    LlmUsage,
    StagedTransaction,
    utcnow,
)

BOT = "monitoring"

# Minutes of staff time a completed task replaces. Estimates to calibrate against the pilot baseline.
MINUTES_SAVED = {"email.triage": 3, "document.process": 5, "accounting.stage_document": 4,
                 "accounting.reconcile": 10, "secretary.propose_meeting": 5, "email.prepare_reply": 4}


def find_duplicate_transactions(session, tenant_id: str, client_id: str | None = None) -> list[list[str]]:
    """Same client, source type, vendor, date and amount from different documents."""
    stmt = select(StagedTransaction).where(StagedTransaction.tenant_id == tenant_id)
    if client_id:
        stmt = stmt.where(StagedTransaction.client_id == client_id)
    groups: dict[tuple, list[str]] = {}
    for t in session.scalars(stmt):
        if t.source == "bank":
            continue
        key = (t.client_id, t.source, t.vendor.lower().strip(), t.txn_date, t.amount)
        groups.setdefault(key, []).append(t.id)
    return [ids for ids in groups.values() if len(ids) > 1]


@handles("monitoring.check_workflow", BOT)
def check_workflow(ctx: BotContext) -> dict:
    cid = ctx.payload["correlation_id"]
    jobs = list(ctx.session.scalars(select(Job).where(Job.tenant_id == ctx.tenant_id, Job.correlation_id == cid)))
    dead = [j for j in jobs if j.status == JobStatus.dead]
    doc_jobs = [j for j in jobs if j.type == "document.process"]
    duplicate_docs = [j for j in doc_jobs if (j.result or {}).get("duplicate")]
    doc_ids = [(j.result or {}).get("document_id") for j in doc_jobs if (j.result or {}).get("document_id")]
    review_docs = list(ctx.session.scalars(select(Document).where(Document.id.in_(doc_ids),
                                                                  Document.status == "needs_review"))) if doc_ids else []
    dup_txns = find_duplicate_transactions(ctx.session, ctx.tenant_id, ctx.job.client_id)
    issues = []
    if dead:
        issues.append(f"{len(dead)} failed job(s): {', '.join(sorted({j.type for j in dead}))}")
    if review_docs:
        issues.append(f"{len(review_docs)} document(s) need review")
    if dup_txns:
        issues.append(f"{len(dup_txns)} possible duplicate transaction group(s)")
    if issues:
        ctx.create_task("workflow_escalation", "Monitoring: " + "; ".join(issues),
                        detail={"correlation_id": cid, "dead_jobs": [j.id for j in dead], "duplicates": dup_txns})
        ctx.audit("monitoring.escalated", issues=issues)
    return {"complete": not dead, "issues": issues, "duplicate_documents": len(duplicate_docs),
            "duplicate_transaction_groups": len(dup_txns)}


def daily_metrics(session, tenant_id: str, since: datetime | None = None, budget_usd: float | None = None) -> dict:
    since = since or (utcnow() - timedelta(days=1))
    jobs = list(session.scalars(select(Job).where(Job.tenant_id == tenant_id, Job.updated_at >= since)))
    finished = [j for j in jobs if j.status in (JobStatus.succeeded, JobStatus.dead)]
    ok = [j for j in finished if j.status == JobStatus.succeeded]
    counts = Counter(j.type for j in ok)
    minutes = sum(MINUTES_SAVED.get(t, 0) * n for t, n in counts.items())
    cost = session.scalar(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(
        LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= since)) or 0
    month_start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_cost = session.scalar(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(
        LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= month_start)) or 0
    emails = session.scalar(select(func.count()).select_from(EmailMessage).where(
        EmailMessage.tenant_id == tenant_id, EmailMessage.received_at >= since))
    docs = session.scalar(select(func.count()).select_from(Document).where(
        Document.tenant_id == tenant_id, Document.created_at >= since))
    approvals_created = session.scalar(select(func.count()).select_from(Approval).where(
        Approval.tenant_id == tenant_id, Approval.created_at >= since))
    approvals_pending = session.scalar(select(func.count()).select_from(Approval).where(
        Approval.tenant_id == tenant_id, Approval.status == ApprovalStatus.pending))
    blocked = session.scalar(select(func.count()).select_from(AuditEvent).where(
        AuditEvent.tenant_id == tenant_id, AuditEvent.action == "action.blocked", AuditEvent.created_at >= since))
    return {
        "since": since.isoformat(),
        "emails_processed": emails,
        "documents_processed": docs,
        "jobs_finished": len(finished),
        "success_rate": round(len(ok) / len(finished), 4) if finished else None,
        "dead_letter_jobs": len(finished) - len(ok),
        "human_approvals_requested": approvals_created,
        "approvals_pending": approvals_pending,
        "blocked_actions": blocked,
        "estimated_staff_hours_recovered": round(minutes / 60, 1),
        "estimate_note": "Per-task minute estimates; calibrate against the pilot baseline.",
        "ai_cost_usd": str(Decimal(str(cost)).quantize(Decimal("0.01"))),
        "ai_cost_month_to_date_usd": str(Decimal(str(month_cost)).quantize(Decimal("0.01"))),
        "ai_budget_month_usd": budget_usd,
    }


@handles("monitoring.daily_report", BOT)
def daily_report(ctx: BotContext) -> dict:
    metrics = daily_metrics(ctx.session, ctx.tenant_id, budget_usd=ctx.settings.llm_monthly_budget_usd)
    overdue = ctx.session.scalars(select(FollowUpTask).where(
        FollowUpTask.tenant_id == ctx.tenant_id, FollowUpTask.status == "open",
        FollowUpTask.due_date < utcnow().date())).all()
    metrics["overdue_tasks"] = len(overdue)
    alerts = []
    if Decimal(metrics["ai_cost_month_to_date_usd"]) > Decimal(str(ctx.settings.llm_monthly_budget_usd)):
        alerts.append("AI spend is over the monthly budget")
    if metrics["dead_letter_jobs"]:
        alerts.append(f"{metrics['dead_letter_jobs']} job(s) in the dead-letter queue")
    if overdue:
        alerts.append(f"{len(overdue)} overdue follow-up(s)")
    if alerts:
        ctx.create_task("workflow_escalation", "Daily monitoring: " + "; ".join(alerts), detail=metrics)
    metrics["alerts"] = alerts
    ctx.audit("monitoring.daily_report", alerts=alerts)
    return metrics
