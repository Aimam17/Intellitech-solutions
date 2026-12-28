"""Job runner. ``floorflow-worker`` polls the queue; ``run_until_idle`` drains it (tests, demos)."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import time
from pathlib import Path

from sqlalchemy import select

from floorflow import (
    agents,  # noqa: F401  (registers handlers)
    audit,
    providers,
    telemetry,
)
from floorflow import queue as q
from floorflow.agents.base import REGISTRY, AgentContext, NotAuthorized
from floorflow.config import get_settings
from floorflow.db import init_db, session_scope
from floorflow.models import Job, JobStatus, Notification, Tenant

log = logging.getLogger("floorflow.worker")
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
HEARTBEAT = Path(os.environ.get("FLOORFLOW_HEARTBEAT_FILE", "/tmp/floorflow-worker.heartbeat"))
_stop = False


def _request_stop(signum, _frame) -> None:
    global _stop
    _stop = True
    log.info("signal %s received: finishing the current job, then stopping", signum)


def run_one(tenant_id: str | None = None) -> str | None:
    """Claim and run one job. Returns the job id, or None if the queue is empty."""
    with session_scope() as session:
        job = q.claim_next(session, tenant_id, WORKER_ID)
        if job is None:
            return None
        job_id = job.id

    settings = get_settings()
    timer = telemetry.Timer()
    alert = None
    with session_scope() as session, telemetry.span(f"job.{job_type_of(session, job_id)}") as sp:
        job = session.get(Job, job_id)
        spec = REGISTRY.get(job.type)
        savepoint = session.begin_nested()  # handler writes commit or roll back as one unit
        try:
            if spec is None:
                raise q.PermanentError(f"no handler for {job.type}")
            result = spec.fn(AgentContext(session, settings, job))
        except q.Reschedule as r:
            if r.keep_changes:
                savepoint.commit()
            else:
                savepoint.rollback()
            q.mark_rescheduled(session, job, r.seconds, r.reason)
        except q.PermanentError as e:
            savepoint.rollback()
            if isinstance(e, NotAuthorized):
                audit.record(session, job.tenant_id, f"agent:{job.bot}", "action.blocked", "job", job.id,
                             job.correlation_id, blocked_action=e.action, reason=e.reason,
                             approval_id=(job.payload or {}).get("approval_id"))
            log.warning("job %s (%s) permanently failed: %s", job.id, job.type, e)
            q.mark_failed(session, job, e, permanent=True)
        except Exception as e:  # transient: retry with backoff
            savepoint.rollback()
            log.exception("job %s (%s) failed", job.id, job.type)
            q.mark_failed(session, job, e)
        else:
            savepoint.commit()
            q.mark_succeeded(session, job, result)
        outcome = getattr(job.status, "value", str(job.status))
        telemetry.job_finished(job.bot, job.type, outcome, timer.seconds)
        if sp is not None:
            sp.set_attribute("floorflow.agent", job.bot)
            sp.set_attribute("floorflow.outcome", outcome)
        if job.status == JobStatus.dead:  # processing failure: alert the platform administrator (section 04)
            tenant = session.get(Tenant, job.tenant_id)
            alert = (f"Processing failure: {job.type}",
                     f"organization {tenant.slug if tenant else job.tenant_id}; agent {job.bot}; job {job.id}; attempts "
                     f"{job.attempts}; error {(job.last_error or '').split(':', 1)[0][:120]}")
            session.add(Notification(tenant_id=job.tenant_id, rule="processing_failure", audience="admin",
                                     title=alert[0], detail={"job_id": job.id, "agent": job.bot},
                                     dedupe_key=f"processing-failure:{job.id}:{job.attempts}"))
    if alert:
        providers.alerts_for(settings).notify(*alert, severity="error")
    return job_id


def job_type_of(session, job_id: str) -> str:
    return session.scalar(select(Job.type).where(Job.id == job_id)) or "unknown"


def run_until_idle(tenant_id: str | None = None, max_jobs: int = 1000) -> int:
    """Run jobs until none are due. Rescheduled/backoff jobs that are not yet due are left for later."""
    count = 0
    while count < max_jobs and run_one(tenant_id):
        count += 1
    return count


def main() -> None:
    from floorflow import checks
    from floorflow.logs import setup_logging

    parser = argparse.ArgumentParser(description="FloorFlow job worker")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    args = parser.parse_args()
    setup_logging()
    settings = get_settings()
    checks.enforce(settings)
    telemetry.setup_tracing(settings)
    if settings.is_production:
        checks.require_migrated()
    else:
        init_db()
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    log.info("worker %s started", WORKER_ID)
    while not _stop:
        HEARTBEAT.write_text(str(time.time()))  # container health check reads this
        try:
            ran = run_one()
        except Exception:  # database blip: keep the worker alive and try again
            log.exception("worker loop error")
            ran = None
        if ran is None:
            for _ in range(int(args.poll_seconds * 10)):
                if _stop:
                    break
                time.sleep(0.1)
    log.info("worker %s stopped", WORKER_ID)


if __name__ == "__main__":
    main()
