"""``mktflow-scheduler``: recurring work for every business (in the platform's time zone).

Every 15 minutes: send due outreach steps (within sending limits), publish scheduled approved posts, and check spend
against campaign caps (pause at the cap). Hourly: lead follow-up reminders. Daily at ``daily_check_at``: analytics
and recommendations, monitoring (failures, costs, approvals waiting), and the retention sweep. Runs as a long-lived
service, or with ``--once`` from EventBridge Scheduler every 5 minutes. Jobs carry their time slot in the
idempotency key and only run within their window, so restarts or a second scheduler never duplicate them.
"""

from __future__ import annotations

import logging
import signal
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from mktflow import queue as q
from mktflow.config import Settings, get_settings
from mktflow.db import init_db, session_scope
from mktflow.models import Tenant

log = logging.getLogger("mktflow.scheduler")
_stop = False


def _hhmm(value: str) -> tuple[int, int]:
    h, m = value.split(":")
    return int(h), int(m)


def due_jobs(now_local: datetime, settings: Settings, paused: bool = False) -> list[tuple[str, str, str, dict]]:
    out: list[tuple[str, str, str, dict]] = []
    day = now_local.date().isoformat()
    slot = f"{day}:{now_local.hour:02d}:{now_local.minute // 15}"
    out.append(("spend.guard", "paid_ads", f"spend-guard:{slot}", {}))  # pausing is allowed even when the business is paused
    if not paused:
        out.append(("outreach.send_due", "email_outreach", f"send:{slot}", {}))
        out.append(("social.publish_due", "social", f"social:{slot}", {}))
        out.append(("sales.followups", "sales_crm", f"followups:{day}:{now_local.hour:02d}", {}))
    h, m = _hhmm(settings.daily_check_at)
    scheduled = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
    if scheduled <= now_local < scheduled + timedelta(hours=2):
        out.append(("analytics.daily", "analytics", f"analytics:{day}", {}))
        out.append(("monitoring.daily", "analytics", f"daily-check:{day}", {}))
        out.append(("privacy.retention", "master", f"retention:{day}", {}))
    return out


def tick(settings: Settings) -> None:
    now_local = datetime.now(ZoneInfo(settings.timezone))
    with session_scope() as s:
        for tenant_id, paused in list(s.execute(select(Tenant.id, Tenant.paused).where(Tenant.subscription_status.in_(["active", "trialing"])))):
            for job_type, agent, key, payload in due_jobs(now_local, settings, paused):
                q.enqueue(s, tenant_id=tenant_id, type=job_type, bot=agent, idempotency_key=key, payload=payload)


def main() -> None:
    import argparse

    from mktflow import checks
    from mktflow.logs import setup_logging

    parser = argparse.ArgumentParser(description="MktFlow scheduler")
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
