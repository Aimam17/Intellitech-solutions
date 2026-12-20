"""``intellitech-scheduler``: the firm's recurring jobs, run on the host itself.

The pilot host accepts no inbound traffic, so nothing outside can call the schedule endpoints. This process
enqueues, for every firm: a mail poll every ``poll_mail_minutes``, the daily briefing and the daily report at
the configured local times. Daily jobs use the date as their idempotency key, so a restart or a second
scheduler never sends them twice.
"""

from __future__ import annotations

import logging
import signal
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from intellitech import queue as q
from intellitech.config import Settings, get_settings
from intellitech.db import init_db, session_scope
from intellitech.models import Tenant

log = logging.getLogger("intellitech.scheduler")
_stop = False


def _hhmm(value: str) -> tuple[int, int]:
    h, m = value.split(":")
    return int(h), int(m)


def due_jobs(now_local: datetime, last_poll: datetime | None, settings: Settings) -> list[tuple[str, str, str | None]]:
    """(job type, bot, idempotency key) for everything due at ``now_local``."""
    out: list[tuple[str, str, str | None]] = []
    if last_poll is None or now_local - last_poll >= timedelta(minutes=settings.poll_mail_minutes):
        slot = now_local.replace(second=0, microsecond=0)
        slot = slot - timedelta(minutes=slot.minute % max(1, settings.poll_mail_minutes))
        out.append(("email.ingest", "email", f"poll-mail:{slot.isoformat()}"))
    day = now_local.date().isoformat()
    if now_local.weekday() < 5:  # business days
        for at, job_type, bot, kind in ((settings.daily_briefing_at, "secretary.daily_briefing", "secretary", "daily-briefing"),
                                        (settings.daily_report_at, "monitoring.daily_report", "monitoring", "daily-report")):
            h, m = _hhmm(at)
            scheduled = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
            # Only within two hours of the scheduled time: a scheduler restarted mid-afternoon does not send
            # the morning briefing late.
            if scheduled <= now_local < scheduled + timedelta(hours=2):
                out.append((job_type, bot, f"{kind}:{day}"))  # same key as the API's schedule endpoint
    return out


def tick(settings: Settings, last_poll: datetime | None) -> datetime | None:
    now_local = datetime.now(ZoneInfo(settings.firm_timezone))
    jobs = due_jobs(now_local, last_poll, settings)
    with session_scope() as s:
        tenants = [t.id for t in s.scalars(select(Tenant))]
        for tenant_id in tenants:
            for job_type, bot, key in jobs:
                q.enqueue(s, tenant_id=tenant_id, type=job_type, bot=bot, idempotency_key=key)
    return now_local if any(j[0] == "email.ingest" for j in jobs) else last_poll


def main() -> None:
    from intellitech import checks
    from intellitech.logs import setup_logging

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

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("scheduler started (poll every %s min, briefing %s, report %s %s)", settings.poll_mail_minutes,
             settings.daily_briefing_at, settings.daily_report_at, settings.firm_timezone)
    last_poll = None
    while not _stop:
        try:
            last_poll = tick(settings, last_poll)
        except Exception:
            log.exception("scheduler tick failed")
        for _ in range(300):  # 30 s
            if _stop:
                break
            time.sleep(0.1)


if __name__ == "__main__":
    main()
