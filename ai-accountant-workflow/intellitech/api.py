"""HTTP API and review dashboard.

Every route is scoped to a tenant. Production access sits behind SSO + MFA at the identity-aware
proxy (see README); ``INTELLITECH_API_KEY`` adds a shared-key check for the pilot.
"""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from intellitech import approvals as approvals_mod
from intellitech import audit, providers
from intellitech import queue as q
from intellitech.bots.accounting_bot import expense_summary, expense_summary_csv
from intellitech.bots.monitoring_bot import daily_metrics
from intellitech.config import get_settings
from intellitech.db import get_session, init_db
from intellitech.integrations.mail import Attachment, FakeMailProvider
from intellitech.models import (
    Approval,
    ApprovalStatus,
    AuditEvent,
    Client,
    Document,
    FollowUpTask,
    Job,
    JobStatus,
    StagedTransaction,
    Tenant,
)
from intellitech.storage import IntakeRejected, safe_name, sha256, validate_upload


def require_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = get_settings().api_key
    if expected and x_api_key != expected:
        raise HTTPException(401, "invalid API key")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Intellitech AI back office", version="0.1.0", lifespan=lifespan)
router = APIRouter(dependencies=[Depends(require_key)])


def tenant_or_404(session: Session, tenant_id: str) -> Tenant:
    t = session.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "tenant not found")
    return t


def owned(obj, tenant_id: str, what: str):
    if obj is None or obj.tenant_id != tenant_id:
        raise HTTPException(404, f"{what} not found")
    return obj


# ---- schemas ---------------------------------------------------------------------------------
class TenantIn(BaseModel):
    name: str
    slug: str = Field(pattern=r"^[a-z0-9-]{3,80}$")


class ClientIn(BaseModel):
    name: str
    email_addresses: list[str] = []
    verified: bool = False
    assigned_accountant: str | None = None


class ClientPatch(BaseModel):
    verified: bool | None = None
    email_addresses: list[str] | None = None
    assigned_accountant: str | None = None
    approved_return_status: str | None = None


class DecisionIn(BaseModel):
    approve: bool
    decided_by: str
    note: str | None = None
    overrides: dict | None = Field(default=None, description="e.g. {'category': 'Travel'} for a category review")


class InboundAttachment(BaseModel):
    filename: str
    mime_type: str
    data_base64: str


class InboundEmailIn(BaseModel):
    sender: str
    subject: str
    body: str
    attachments: list[InboundAttachment] = []


class TaskPatch(BaseModel):
    status: str = Field(pattern=r"^(open|done|cancelled)$")


# ---- routes ----------------------------------------------------------------------------------
@app.get("/health")
def health() -> dict:
    return {"ok": True}


@router.post("/tenants", status_code=201)
def create_tenant(body: TenantIn, s: Session = Depends(get_session)) -> dict:
    if s.scalar(select(Tenant).where(Tenant.slug == body.slug)):
        raise HTTPException(409, "slug taken")
    t = Tenant(name=body.name, slug=body.slug)
    s.add(t)
    s.flush()
    return {"id": t.id, "name": t.name, "slug": t.slug}


@router.post("/tenants/{tenant_id}/clients", status_code=201)
def create_client(tenant_id: str, body: ClientIn, s: Session = Depends(get_session)) -> dict:
    tenant_or_404(s, tenant_id)
    c = Client(tenant_id=tenant_id, name=body.name, email_addresses=[e.lower() for e in body.email_addresses],
               verified=body.verified, assigned_accountant=body.assigned_accountant)
    s.add(c)
    s.flush()
    audit.record(s, tenant_id, "user:api", "client.created", "client", c.id, verified=c.verified)
    return _client(c)


@router.patch("/tenants/{tenant_id}/clients/{client_id}")
def update_client(tenant_id: str, client_id: str, body: ClientPatch, s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Client, client_id), tenant_id, "client")
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(c, k, [e.lower() for e in v] if k == "email_addresses" else v)
    audit.record(s, tenant_id, "user:api", "client.updated", "client", c.id, fields=list(body.model_dump(exclude_none=True)))
    return _client(c)


@router.get("/tenants/{tenant_id}/clients")
def list_clients(tenant_id: str, s: Session = Depends(get_session)) -> list[dict]:
    tenant_or_404(s, tenant_id)
    return [_client(c) for c in s.scalars(select(Client).where(Client.tenant_id == tenant_id).order_by(Client.name))]


def _client(c: Client) -> dict:
    return {"id": c.id, "name": c.name, "email_addresses": c.email_addresses, "verified": c.verified,
            "assigned_accountant": c.assigned_accountant, "approved_return_status": c.approved_return_status}


@router.post("/tenants/{tenant_id}/email/poll", status_code=202)
def poll_mail(tenant_id: str, s: Session = Depends(get_session)) -> dict:
    tenant_or_404(s, tenant_id)
    job = q.enqueue(s, tenant_id=tenant_id, type="email.ingest", bot="email")
    return {"job_id": job.id}


@router.post("/tenants/{tenant_id}/email/simulate", status_code=202)
def simulate_inbound(tenant_id: str, body: InboundEmailIn, s: Session = Depends(get_session)) -> dict:
    """Local/pilot testing only: drop a message into the in-memory mailbox and poll it."""
    tenant_or_404(s, tenant_id)
    mail = providers.mail_for(tenant_id, get_settings())
    if not isinstance(mail, FakeMailProvider):
        raise HTTPException(400, "simulation is only available with the fake mail provider")
    atts = [Attachment(a.filename, a.mime_type, base64.b64decode(a.data_base64)) for a in body.attachments]
    msg = mail.deliver(body.sender, body.subject, body.body, atts)
    job = q.enqueue(s, tenant_id=tenant_id, type="email.ingest", bot="email")
    return {"message_id": msg.message_id, "job_id": job.id}


@router.post("/tenants/{tenant_id}/documents", status_code=202)
async def upload_document(tenant_id: str, client_id: str = Form(...), file: UploadFile = File(...),
                          s: Session = Depends(get_session)) -> dict:
    """Secure-portal intake: the file is checked, parked in storage, then processed by the document bot."""
    tenant_or_404(s, tenant_id)
    client = owned(s.get(Client, client_id), tenant_id, "client")
    if not client.verified:
        raise HTTPException(400, "client is not verified")
    data = await file.read()
    try:
        validate_upload(file.filename or "upload", file.content_type or "", data)
    except IntakeRejected as e:
        raise HTTPException(400, str(e)) from e
    digest = sha256(data)
    key = f"{tenant_id}/_incoming/{digest[:16]}_{safe_name(file.filename or 'upload')}"
    providers.store_for(get_settings()).put(key, data)
    job = q.enqueue(s, tenant_id=tenant_id, type="document.process", bot="document", client_id=client_id,
                    payload={"incoming_key": key, "filename": file.filename, "mime_type": file.content_type},
                    idempotency_key=f"upload:{digest}", correlation_id=q.new_correlation_id())
    return {"job_id": job.id, "correlation_id": job.correlation_id}


@router.get("/tenants/{tenant_id}/documents")
def list_documents(tenant_id: str, client_id: str | None = None, s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Document).where(Document.tenant_id == tenant_id).order_by(Document.created_at.desc())
    if client_id:
        stmt = stmt.where(Document.client_id == client_id)
    return [{"id": d.id, "client_id": d.client_id, "filename": d.filename, "doc_type": d.doc_type, "period": d.period,
             "status": d.status, "validation_errors": d.validation_errors, "extracted": d.extracted}
            for d in s.scalars(stmt.limit(500))]


@router.get("/tenants/{tenant_id}/jobs")
def list_jobs(tenant_id: str, status: JobStatus | None = None, correlation_id: str | None = None,
              s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Job).where(Job.tenant_id == tenant_id).order_by(Job.created_at.desc())
    if status:
        stmt = stmt.where(Job.status == status)
    if correlation_id:
        stmt = stmt.where(Job.correlation_id == correlation_id)
    return [_job(j) for j in s.scalars(stmt.limit(500))]


def _job(j: Job) -> dict:
    return {"id": j.id, "type": j.type, "bot": j.bot, "status": j.status.value, "attempts": j.attempts,
            "correlation_id": j.correlation_id, "client_id": j.client_id, "last_error": j.last_error,
            "result": j.result, "created_at": j.created_at.isoformat(), "updated_at": j.updated_at.isoformat()}


@router.post("/tenants/{tenant_id}/jobs/{job_id}/replay")
def replay_job(tenant_id: str, job_id: str, actor: str = Query(...), s: Session = Depends(get_session)) -> dict:
    job = owned(s.get(Job, job_id), tenant_id, "job")
    if job.status != JobStatus.dead:
        raise HTTPException(409, "only dead-letter jobs can be replayed")
    q.requeue_dead(s, job, f"user:{actor}")
    return _job(job)


@router.get("/tenants/{tenant_id}/workflows/{correlation_id}")
def workflow(tenant_id: str, correlation_id: str, s: Session = Depends(get_session)) -> dict:
    jobs = list(s.scalars(select(Job).where(Job.tenant_id == tenant_id, Job.correlation_id == correlation_id)
                          .order_by(Job.created_at)))
    if not jobs:
        raise HTTPException(404, "workflow not found")
    pending_approvals = [a.id for a in s.scalars(select(Approval).where(
        Approval.tenant_id == tenant_id, Approval.status == ApprovalStatus.pending)) if
        a.payload.get("correlation_id") == correlation_id]
    open_jobs = [j for j in jobs if j.status not in (JobStatus.succeeded, JobStatus.dead, JobStatus.cancelled)]
    # Complete only when every job is confirmed and no human decision is outstanding.
    state = "complete" if not open_jobs and not pending_approvals else (
        "awaiting_approval" if pending_approvals and not open_jobs else "in_progress")
    if any(j.status == JobStatus.dead for j in jobs):
        state = "needs_attention"
    return {"correlation_id": correlation_id, "state": state, "pending_approvals": pending_approvals,
            "jobs": [_job(j) for j in jobs]}


@router.get("/tenants/{tenant_id}/approvals")
def list_approvals(tenant_id: str, status: ApprovalStatus = ApprovalStatus.pending,
                   s: Session = Depends(get_session)) -> list[dict]:
    rows = s.scalars(select(Approval).where(Approval.tenant_id == tenant_id, Approval.status == status)
                     .order_by(Approval.created_at))
    return [_approval(a) for a in rows]


def _approval(a: Approval) -> dict:
    shown = {k: v for k, v in a.payload.items() if k not in ("on_approve", "on_reject")}
    return {"id": a.id, "action": a.action, "summary": a.summary, "status": a.status.value,
            "required_role": a.required_role, "requested_by": a.requested_by, "payload": shown,
            "decided_by": a.decided_by, "note": a.note, "created_at": a.created_at.isoformat()}


@router.post("/tenants/{tenant_id}/approvals/{approval_id}/decision")
def decide_approval(tenant_id: str, approval_id: str, body: DecisionIn, s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Approval, approval_id), tenant_id, "approval")
    allowed_overrides = {"category"} if a.action == "transaction.categorize_uncertain" else set()
    if body.overrides and set(body.overrides) - allowed_overrides:
        raise HTTPException(400, f"overrides allowed for this action: {sorted(allowed_overrides) or 'none'}")
    try:
        approvals_mod.decide(s, a, approve=body.approve, decided_by=body.decided_by, note=body.note,
                             overrides=body.overrides)
    except approvals_mod.ApprovalError as e:
        raise HTTPException(409, str(e)) from e
    return _approval(a)


@router.post("/tenants/{tenant_id}/appointments/{appointment_id}/book", status_code=202)
def book(tenant_id: str, appointment_id: str, attendees: list[str] | None = None,
         s: Session = Depends(get_session)) -> dict:
    from intellitech.models import Appointment

    appt = owned(s.get(Appointment, appointment_id), tenant_id, "appointment")
    job = q.enqueue(s, tenant_id=tenant_id, type="secretary.book_meeting", bot="secretary", client_id=appt.client_id,
                    payload={"appointment_id": appt.id, "attendees": attendees or []},
                    idempotency_key=f"book:{appt.id}")
    return {"job_id": job.id}


@router.get("/tenants/{tenant_id}/tasks")
def list_tasks(tenant_id: str, status: str = "open", s: Session = Depends(get_session)) -> list[dict]:
    rows = s.scalars(select(FollowUpTask).where(FollowUpTask.tenant_id == tenant_id, FollowUpTask.status == status)
                     .order_by(FollowUpTask.created_at))
    return [{"id": t.id, "kind": t.kind, "title": t.title, "client_id": t.client_id, "assignee": t.assignee,
             "due_date": t.due_date.isoformat() if t.due_date else None, "detail": t.detail} for t in rows]


@router.patch("/tenants/{tenant_id}/tasks/{task_id}")
def update_task(tenant_id: str, task_id: str, body: TaskPatch, s: Session = Depends(get_session)) -> dict:
    t = owned(s.get(FollowUpTask, task_id), tenant_id, "task")
    t.status = body.status
    audit.record(s, tenant_id, "user:api", "task.updated", "task", t.id, status=t.status)
    return {"id": t.id, "status": t.status}


@router.get("/tenants/{tenant_id}/transactions")
def list_transactions(tenant_id: str, client_id: str | None = None, s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(StagedTransaction).where(StagedTransaction.tenant_id == tenant_id).order_by(StagedTransaction.txn_date)
    if client_id:
        stmt = stmt.where(StagedTransaction.client_id == client_id)
    return [{"id": t.id, "client_id": t.client_id, "source": t.source, "date": t.txn_date.isoformat(),
             "vendor": t.vendor, "amount": str(t.amount), "category": t.category, "status": t.status,
             "matched_transaction_id": t.matched_transaction_id} for t in s.scalars(stmt.limit(2000))]


@router.get("/tenants/{tenant_id}/reports/expenses")
def expenses(tenant_id: str, client_id: str, period: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
             format: str = "json", s: Session = Depends(get_session)):
    owned(s.get(Client, client_id), tenant_id, "client")
    summary = expense_summary(s, tenant_id, client_id, period)
    if format == "csv":
        return PlainTextResponse(expense_summary_csv(summary), media_type="text/csv")
    return summary


@router.get("/tenants/{tenant_id}/reports/daily")
def daily(tenant_id: str, s: Session = Depends(get_session)) -> dict:
    tenant_or_404(s, tenant_id)
    return daily_metrics(s, tenant_id, budget_usd=get_settings().llm_monthly_budget_usd)


@router.post("/tenants/{tenant_id}/schedule/{kind}", status_code=202)
def run_scheduled(tenant_id: str, kind: str, s: Session = Depends(get_session)) -> dict:
    """Called by EventBridge (or cron) for the daily jobs."""
    types = {"daily-briefing": ("secretary.daily_briefing", "secretary"),
             "daily-report": ("monitoring.daily_report", "monitoring"),
             "poll-mail": ("email.ingest", "email")}
    if kind not in types:
        raise HTTPException(404, "unknown schedule")
    tenant_or_404(s, tenant_id)
    job_type, bot = types[kind]
    today = datetime.now(ZoneInfo(get_settings().firm_timezone)).date()
    key = f"{kind}:{today.isoformat()}" if kind != "poll-mail" else None
    job = q.enqueue(s, tenant_id=tenant_id, type=job_type, bot=bot, idempotency_key=key)
    return {"job_id": job.id}


@router.get("/tenants/{tenant_id}/audit")
def audit_log(tenant_id: str, correlation_id: str | None = None, limit: int = Query(200, le=2000),
              s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(AuditEvent).where(AuditEvent.tenant_id == tenant_id).order_by(AuditEvent.id.desc())
    if correlation_id:
        stmt = stmt.where(AuditEvent.correlation_id == correlation_id)
    return [{"id": e.id, "at": e.created_at.isoformat(), "actor": e.actor, "action": e.action,
             "entity_type": e.entity_type, "entity_id": e.entity_id, "correlation_id": e.correlation_id,
             "detail": e.detail} for e in s.scalars(stmt.limit(limit))]


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> str:
    return (Path(__file__).parent / "static" / "dashboard.html").read_text()


app.include_router(router)
