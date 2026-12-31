"""Durable job queue on the operational database.

Gives the reliability properties the proposal asks for: persisted job state, idempotency keys,
retries with exponential backoff, a dead-letter state for permanent failures, and correlation ids
that tie every job of one workflow together. On PostgreSQL, ``claim_next`` uses
``SELECT ... FOR UPDATE SKIP LOCKED`` so several workers can run side by side.

Claimed jobs carry a lease (``locked_until``). If a worker dies mid-job, the lease runs out and another worker
reclaims the job; a job that has already used all its attempts is dead-lettered instead of retried again.
"""

from __future__ import annotations

import random
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from recruitops import audit, workforce
from recruitops.config import get_settings
from recruitops.models import AgentControl, Job, JobStatus, utcnow


class PermanentError(Exception):
    """Raise from a handler when retrying cannot help (bad input, policy refusal)."""


class Reschedule(Exception):
    """Raise from a handler to run the job again later without counting a failed attempt."""

    def __init__(self, seconds: float, reason: str = "", keep_changes: bool = False):
        super().__init__(reason)
        self.seconds = seconds
        self.reason = reason
        self.keep_changes = keep_changes  # commit what the handler wrote before rescheduling


def new_correlation_id() -> str:
    return uuid.uuid4().hex


def enqueue(
    session: Session,
    *,
    tenant_id: str,
    type: str,
    bot: str,
    payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
    parent_id: str | None = None,
    candidate_id: str | None = None,
    priority: int = 5,
    delay_seconds: float = 0,
) -> Job:
    """Create a job, or return the existing one when the idempotency key was already used."""
    bot = workforce.agent_for(type, bot)  # every job belongs to one of the workforce's agents
    key = idempotency_key or f"{type}:{uuid.uuid4().hex}"
    existing = session.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == key))
    if existing is not None:
        return existing
    job = Job(
        tenant_id=tenant_id,
        type=type,
        bot=bot,
        payload=payload or {},
        idempotency_key=key,
        correlation_id=correlation_id,
        parent_id=parent_id,
        candidate_id=candidate_id,
        priority=priority,
        max_attempts=get_settings().job_max_attempts,
        next_run_at=utcnow() + timedelta(seconds=delay_seconds),
    )
    try:
        with session.begin_nested():
            session.add(job)
    except IntegrityError:  # lost a race with another writer using the same key
        return session.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == key))
    audit.record(session, tenant_id, f"bot:{bot}", "job.enqueued", "job", job.id, correlation_id, type=type, key=key)
    return job


def claim_next(session: Session, tenant_id: str | None = None, worker_id: str = "worker") -> Job | None:
    now = utcnow()
    due = and_(or_(Job.status == JobStatus.pending, Job.status == JobStatus.failed), Job.next_run_at <= now)
    abandoned = and_(Job.status == JobStatus.running, Job.locked_until.is_not(None), Job.locked_until < now)
    paused = exists().where(AgentControl.tenant_id == Job.tenant_id, AgentControl.agent == Job.bot,
                            AgentControl.paused.is_(True))
    stmt = (select(Job).where(or_(due, abandoned), ~paused)
            .order_by(Job.priority, Job.next_run_at, Job.created_at).limit(1))
    if tenant_id:
        stmt = stmt.where(Job.tenant_id == tenant_id)
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    job = session.scalar(stmt)
    if job is None:
        return None
    if job.status == JobStatus.running:  # lease expired: the worker that held it is gone
        audit.record(session, job.tenant_id, "system:queue", "job.lease_expired", "job", job.id, job.correlation_id,
                     type=job.type, worker=job.locked_by, attempts=job.attempts)
        if job.attempts >= job.max_attempts:
            _release(job)
            job.status = JobStatus.dead
            job.last_error = f"worker {job.locked_by} stopped responding on the final attempt"
            audit.record(session, job.tenant_id, "system:queue", "job.dead_lettered", "job", job.id, job.correlation_id,
                         type=job.type, error=job.last_error, attempts=job.attempts)
            session.flush()
            return claim_next(session, tenant_id, worker_id)
    job.status = JobStatus.running
    job.attempts += 1
    job.locked_by = worker_id
    job.locked_until = now + timedelta(seconds=get_settings().job_lease_seconds)
    session.flush()
    return job


def _release(job: Job) -> None:
    job.locked_until = None
    job.locked_by = None


def mark_succeeded(session: Session, job: Job, result: dict[str, Any] | None) -> None:
    _release(job)
    job.status = JobStatus.succeeded
    job.result = result or {}
    job.last_error = None
    audit.record(session, job.tenant_id, f"bot:{job.bot}", "job.succeeded", "job", job.id, job.correlation_id,
                 type=job.type)


def mark_rescheduled(session: Session, job: Job, seconds: float, reason: str) -> None:
    _release(job)
    job.status = JobStatus.pending
    job.attempts = max(0, job.attempts - 1)  # waiting is not a failure
    job.next_run_at = utcnow() + timedelta(seconds=seconds)
    job.last_error = reason or None


def mark_failed(session: Session, job: Job, error: Exception, permanent: bool = False) -> None:
    message = f"{type(error).__name__}: {error}"[:2000]
    _release(job)
    job.last_error = message
    if permanent or job.attempts >= job.max_attempts:
        job.status = JobStatus.dead
        audit.record(session, job.tenant_id, f"bot:{job.bot}", "job.dead_lettered", "job", job.id,
                     job.correlation_id, type=job.type, error=message, attempts=job.attempts)
        return
    base = get_settings().job_backoff_base_seconds
    delay = base * (2 ** (job.attempts - 1)) + random.uniform(0, base)
    job.status = JobStatus.failed
    job.next_run_at = utcnow() + timedelta(seconds=delay)
    audit.record(session, job.tenant_id, f"bot:{job.bot}", "job.retry_scheduled", "job", job.id,
                 job.correlation_id, type=job.type, error=message, attempts=job.attempts, delay_s=round(delay, 1))


def requeue_dead(session: Session, job: Job, actor: str) -> None:
    """Manual replay from the dead-letter queue."""
    job.status = JobStatus.pending
    job.attempts = 0
    job.next_run_at = utcnow()
    audit.record(session, job.tenant_id, actor, "job.replayed", "job", job.id, job.correlation_id, type=job.type)
