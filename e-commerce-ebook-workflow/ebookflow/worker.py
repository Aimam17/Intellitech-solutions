"""Job runner. ``ebookflow-worker`` polls the queue; ``run_until_idle`` drains it (tests, demos)."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import time
from pathlib import Path

from ebookflow import (
    agents,  # noqa: F401  (registers handlers)
    audit,
)
from ebookflow import queue as q
from ebookflow.agents.base import REGISTRY, AgentContext, NotAuthorized
from ebookflow.config import get_settings
from ebookflow.db import init_db, session_scope
from ebookflow.models import Job, JobStatus

log = logging.getLogger("ebookflow.worker")
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
HEARTBEAT = Path(os.environ.get("EBOOKFLOW_HEARTBEAT_FILE", "/tmp/ebookflow-worker.heartbeat"))
_stop = False


def _request_stop(signum, _frame) -> None:
    global _stop
    _stop = True
    log.info("signal %s received: finishing the current job, then stopping", signum)


def _alert_if_dead(job: Job) -> None:
    if job.status == JobStatus.dead:
        from ebookflow import providers

        providers.alerts_for(get_settings()).notify(
            f"Job dead-lettered: {job.type}", f"Job {job.id} for studio {job.tenant_id} stopped after "
            f"{job.attempts} attempts: {(job.last_error or '')[:500]}. Replay it from the dashboard after fixing the cause.",
            "error")


def run_one(tenant_id: str | None = None) -> str | None:
    """Claim and run one job. Returns the job id, or None if the queue is empty."""
    with session_scope() as session:
        job = q.claim_next(session, tenant_id, WORKER_ID)
        if job is None:
            return None
        job_id = job.id

    settings = get_settings()
    with session_scope() as session:
        job = session.get(Job, job_id)
        spec = REGISTRY.get(job.type)
        if spec is None:
            q.mark_failed(session, job, LookupError(f"no handler for {job.type}"), permanent=True)
            return job_id

        savepoint = session.begin_nested()  # handler writes commit or roll back as one unit
        try:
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
            _alert_if_dead(job)
        except Exception as e:  # transient: retry with backoff
            savepoint.rollback()
            log.exception("job %s (%s) failed", job.id, job.type)
            q.mark_failed(session, job, e)
            _alert_if_dead(job)
        else:
            savepoint.commit()
            q.mark_succeeded(session, job, result)
    return job_id


def run_until_idle(tenant_id: str | None = None, max_jobs: int = 1000) -> int:
    """Run jobs until none are due. Rescheduled/backoff jobs that are not yet due are left for later."""
    count = 0
    while count < max_jobs and run_one(tenant_id):
        count += 1
    return count


def main() -> None:
    from ebookflow import checks
    from ebookflow.logs import setup_logging

    parser = argparse.ArgumentParser(description="Ebookflow job worker")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    args = parser.parse_args()
    setup_logging()
    settings = get_settings()
    checks.enforce(settings)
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
