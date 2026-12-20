"""``ebookflow-scheduler``: recurring work for every studio (the master director's calendar).

Weekly (Monday, studio time zone): trend scoring and the top-ten report at ``trend_report_at``, the performance
and optimization report an hour later. Daily: Shopify sales reconciliation at ``reconcile_at``, inventory review
after it, retention sweep at 02:00. Every job carries its period in the idempotency key and only runs within two
hours of its time, so restarts or a second scheduler never duplicate work.
"""

from __future__ import annotations

import logging
import signal
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ebookflow import queue as q
from ebookflow.config import Settings, get_settings
from ebookflow.db import init_db, session_scope
from ebookflow.models import Tenant

log = logging.getLogger("ebookflow.scheduler")
_stop = False


def _hhmm(value: str) -> tuple[int, int]:
    h, m = value.split(":")
    return int(h), int(m)


def _at(now: datetime, hhmm: str, plus_minutes: int = 0) -> datetime:
    h, m = _hhmm(hhmm)
    return now.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(minutes=plus_minutes)


def due_jobs(now_local: datetime, settings: Settings) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    day, week = now_local.date().isoformat(), f"{now_local:%G-W%V}"
    window = timedelta(hours=2)

    def due(when: datetime) -> bool:
        return when <= now_local < when + window

    if now_local.weekday() == settings.weekly_report_day:
        if due(_at(now_local, settings.trend_report_at)):
            out.append(("trend.score", "trend", f"trend-score:{week}"))
        if due(_at(now_local, settings.trend_report_at, 60)):
            out.append(("report.weekly", "analytics", f"weekly-report:{week}"))
    if due(_at(now_local, settings.reconcile_at)):
        out.append(("sales.reconcile", "analytics", f"reconcile:{day}"))
    if due(_at(now_local, settings.reconcile_at, 30)):
        out.append(("inventory.review", "inventory", f"inventory:{day}"))
    if due(_at(now_local, "02:00")):
        out.append(("retention.sweep", "analytics", f"retention:{day}"))
    return out


def tick(settings: Settings) -> int:
    now_local = datetime.now(ZoneInfo(settings.studio_timezone))
    jobs = due_jobs(now_local, settings)
    with session_scope() as s:
        for tenant_id in list(s.scalars(select(Tenant.id))):
            for job_type, agent, key in jobs:
                q.enqueue(s, tenant_id=tenant_id, type=job_type, bot=agent, idempotency_key=key)
    return len(jobs)


def main() -> None:
    from ebookflow import checks
    from ebookflow.logs import setup_logging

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
