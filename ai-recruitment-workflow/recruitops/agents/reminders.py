"""Interview reminders by text, for candidates who turned them on in their portal (see recruitops.sms).

``interview.sms_reminder_sweep`` runs hourly and queues one ``interview.sms_reminder`` per scheduled interview that
starts in about ``sms_reminder_hours``. The job key carries the start time, so a rescheduled interview gets a new
reminder and a repeated sweep never sends a second one. The reminder checks consent again just before sending.
"""

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from recruitops import audit, compliance, providers
from recruitops.agents.base import AgentContext, handles
from recruitops.integrations.sms import SMSError
from recruitops.models import Application, Candidate, Interview, utcnow
from recruitops.queue import Reschedule


@handles("interview.sms_reminder_sweep", "interview")
def sweep(ctx: AgentContext) -> dict:
    if ctx.settings.sms_provider == "off":
        return {"skipped": "text reminders off"}
    now = utcnow()
    lead = timedelta(hours=ctx.settings.sms_reminder_hours)
    rows = ctx.session.execute(
        select(Interview, Candidate).join(Application, Application.id == Interview.application_id)
        .join(Candidate, Candidate.id == Application.candidate_id)
        .where(Interview.tenant_id == ctx.tenant_id, Interview.status == "scheduled", Interview.start_at.is_not(None),
               Interview.start_at >= now + lead - timedelta(hours=1), Interview.start_at < now + lead + timedelta(hours=1),
               Candidate.sms_phone.is_not(None))).all()
    queued = 0
    for itv, cand in rows:
        if itv.start_at is None or not compliance.has_consent(ctx.session, cand.id, "sms_reminders"):
            continue
        key = f"sms-reminder:{itv.id}:{itv.start_at.isoformat()}"
        ctx.enqueue("interview.sms_reminder", "interview", {"interview_id": itv.id}, key=key)
        queued += 1
    return {"queued": queued}


@handles("interview.sms_reminder", "interview")
def remind(ctx: AgentContext) -> dict:
    from recruitops.sms import _agency_name, reminder_text

    itv = ctx.session.get(Interview, ctx.job.payload["interview_id"])
    if itv is None or itv.tenant_id != ctx.tenant_id or itv.status != "scheduled" or itv.start_at is None:
        return {"skipped": "interview no longer scheduled"}
    app = ctx.session.get(Application, itv.application_id)
    cand = ctx.session.get(Candidate, app.candidate_id) if app else None
    if cand is None or not cand.sms_phone or not compliance.has_consent(ctx.session, cand.id, "sms_reminders"):
        return {"skipped": "text reminders off"}
    if itv.start_at <= utcnow():
        return {"skipped": "interview already started"}
    sms = providers.sms_for(ctx.tenant_id, ctx.settings)
    if sms is None:
        return {"skipped": "text provider not configured"}
    tz = ZoneInfo(ctx.settings.firm_timezone)
    local = itv.start_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
    when = local.strftime("%a %b %-d at %-I:%M %p %Z")
    try:
        sid = sms.send(cand.sms_phone, reminder_text(_agency_name(ctx.session, ctx.tenant_id), when, itv.duration_minutes))
    except SMSError as e:
        raise Reschedule(600, str(e)) from e
    audit.record(ctx.session, ctx.tenant_id, f"agent:{ctx.agent}", "sms_reminder.sent", "interview", itv.id,
                 ctx.job.correlation_id, provider_id=sid)
    return {"sent": True}
