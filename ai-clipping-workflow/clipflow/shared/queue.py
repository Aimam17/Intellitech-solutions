"""Durable jobs with Celery as transport.

PostgreSQL holds every job's state (the system of record); Celery + Valkey only deliver "run job X".
That gives idempotency keys, retries with backoff, timeouts, a dead-letter state and a sweeper that
re-sends anything a broker restart lost. In ``inline`` mode (tests, demo) jobs stay in the database
and ``drain()`` runs them.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from typing import Any

from celery import Celery
from sqlalchemy import event, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from clipflow.shared import audit, budget
from clipflow.shared.config import Settings, get_settings
from clipflow.shared.database import session_scope
from clipflow.shared.models import JobExecution, ReviewTask, SystemFlag, utcnow

log = logging.getLogger("clipflow.queue")


class PermanentError(Exception):
    """Retrying cannot help."""


class PolicyBlocked(PermanentError):
    """A rights, safety, budget or approval gate refused the action. Recorded in the audit log."""


class Reschedule(Exception):
    def __init__(self, seconds: float, reason: str = "", keep_changes: bool = False):
        super().__init__(reason)
        self.seconds, self.reason, self.keep_changes = seconds, reason, keep_changes


Handler = Callable[["JobContext"], dict | None]


@dataclass
class Spec:
    type: str
    bot: str
    fn: Handler
    essential: bool
    timeout_s: int


REGISTRY: dict[str, Spec] = {}


def job(type: str, bot: str, *, essential: bool = True, timeout_s: int = 900):
    def deco(fn: Handler) -> Handler:
        if type in REGISTRY:
            raise RuntimeError(f"duplicate handler {type}")
        REGISTRY[type] = Spec(type, bot, fn, essential, timeout_s)
        return fn

    return deco


# ------------------------------------------------------------------ Celery
celery_app = Celery("clipflow")


def configure_celery(settings: Settings | None = None) -> Celery:
    s = settings or get_settings()
    celery_app.conf.update(
        broker_url=s.broker_url,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_default_queue="default",
        task_routes={"clipflow.run_job": {"queue": "default"}},
        beat_schedule={
            "sweep": {"task": "clipflow.sweep", "schedule": 30.0},
            "gpu": {"task": "clipflow.scheduled", "schedule": 60.0, "args": ("master.gpu_autoscale",)},
            "budget": {"task": "clipflow.scheduled", "schedule": 3600.0, "args": ("master.budget_check",)},
            "metrics": {"task": "clipflow.scheduled", "schedule": 900.0, "args": ("analytics.collect_due",)},
            "daily": {"task": "clipflow.scheduled", "schedule": 86400.0, "args": ("analytics.daily_report",)},
            "retention": {"task": "clipflow.scheduled", "schedule": 86400.0, "args": ("master.retention",)},
            "weekly": {"task": "clipflow.scheduled", "schedule": 7 * 86400.0, "args": ("analytics.weekly_strategy",)},
        },
    )
    return celery_app


@celery_app.task(name="clipflow.run_job")
def _celery_run_job(job_id: str) -> None:
    run_job(job_id)


@celery_app.task(name="clipflow.sweep")
def sweep() -> int:
    """Re-send due jobs and recover jobs whose worker died mid-run."""
    sent = 0
    with session_scope() as s:
        now = utcnow()
        for j in s.scalars(select(JobExecution).where(JobExecution.status == "running")):
            if j.updated_at < now - timedelta(seconds=j.timeout_s + 60):
                j.status, j.last_error = "failed", "timed out / worker lost"
        due = s.scalars(select(JobExecution.id).where(
            JobExecution.status.in_(["pending", "failed"]), JobExecution.next_run_at <= now).limit(500)).all()
    for jid in due:
        _celery_run_job.apply_async((jid,))
        sent += 1
    return sent


@celery_app.task(name="clipflow.scheduled")
def scheduled(job_type: str) -> None:
    with session_scope() as s:
        spec = REGISTRY[job_type]
        stamp = f"{utcnow():%Y-%m-%dT%H:%M}" if job_type == "master.gpu_autoscale" else f"{utcnow():%Y-%m-%dT%H}"
        dispatch(s, job_type, {}, key=f"{job_type}:{stamp}", bot=spec.bot)


def _send_after_commit(session: Session) -> None:
    ids = session.info.pop("clipflow_to_send", [])
    if ids and get_settings().queue_mode == "celery":
        for jid, delay in ids:
            _celery_run_job.apply_async((jid,), countdown=max(0, delay))


event.listen(Session, "after_commit", _send_after_commit)
event.listen(Session, "after_rollback", lambda s: s.info.pop("clipflow_to_send", None))


# ------------------------------------------------------------------ dispatch and execution
def dispatch(session: Session, type: str, payload: dict[str, Any] | None = None, *, key: str | None = None,
             delay_s: float = 0, priority: int = 5, bot: str | None = None) -> JobExecution:
    """Create a job (or return the one with the same idempotency key). Sent to Celery after commit."""
    spec = REGISTRY.get(type)
    if spec is None:
        raise KeyError(f"unknown job type {type}")
    if key:
        existing = session.scalar(select(JobExecution).where(JobExecution.idempotency_key == key))
        if existing:
            return existing
    j = JobExecution(type=type, bot=bot or spec.bot, payload=payload or {}, essential=spec.essential, priority=priority,
                     idempotency_key=key or f"{type}:{utcnow().timestamp()}:{random.getrandbits(48):x}",
                     max_attempts=get_settings().max_job_attempts, timeout_s=spec.timeout_s,
                     next_run_at=utcnow() + timedelta(seconds=delay_s))
    try:
        with session.begin_nested():
            session.add(j)
    except IntegrityError:
        return session.scalar(select(JobExecution).where(JobExecution.idempotency_key == j.idempotency_key))
    session.info.setdefault("clipflow_to_send", []).append((j.id, delay_s))
    return j


class JobContext:
    def __init__(self, session: Session, job: JobExecution):
        self.session = session
        self.job = job
        self.payload = job.payload or {}
        self.settings = get_settings()
        self.actor = f"bot:{job.bot}"

    @cached_property
    def llm(self):
        """Model router: local first pass, review model for hard cases and titles, strategy model weekly."""
        from clipflow.integrations.llm import ModelRouter

        return ModelRouter(self.settings, on_cost=self._model_cost)

    @cached_property
    def storage(self):
        from clipflow.integrations.storage import storage_for

        return storage_for(self.settings)

    def _model_cost(self, model: str, purpose: str, cost) -> None:
        budget.record_cost(self.session, "ai_api", cost, candidate_id=self.payload.get("candidate_id"),
                           model=model, purpose=purpose)

    def dispatch(self, type: str, payload: dict | None = None, **kw) -> JobExecution:
        return dispatch(self.session, type, payload, **kw)

    def audit(self, action: str, ref_type: str | None = None, ref_id: str | None = None, **detail) -> None:
        audit.record(self.session, self.actor, action, ref_type, ref_id, job_id=self.job.id, **detail)

    def review_task(self, kind: str, title: str, ref_type: str | None = None, ref_id: str | None = None,
                    **detail) -> ReviewTask:
        t = ReviewTask(kind=kind, title=title[:300], ref_type=ref_type, ref_id=ref_id, detail=detail)
        self.session.add(t)
        self.session.flush()
        return t

    def flag(self, name: str) -> bool:
        f = self.session.get(SystemFlag, name)
        return bool(f and f.enabled)


def _claim(job_id: str | None) -> str | None:
    with session_scope() as s:
        now = utcnow()
        stmt = select(JobExecution).where(or_(JobExecution.status == "pending", JobExecution.status == "failed"),
                                          JobExecution.next_run_at <= now)
        if job_id:
            stmt = stmt.where(JobExecution.id == job_id)
        else:
            stmt = stmt.order_by(JobExecution.priority, JobExecution.next_run_at)
        if s.bind is not None and s.bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)
        j = s.scalar(stmt.limit(1))
        if j is None:
            return None
        j.status = "running"
        j.attempts += 1
        return j.id


def run_job(job_id: str | None = None) -> str | None:
    """Claim and execute one job (a specific one, or the next due). Returns its id or None."""
    jid = _claim(job_id)
    if jid is None:
        return None
    with session_scope() as s:
        j = s.get(JobExecution, jid)
        spec = REGISTRY.get(j.type)
        if spec is None:
            _fail(s, j, PermanentError(f"no handler for {j.type}"), permanent=True)
            return jid
        if not j.essential and budget.paused(s):
            j.status, j.attempts = "pending", j.attempts - 1
            j.next_run_at = utcnow() + timedelta(hours=1)
            j.last_error = "paused: monthly technology budget exhausted"
            return jid
        sp = s.begin_nested()
        try:
            result = spec.fn(JobContext(s, j))
        except Reschedule as r:
            sp.commit() if r.keep_changes else sp.rollback()
            j.status, j.attempts = "pending", max(0, j.attempts - 1)
            j.next_run_at = utcnow() + timedelta(seconds=r.seconds)
            j.last_error = r.reason or None
            s.info.setdefault("clipflow_to_send", []).append((j.id, r.seconds))
        except PolicyBlocked as e:
            sp.rollback()
            audit.record(s, f"bot:{j.bot}", "action.blocked", "job", j.id, type=j.type, reason=str(e))
            _fail(s, j, e, permanent=True)
        except PermanentError as e:
            sp.rollback()
            _fail(s, j, e, permanent=True)
        except Exception as e:
            sp.rollback()
            log.exception("job %s (%s) failed", j.id, j.type)
            _fail(s, j, e)
        else:
            sp.commit()
            j.status, j.result, j.last_error = "succeeded", result or {}, None
    return jid


def _fail(s: Session, j: JobExecution, err: Exception, permanent: bool = False) -> None:
    j.last_error = f"{type(err).__name__}: {err}"[:2000]
    if permanent or j.attempts >= j.max_attempts:
        j.status = "dead"
        audit.record(s, f"bot:{j.bot}", "job.dead_lettered", "job", j.id, type=j.type, error=j.last_error)
        return
    base = get_settings().retry_base_seconds
    delay = base * 2 ** (j.attempts - 1) + random.uniform(0, base)
    j.status, j.next_run_at = "failed", utcnow() + timedelta(seconds=delay)
    s.info.setdefault("clipflow_to_send", []).append((j.id, delay))


def drain(max_jobs: int = 5000, force_due: bool = False) -> int:
    """Run jobs until none are due (inline mode). ``force_due`` makes delayed/backoff jobs due now."""
    ran = 0
    while ran < max_jobs:
        if force_due:
            with session_scope() as s:
                for j in s.scalars(select(JobExecution).where(JobExecution.status.in_(["pending", "failed"]))):
                    if not (j.last_error or "").startswith(("paused", "waiting for GPU")):
                        j.next_run_at = utcnow()
        if run_job() is None:
            if not force_due:
                break
            with session_scope() as s:
                waiting = s.scalar(select(JobExecution.id).where(JobExecution.status.in_(["pending", "failed"]),
                                                                 JobExecution.next_run_at <= utcnow()))
            if waiting is None:
                break
            continue
        ran += 1
    return ran
