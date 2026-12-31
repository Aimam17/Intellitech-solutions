"""Job runner. ``recruitops-worker`` polls the queue; ``run_until_idle`` drains it (tests, demos)."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import time
from pathlib import Path

from sqlalchemy import select

from recruitops import (
    agents,  # noqa: F401  (registers handlers)
    audit,
    plans,
    providers,
    telemetry,
)
from recruitops import queue as q
from recruitops.agents.base import REGISTRY, AgentContext, NotAuthorized, PackageBlocked
from recruitops.config import get_settings
from recruitops.db import bind_tenant, init_db, session_scope
from recruitops.models import Job, JobStatus, Tenant

log = logging.getLogger("recruitops.worker")
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
HEARTBEAT = Path(os.environ.get("RECRUITOPS_HEARTBEAT_FILE", "/tmp/recruitops-worker.heartbeat"))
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
        bind_tenant(session, job.tenant_id)  # the database refuses any other agency's rows during this job
        spec = REGISTRY.get(job.type)
        savepoint = session.begin_nested()  # handler writes commit or roll back as one unit
        try:
            if spec is None:
                raise q.PermanentError(f"no handler for {job.type}")
            owner = session.get(Tenant, job.tenant_id)
            if owner is not None and not plans.agent_allowed(owner, job.bot, job.type):
                raise PackageBlocked(job.bot, owner.plan)
            result = spec.fn(AgentContext(session, settings, job))
        except q.Reschedule as r:
            if r.keep_changes:
                savepoint.commit()
            else:
                savepoint.rollback()
            q.mark_rescheduled(session, job, r.seconds, r.reason)
        except q.PermanentError as e:
            savepoint.rollback()
            if isinstance(e, PackageBlocked):
                audit.record(session, job.tenant_id, f"agent:{job.bot}", "package.blocked", "job", job.id,
                             job.correlation_id, type=job.type, reason=str(e))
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
            sp.set_attribute("recruitops.agent", job.bot)
            sp.set_attribute("recruitops.outcome", outcome)
        if job.status == JobStatus.dead:  # escalate: a person must look at it (replay from the Jobs tab)
            tenant = session.get(Tenant, job.tenant_id)
            alert = (f"Job dead-lettered: {job.type}",
                     f"agency {tenant.slug if tenant else job.tenant_id}; agent {job.bot}; job {job.id}; attempts "
                     f"{job.attempts}; error {(job.last_error or '').split(':', 1)[0][:120]}")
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
    from recruitops import checks
    from recruitops.logs import setup_logging

    parser = argparse.ArgumentParser(description="RecruitOps job worker")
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
