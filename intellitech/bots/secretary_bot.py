"""Bot 5: AI secretary. Meeting options and booking, missing-document follow-ups, daily briefing."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from intellitech import queue as q
from intellitech.bots.base import BotContext, handles
from intellitech.models import (
    Appointment,
    Approval,
    ApprovalStatus,
    Document,
    EmailMessage,
    FollowUpTask,
    utcnow,
)

BOT = "secretary"
EXPECTED_MONTHLY = {"bank_statement": "bank statement"}


def _to_utc(local: datetime) -> datetime:
    return local.astimezone(UTC).replace(tzinfo=None)


def find_slots(busy: list[tuple[datetime, datetime]], start_day: date, days: int, tz: ZoneInfo, open_h: int,
               close_h: int, length: timedelta, want: int = 3) -> list[datetime]:
    """Free slots on the hour, at most one per day, spread across the week. Returns tz-aware local datetimes."""
    out = []
    for offset in range(days):
        day = start_day + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        hour_order = [10, 14, 11, 15, 9, 13, 16]  # prefer mid-morning / mid-afternoon
        for h in hour_order:
            if not (open_h <= h and h + length.total_seconds() / 3600 <= close_h):
                continue
            s_local = datetime.combine(day, time(h), tz)
            s, e = _to_utc(s_local), _to_utc(s_local + length)
            if all(e <= b0 or s >= b1 for b0, b1 in busy):
                out.append(s_local)
                break
        if len(out) >= want:
            break
    return out


def _next_week_start(now_local: datetime) -> date:
    return (now_local + timedelta(days=7 - now_local.weekday())).date()


@handles("secretary.propose_meeting", BOT)
def propose_meeting(ctx: BotContext) -> dict:
    ctx.decide("calendar.propose_slots")
    s = ctx.settings
    tz = ZoneInfo(s.firm_timezone)
    client = ctx.client(ctx.job.client_id)
    start_day = _next_week_start(datetime.now(tz))
    window_start = _to_utc(datetime.combine(start_day, time(0), tz))
    window_end = window_start + timedelta(days=7)
    busy = ctx.calendar.busy(window_start, window_end)
    length = timedelta(minutes=s.meeting_length_minutes)
    slots = find_slots(busy, start_day, 7, tz, s.business_hours_start, s.business_hours_end, length)
    labels, ids = [], []
    for slot in slots:
        appt = Appointment(tenant_id=ctx.tenant_id, client_id=client.id if client else None,
                           title=f"Meeting with {client.name if client else 'client'}",
                           start=_to_utc(slot), end=_to_utc(slot + length), status="proposed")
        ctx.session.add(appt)
        ctx.session.flush()
        ids.append(appt.id)
        labels.append(slot.strftime("%A %B %-d at %-I:%M %p %Z"))
    ctx.audit("calendar.slots_proposed", count=len(slots))
    if not slots:
        ctx.create_task("scheduling", f"No free slots next week for {client.name if client else 'client'}")
    return {"slots": labels, "appointment_ids": ids}


@handles("secretary.book_meeting", BOT)
def book_meeting(ctx: BotContext) -> dict:
    ctx.require_authorization("calendar.book")
    appt = ctx.session.get(Appointment, ctx.payload["appointment_id"])
    if appt is None or appt.tenant_id != ctx.tenant_id:
        raise q.PermanentError("appointment not found")
    if appt.status == "confirmed":
        return {"event_id": appt.calendar_event_id, "already_booked": True}
    if any(not (appt.end <= b0 or appt.start >= b1) for b0, b1 in ctx.calendar.busy(appt.start, appt.end)):
        raise q.PermanentError("slot is no longer free")
    attendees = ctx.payload.get("attendees", [])
    appt.calendar_event_id = ctx.calendar.create_event(appt.title, appt.start, appt.end, attendees)
    appt.status = "confirmed"
    for other in ctx.session.scalars(select(Appointment).where(
            Appointment.tenant_id == ctx.tenant_id, Appointment.client_id == appt.client_id,
            Appointment.status == "proposed", Appointment.id != appt.id)):
        other.status = "cancelled"
    ctx.audit("calendar.booked", "appointment", appt.id, event_id=appt.calendar_event_id)
    return {"event_id": appt.calendar_event_id}


@handles("secretary.missing_documents", BOT)
def missing_documents(ctx: BotContext) -> dict:
    """Check last month's expected documents for the client and open a follow-up for anything missing."""
    client = ctx.client(ctx.job.client_id)
    today = datetime.now(ZoneInfo(ctx.settings.firm_timezone)).date()
    last_month = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    have = {d.doc_type for d in ctx.session.scalars(select(Document).where(
        Document.tenant_id == ctx.tenant_id, Document.client_id == client.id, Document.period == last_month))}
    missing = [f"{label} for {last_month}" for kind, label in EXPECTED_MONTHLY.items() if kind not in have]
    if missing:
        ctx.create_task("missing_documents", f"{client.name}: missing {', '.join(missing)}",
                        assignee=client.assigned_accountant, due=today + timedelta(days=7),
                        detail={"missing": missing})
    return {"missing": missing}


@handles("secretary.daily_briefing", BOT)
def daily_briefing(ctx: BotContext) -> dict:
    tz = ZoneInfo(ctx.settings.firm_timezone)
    today_local = datetime.now(tz).date()
    day_start = _to_utc(datetime.combine(today_local, time(0), tz))
    day_end = day_start + timedelta(days=1)
    appts = ctx.session.scalars(select(Appointment).where(
        Appointment.tenant_id == ctx.tenant_id, Appointment.status == "confirmed",
        Appointment.start >= day_start, Appointment.start < day_end).order_by(Appointment.start)).all()
    tasks = ctx.session.scalars(select(FollowUpTask).where(
        FollowUpTask.tenant_id == ctx.tenant_id, FollowUpTask.status == "open")).all()
    approvals = ctx.session.scalars(select(Approval).where(
        Approval.tenant_id == ctx.tenant_id, Approval.status == ApprovalStatus.pending)).all()
    new_mail = ctx.session.scalars(select(EmailMessage).where(
        EmailMessage.tenant_id == ctx.tenant_id, EmailMessage.received_at >= utcnow() - timedelta(days=1))).all()
    urgent = [t for t in tasks if t.kind in ("irs_review", "workflow_escalation")]
    briefing = {
        "date": today_local.isoformat(),
        "appointments": [{"title": a.title, "start_utc": a.start.isoformat()} for a in appts],
        "urgent": [t.title for t in urgent],
        "open_tasks": len(tasks),
        "pending_approvals": len(approvals),
        "emails_last_24h": len(new_mail),
    }
    ctx.audit("briefing.prepared", open_tasks=len(tasks), pending_approvals=len(approvals))
    return briefing
