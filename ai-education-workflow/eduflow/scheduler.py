"""``eduflow-scheduler``: recurring work for every organization (in the organization's time zone).

Daily at ``daily_check_at``: monitoring (failures, costs, grading quality, approvals waiting), learning rules
(missing work, grade drops, class-wide difficulty) and the retention sweep. Fridays: weekly progress reports for
teacher review; on the semester dates, semester reports. Weekly: mastery snapshots. Hourly: LMS roster sync. Runs as a long-lived service, or with ``--once``
from EventBridge Scheduler. Jobs carry their date in the idempotency key and only run within two hours of their
time, so restarts or a second scheduler never duplicate them.
"""

from __future__ import annotations

import logging
import signal
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from eduflow import queue as q
from eduflow.config import Settings, get_settings
from eduflow.db import init_db, session_scope
from eduflow.models import Tenant

log = logging.getLogger("eduflow.scheduler")
_stop = False


def _hhmm(value: str) -> tuple[int, int]:
    h, m = value.split(":")
    return int(h), int(m)


def due_jobs(now_local: datetime, settings: Settings) -> list[tuple[str, str, str, dict]]:
    out: list[tuple[str, str, str, dict]] = []
    day = now_local.date().isoformat()
    week = now_local.strftime("%G-W%V")
    out.append(("lms.sync_rosters", "orchestrator", f"lms-sync:{day}:{now_local.hour:02d}", {}))
    h, m = _hhmm(settings.daily_check_at)
    scheduled = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
    if scheduled <= now_local < scheduled + timedelta(hours=2):
        out += [("monitoring.daily", "monitoring", f"daily-check:{day}", {}),
                ("notify.evaluate", "communication", f"rules:{day}", {}),
                ("privacy.retention_sweep", "monitoring", f"retention:{day}", {})]
        if now_local.weekday() == settings.weekly_report_day:
            out.append(("report.weekly", "communication", f"weekly-reports:{week}", {"kind": "weekly"}))
        if now_local.strftime("%m-%d") in {d.strip() for d in settings.semester_report_dates.split(",") if d.strip()}:
            out.append(("report.weekly", "communication", f"semester-reports:{day}", {"kind": "semester"}))
        if now_local.weekday() == 6:
            out.append(("analytics.snapshot", "analytics", f"mastery-snapshot:{week}", {}))
    return out


def tick(settings: Settings) -> None:
    now_local = datetime.now(ZoneInfo(settings.timezone))
    jobs = due_jobs(now_local, settings)
    with session_scope() as s:
        for tenant_id in list(s.scalars(select(Tenant.id).where(Tenant.subscription_status.in_(["active", "trialing"])))):
            for job_type, agent, key, payload in jobs:
                q.enqueue(s, tenant_id=tenant_id, type=job_type, bot=agent, idempotency_key=key, payload=payload)


def main() -> None:
    import argparse

    from eduflow import checks
    from eduflow.logs import setup_logging

    parser = argparse.ArgumentParser(description="Eduflow scheduler")
    parser.add_argument("--once", action="store_true",
                        help="enqueue what is due now and exit (for EventBridge Scheduler running an ECS task every 5 minutes)")
    args = parser.parse_args()
    setup_logging()
    settings = get_settings()
    checks.enforce(settings)
    if settings.is_production:
        checks.require_migrated()
    else:
        init_db()

    def stop(*_):
        global _stop
        _stop = True

    if args.once:
        tick(settings)
        log.info("scheduler: one tick done")
        return
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("scheduler started")
    while not _stop:
        try:
            tick(settings)
        except Exception:
            log.exception("scheduler tick failed")
        for _ in range(300):
            if _stop:
                break
            time.sleep(0.1)


if __name__ == "__main__":
    main()
