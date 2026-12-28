"""Demo and assessment scheduling: open slots from the business's published hours, without double booking."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from mktflow.models import Meeting, Tenant, utcnow

DEFAULT = {"weekdays": [0, 1, 2, 3, 4], "start_hour": 9, "end_hour": 17, "slot_minutes": 30, "timezone": "America/New_York",
           "min_notice_hours": 12, "days_ahead": 14, "kind": "demo"}


def config(t: Tenant) -> dict:
    return {**DEFAULT, **(t.booking or {})}


def slots(session: Session, t: Tenant, start: date | None = None, days: int | None = None) -> list[dict]:
    """Free slots as UTC naive datetimes plus their local label."""
    c = config(t)
    tz = ZoneInfo(c["timezone"])
    now = utcnow()
    earliest = now + timedelta(hours=c["min_notice_hours"])
    first = start or datetime.now(tz).date()
    taken = {m.starts_at for m in session.scalars(select(Meeting).where(Meeting.tenant_id == t.id, Meeting.status == "booked",
                                                                        Meeting.starts_at >= now))}
    out = []
    for d in range(days or c["days_ahead"]):
        day = first + timedelta(days=d)
        if day.weekday() not in c["weekdays"]:
            continue
        local = datetime(day.year, day.month, day.day, c["start_hour"], tzinfo=tz)
        end = local.replace(hour=c["end_hour"])
        while local + timedelta(minutes=c["slot_minutes"]) <= end:
            utc = local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
            if utc >= earliest and utc not in taken:
                out.append({"starts_at": utc.isoformat(), "label": local.strftime("%a %b %d, %I:%M %p %Z")})
            local += timedelta(minutes=c["slot_minutes"])
    return out


def is_open(session: Session, t: Tenant, starts_at: datetime) -> bool:
    c = config(t)
    days = (starts_at.date() - utcnow().date()).days + 2
    return starts_at.isoformat() in {s["starts_at"] for s in slots(session, t, days=max(1, min(days, c["days_ahead"] + 1)))}
