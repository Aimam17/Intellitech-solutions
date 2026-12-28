"""``floorflow-scheduler``: recurring work for every company (in the platform's time zone).

Hourly: lead follow-ups (authorized requests not answered within ``lead_response_hours``). Daily at
``daily_check_at``: monitoring (failures, costs, approvals waiting), proposal expiry, and the retention sweep (the
consumer tenant). Mondays: catalog checks (unauthorized textures, discontinued products, missing prices). Runs as
a long-lived service, or with ``--once`` from EventBridge Scheduler. Jobs carry their date in the idempotency key and
only run within two hours of their time, so restarts or a second scheduler never duplicate them."""

from __future__ import annotations

import logging
import signal
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from floorflow import queue as q
from floorflow.config import Settings, get_settings
from floorflow.db import init_db, session_scope
from floorflow.models import Tenant

log = logging.getLogger("floorflow.scheduler")
_stop = False


def _hhmm(value: str) -> tuple[int, int]:
    h, m = value.split(":")
    return int(h), int(m)


def due_jobs(now_local: datetime, settings: Settings, kind: str = "contractor") -> list[tuple[str, str, str, dict]]:
    out: list[tuple[str, str, str, dict]] = []
    day = now_local.date().isoformat()
    week = now_local.strftime("%G-W%V")
    if kind != "consumer":
        out.append(("lead.followups", "contractor_matching", f"followups:{day}:{now_local.hour:02d}", {}))
    h, m = _hhmm(settings.daily_check_at)
    scheduled = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
    if scheduled <= now_local < scheduled + timedelta(hours=2):
        out.append(("monitoring.daily", "monitoring", f"daily-check:{day}", {}))
        if kind == "consumer":
            out.append(("privacy.retention_sweep", "monitoring", f"retention:{day}", {}))
        else:
            out.append(("proposal.expire", "proposal", f"expire:{day}", {}))
            if now_local.weekday() == 0:
                out.append(("catalog.check", "materials", f"catalog-check:{week}", {}))
        if kind == "retailer":
            out.append(("privacy.widget_sweep", "monitoring", f"widget-sweep:{day}", {}))
    return out


def tick(settings: Settings) -> None:
    now_local = datetime.now(ZoneInfo(settings.timezone))
    with session_scope() as s:
        for tenant_id, kind in list(s.execute(select(Tenant.id, Tenant.kind).where(Tenant.subscription_status.in_(["active", "trialing"])))):
            for job_type, agent, key, payload in due_jobs(now_local, settings, kind):
                q.enqueue(s, tenant_id=tenant_id, type=job_type, bot=agent, idempotency_key=key, payload=payload)


def main() -> None:
    import argparse

    from floorflow import checks
    from floorflow.logs import setup_logging

    parser = argparse.ArgumentParser(description="FloorFlow scheduler")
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
