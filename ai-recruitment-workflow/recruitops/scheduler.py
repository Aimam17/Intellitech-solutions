"""``recruitops-scheduler``: recurring work for every agency.

Mail polling every ``poll_mail_minutes``; package housekeeping (trial ends, due downgrades) at 01:00; business
discovery at 07:00; the daily report and bias monitoring at
``daily_report_at``; the retention sweep at 02:00; placement follow-ups at 09:00; outreach follow-ups at 10:00 on
weekdays; opt-in interview text reminders hourly; per-use billing on the 1st of the month (all in the firm's time zone). Runs as a long-lived service, or
with ``--once`` from EventBridge Scheduler. Daily jobs carry the date in their
idempotency key and only run within two hours of their time, so restarts or a second scheduler never duplicate them.
"""

from __future__ import annotations

import logging
import signal
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from recruitops import plans
from recruitops import queue as q
from recruitops.config import Settings, get_settings
from recruitops.db import init_db, session_scope
from recruitops.models import Tenant

log = logging.getLogger("recruitops.scheduler")
_stop = False


def _hhmm(value: str) -> tuple[int, int]:
    h, m = value.split(":")
    return int(h), int(m)


def due_jobs(now_local: datetime, last_poll: datetime | None, settings: Settings) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    if last_poll is None or now_local - last_poll >= timedelta(minutes=settings.poll_mail_minutes):
        slot = now_local.replace(second=0, microsecond=0)
        slot -= timedelta(minutes=slot.minute % max(1, settings.poll_mail_minutes))
        out.append(("communication.ingest", "communication", f"poll-mail:{slot.isoformat()}"))
    day = now_local.date().isoformat()
    daily = [("01:00", "orchestrator.plan_sweep", "orchestrator", "plan-sweep", False),
             ("08:00", "careerai.trial_sweep", "communication", "career-trials", False),
             ("06:00", "contracts.reserve_check", "contracts", "reserve-check", False),
             ("05:00", "ats.reconcile", "ats", "ats-reconcile", False),
             ("07:00", "discovery.scan", "discovery", "discovery-scan", True),
             (settings.daily_report_at, "monitoring.daily", "monitoring", "daily-report", True),
             ("02:00", "compliance.retention_sweep", "monitoring", "retention-sweep", False),
             ("09:00", "followup.sweep", "communication", "follow-up-sweep", False),
             ("10:00", "communication.follow_up_sweep", "communication", "outreach-follow-up", True)]
    for at, job_type, agent, kind, weekdays_only in daily:
        if weekdays_only and now_local.weekday() >= 5:
            continue
        h, m = _hhmm(at)
        scheduled = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
        if scheduled <= now_local < scheduled + timedelta(hours=2):
            out.append((job_type, agent, f"{kind}:{day}"))
    if settings.sms_provider != "off":  # hourly: text reminders for interviews about a day away
        out.append(("interview.sms_reminder_sweep", "interview", f"sms-reminders:{day}T{now_local.hour:02d}"))
    if now_local.day == 1 and 3 <= now_local.hour < 5:  # per-use charges for the month that just ended
        period = (now_local.date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        out.append(("billing.report_usage", "orchestrator", f"usage-report:{period}"))
    return out


def tick(settings: Settings, last_poll: datetime | None) -> datetime | None:
    now_local = datetime.now(ZoneInfo(settings.firm_timezone))
    jobs = due_jobs(now_local, last_poll, settings)
    with session_scope() as s:
        for t in list(s.scalars(select(Tenant).where(Tenant.subscription_status.in_(["active", "trialing"])))):
            for job_type, agent, key in jobs:
                if plans.agent_allowed(t, agent, job_type):  # nothing is queued for agents outside the package
                    q.enqueue(s, tenant_id=t.id, type=job_type, bot=agent, idempotency_key=key)
    return now_local if any(j[0] == "communication.ingest" for j in jobs) else last_poll


def main() -> None:
    import argparse

    from recruitops import checks
    from recruitops.logs import setup_logging

    parser = argparse.ArgumentParser(description="RecruitOps scheduler")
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
        # Mail polling keys are per 5-minute slot, so a run every 5 minutes polls once per slot without state.
        tick(settings, None)
        log.info("scheduler: one tick done")
        return
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("scheduler started")
    last_poll = None
    while not _stop:
        try:
            last_poll = tick(settings, last_poll)
        except Exception:
            log.exception("scheduler tick failed")
        for _ in range(300):
            if _stop:
                break
            time.sleep(0.1)


if __name__ == "__main__":
    main()
