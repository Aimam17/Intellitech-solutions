"""Communication, orchestrator and monitoring agents (sections 03-04, 09B).

Communication drafts; the teacher approves; only then does anything reach a student or parent. The orchestrator
releases approved grades and writes them back to the LMS. Monitoring watches the queue, budgets and agreements and
deletes student records once a contract's retention period ends.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select

from eduflow import providers
from eduflow import queue as q
from eduflow.agents.base import AgentContext, NotAuthorized, handles
from eduflow.models import (
    Approval,
    ApprovalStatus,
    Assignment,
    Classroom,
    DataAgreement,
    Enrollment,
    Guardian,
    Job,
    JobStatus,
    LmsConnection,
    Message,
    Report,
    Student,
    Submission,
    Tenant,
    utcnow,
)
from eduflow.services import privacy, reports, rules

MESSAGE_ACTIONS = {"missing_work": "message.missing_work", "milestone": "message.milestone", "weekly_report": "report.release",
                   "semester_report": "report.release", "parent_message": "message.parent"}
TEMPLATES = {
    "missing_work": {"en": ("Reminder: {title}", "Hello,\n\n{first} has not turned in \"{title}\" (due {due}). Please check in "
                                                  "with {first} about finishing it, or contact the teacher with any questions.\n\n"
                                                  "Thank you."),
                     "es": ("Recordatorio: {title}", "Hola,\n\n{first} no ha entregado \"{title}\" (fecha {due}). Por favor "
                                                     "hable con {first} para terminarla, o comuníquese con el maestro.\n\nGracias.")},
    "milestone": {"en": ("Good news from class", "Hello,\n\n{first} has shown strong progress: {what}. Thank you for your "
                                                 "support at home.\n\nThe teacher"),
                  "es": ("Buenas noticias de la clase", "Hola,\n\n{first} ha mostrado un gran progreso: {what}. Gracias por "
                                                        "su apoyo en casa.\n\nEl maestro")},
}


# ---------------------------------------------------------------------------------------------- communication
@handles("notify.evaluate", "communication")
def evaluate(ctx: AgentContext) -> dict:
    created = drafted = 0
    for room in ctx.session.scalars(select(Classroom).where(Classroom.tenant_id == ctx.tenant_id)):
        for c in rules.evaluate(ctx.session, room, ctx.settings):
            n = ctx.notify(c.rule, c.audience, c.title, key=c.key, classroom_id=c.classroom_id, student_id=c.student_id,
                           detail=c.detail)
            if n is None:
                continue
            created += 1
            if c.message and c.student_id:
                drafted += _draft_messages(ctx, room, c)
    return {"notifications": created, "messages_drafted": drafted}


def _draft_messages(ctx: AgentContext, room: Classroom, c: rules.Candidate) -> int:
    student = ctx.session.get(Student, c.student_id)
    n = 0
    for g in ctx.session.scalars(select(Guardian).where(Guardian.student_id == student.id, Guardian.receives_reports.is_(True))):
        t = TEMPLATES[c.message].get(g.locale, TEMPLATES[c.message]["en"])
        what = (f"{c.detail.get('topic')}" if c.rule == "topic_mastery" else
                f"grade up {round(c.detail.get('to', 0) - c.detail.get('from', 0), 1)} points")
        subject = t[0].format(title=c.detail.get("title", ""))
        body = t[1].format(first=student.first_name, title=c.detail.get("title", ""), due=(c.detail.get("due_at") or "")[:10], what=what)
        m = Message(tenant_id=ctx.tenant_id, audience="guardian", student_id=student.id, guardian_id=g.id, to_address=g.email,
                    purpose=c.message, subject=subject, body=body, dedupe_key=f"{c.key}:{g.id}")
        ctx.session.add(m)
        ctx.session.flush()
        ctx.request_approval(MESSAGE_ACTIONS[c.message], f"Send to {g.relationship}: {subject}", payload={"message_id": m.id},
                             on_approve={"type": "message.send", "agent": "communication", "payload": {"message_id": m.id}},
                             on_reject={"type": "message.cancel", "agent": "communication", "payload": {"message_id": m.id}},
                             key=f"msg:{m.id}", classroom_id=room.id)
        n += 1
    return n


@handles("message.send", "communication")
def send(ctx: AgentContext) -> dict:
    m = ctx.owned(Message, ctx.payload["message_id"])
    if m is None:
        raise q.PermanentError("message not found")
    if m.status == "sent":
        return {"already": "sent"}
    ctx.require_authorization(MESSAGE_ACTIONS.get(m.purpose, "message.parent"))
    aid = ctx.payload.get("approval_id")
    appr = ctx.session.get(Approval, aid) if aid else None
    if appr is not None and appr.payload.get("message_id") not in (None, m.id) and m.id not in appr.payload.get("message_ids", []):
        raise NotAuthorized("message.send", "the approval is for another message")
    if not m.to_address:
        m.status = "failed"
        return {"error": "no address"}
    m.approved_by = appr.decided_by if appr else m.approved_by
    ctx.mail.send(m.to_address, m.subject, m.body, key=f"message:{m.id}")
    m.status, m.sent_at = "sent", utcnow()
    ctx.audit("message.sent", "message", m.id, purpose=m.purpose)
    return {"sent": m.id}


@handles("message.cancel", "communication")
def cancel(ctx: AgentContext) -> dict:
    m = ctx.owned(Message, ctx.payload["message_id"])
    if m is not None and m.status == "draft":
        m.status = "cancelled"
    return {"cancelled": bool(m)}


@handles("report.weekly", "communication")
def weekly_reports(ctx: AgentContext) -> dict:
    kind = ctx.payload.get("kind", "weekly")
    ctx.decide("report.draft")
    period = reports.period_for(kind)
    made = 0
    for room in ctx.session.scalars(select(Classroom).where(Classroom.tenant_id == ctx.tenant_id)):
        ids = []
        for s in ctx.session.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                                     .where(Enrollment.classroom_id == room.id, Student.deleted_at.is_(None))):
            existing = ctx.session.scalar(select(Report).where(Report.student_id == s.id, Report.kind == kind, Report.period == period,
                                                              Report.tenant_id == ctx.tenant_id))
            if existing is not None:
                continue
            facts = reports.facts(ctx.session, s, room, ctx.settings, kind)
            narrative = ctx.llm.report_narrative({**facts, "practice": facts["focus"]})
            r = Report(tenant_id=ctx.tenant_id, classroom_id=room.id, student_id=s.id, kind=kind, period=period, content=facts,
                       narrative=narrative)
            ctx.session.add(r)
            ctx.session.flush()
            ids.append(r.id)
        if ids:
            made += len(ids)
            ctx.request_approval("report.release", f"{len(ids)} {kind} reports for {room.name} ({period})",
                                 payload={"report_ids": ids},
                                 on_approve={"type": "report.release", "agent": "communication", "payload": {"report_ids": ids}},
                                 key=f"reports:{room.id}:{kind}:{period}", classroom_id=room.id)
    return {"reports": made, "period": period}


@handles("report.release", "communication")
def release_reports(ctx: AgentContext) -> dict:
    ctx.require_authorization("report.release")
    appr = ctx.session.get(Approval, ctx.payload["approval_id"])
    allowed = set(appr.payload.get("report_ids", []))
    sent = 0
    for rid in ctx.payload.get("report_ids", []):
        r = ctx.owned(Report, rid)
        if r is None or rid not in allowed or r.status == "released":
            continue
        r.status, r.approved_by = "released", appr.decided_by
        student = ctx.session.get(Student, r.student_id)
        room = ctx.session.get(Classroom, r.classroom_id)
        for g in ctx.session.scalars(select(Guardian).where(Guardian.student_id == student.id, Guardian.receives_reports.is_(True))):
            subject, body = reports.render(r, student, room, g.locale)
            m = Message(tenant_id=ctx.tenant_id, audience="guardian", student_id=student.id, guardian_id=g.id, to_address=g.email,
                        purpose=f"{r.kind}_report", subject=subject, body=body, status="approved", approved_by=appr.decided_by,
                        dedupe_key=f"report:{r.id}:{g.id}")
            ctx.session.add(m)
            ctx.session.flush()
            ctx.mail.send(g.email, subject, body, key=f"message:{m.id}")
            m.status, m.sent_at = "sent", utcnow()
            sent += 1
    ctx.audit("reports.released", "approval", appr.id, reports=len(allowed), emails=sent)
    return {"released": len(allowed), "emails": sent}


# ---------------------------------------------------------------------------------------------- orchestrator
@handles("grades.release", "orchestrator")
def release(ctx: AgentContext) -> dict:
    ctx.require_authorization("grade.release")
    appr = ctx.session.get(Approval, ctx.payload["approval_id"])
    allowed = set(appr.payload.get("submission_ids", []))
    released = []
    for sid in ctx.payload.get("submission_ids", []):
        sub = ctx.owned(Submission, sid)
        if sub is None or sid not in allowed or sub.status != "approved" or sub.approved_score is None:
            continue
        sub.status, sub.released_at = "released", utcnow()
        released.append(sub.id)
    ctx.audit("grades.released", "approval", appr.id, submissions=len(released))
    if released and ctx.payload.get("lms_passback"):
        ctx.enqueue("lms.passback", "orchestrator", {"submission_ids": released, "approval_id": appr.id},
                    key=f"passback:{appr.id}")
    return {"released": len(released)}


@handles("lms.passback", "orchestrator")
def passback(ctx: AgentContext) -> dict:
    aid = ctx.payload.get("approval_id")
    appr = ctx.session.get(Approval, aid) if aid else None
    if (appr is None or appr.tenant_id != ctx.tenant_id or appr.status != ApprovalStatus.approved
            or appr.action not in ("grade.release", "lms.grade_passback") or not appr.payload.get("lms_passback")):
        raise NotAuthorized("lms.grade_passback", "requires the teacher's approved release with LMS passback")
    posted, errors = 0, []
    for sid in ctx.payload.get("submission_ids", []):
        sub = ctx.owned(Submission, sid)
        if sub is None or sub.status != "released" or sub.lms_synced_at or sid not in appr.payload.get("submission_ids", []):
            continue
        a = ctx.session.get(Assignment, sub.assignment_id)
        room = ctx.session.get(Classroom, a.classroom_id)
        student = ctx.session.get(Student, sub.student_id)
        conn = ctx.session.scalar(select(LmsConnection).where(LmsConnection.tenant_id == ctx.tenant_id,
                                                              LmsConnection.provider == room.lms_provider))
        if conn is None or not conn.grade_passback or not room.lms_course_id or not student.lms_user_id:
            continue
        lms = providers.lms_for(ctx.settings, conn)
        try:
            if not a.lms_coursework_id:
                a.lms_coursework_id = lms.ensure_coursework(room.lms_course_id, a.title, a.total_points)
            lms.post_grade(room.lms_course_id, a.lms_coursework_id, student.lms_user_id, sub.approved_score, a.total_points)
            sub.lms_synced_at = utcnow()
            posted += 1
        except Exception as e:  # noqa: BLE001 - one failure must not block the class; reported to the teacher
            errors.append(type(e).__name__)
    if errors:
        ctx.notify("lms_sync_failed", "teacher", f"{len(errors)} grade(s) could not be sent to the LMS",
                   key=f"lmsfail:{ctx.job.id}", detail={"errors": errors[:5]})
    ctx.audit("lms.grades_posted", "approval", appr.id, posted=posted, failed=len(errors))
    return {"posted": posted, "failed": len(errors)}


@handles("lms.sync_rosters", "orchestrator")
def sync_rosters(ctx: AgentContext) -> dict:
    ctx.decide("lms.roster_import")
    from eduflow import plans

    added = 0
    for conn in ctx.session.scalars(select(LmsConnection).where(LmsConnection.tenant_id == ctx.tenant_id,
                                                                LmsConnection.status == "connected")):
        lms = providers.lms_for(ctx.settings, conn)
        for rc in lms.classes():
            room = ctx.session.scalar(select(Classroom).where(Classroom.tenant_id == ctx.tenant_id, Classroom.lms_provider == conn.provider,
                                                              Classroom.lms_course_id == rc.external_id))
            if room is None:
                continue  # the teacher links a class first; rosters never create classes on their own
            for st in rc.students:
                s = ctx.session.scalar(select(Student).where(Student.tenant_id == ctx.tenant_id, Student.lms_user_id == st["external_id"]))
                if s is None:
                    limit = plans.plan(ctx.tenant).get("students")
                    if limit is not None and plans.student_count(ctx.session, ctx.tenant_id) >= limit:
                        ctx.notify("plan_limit", "teacher", "Roster sync stopped at the plan's student limit",
                                   key=f"limit:{room.id}:{utcnow().date()}", classroom_id=room.id)
                        break
                    s = Student(tenant_id=ctx.tenant_id, first_name=st.get("first_name", ""), last_name=st.get("last_name", ""),
                                lms_user_id=st["external_id"], external_id=st["external_id"], grade_level=room.grade_level,
                                under_13=room.grade_level <= 7)
                    ctx.session.add(s)
                    ctx.session.flush()
                    added += 1
                if not ctx.session.scalar(select(Enrollment.id).where(Enrollment.classroom_id == room.id, Enrollment.student_id == s.id)):
                    ctx.session.add(Enrollment(tenant_id=ctx.tenant_id, classroom_id=room.id, student_id=s.id))
        conn.last_sync_at = utcnow()
    return {"students_added": added}


# ---------------------------------------------------------------------------------------------- monitoring
@handles("monitoring.daily", "monitoring")
def daily(ctx: AgentContext) -> dict:
    ctx.decide("monitoring.daily")
    now = utcnow()
    dead = ctx.session.scalar(select(func.count(Job.id)).where(Job.tenant_id == ctx.tenant_id, Job.status == JobStatus.dead,
                                                               Job.updated_at >= now - timedelta(days=1))) or 0
    stale = list(ctx.session.scalars(select(Approval).where(Approval.tenant_id == ctx.tenant_id, Approval.status == ApprovalStatus.pending,
                                                            Approval.created_at < now - timedelta(hours=ctx.settings.approval_escalation_hours))))
    for a in stale:
        ctx.notify("approval_waiting", "teacher", f"Waiting for you since {a.created_at:%b %d}: {a.summary[:120]}",
                   key=f"stale:{a.id}", classroom_id=a.classroom_id)
    soon = list(ctx.session.scalars(select(DataAgreement).where(DataAgreement.tenant_id == ctx.tenant_id,
                                                                DataAgreement.expires_on.is_not(None),
                                                                DataAgreement.expires_on <= (now + timedelta(days=30)).date())))
    for d in soon:
        ctx.notify("agreement_expiring", "admin", f"{d.kind} with {d.counterparty} expires {d.expires_on}", key=f"agreement:{d.id}")
    spend = ctx.month_spend()
    budget = ctx.settings.llm_monthly_budget_usd
    if budget and float(spend) >= 0.8 * budget:
        ctx.notify("budget", "admin", f"AI spend at {float(spend) / budget:.0%} of the monthly budget",
                   key=f"budget:{now:%Y-%m}:{int(float(spend) / budget * 10)}")
    ctx.enqueue("calibration.update", "grading_qa", key=f"calibrate:{ctx.tenant_id}:{now.date()}")
    return {"dead_jobs_24h": dead, "stale_approvals": len(stale), "agreements_expiring": len(soon), "ai_spend": str(spend)}


@handles("privacy.retention_sweep", "monitoring")
def retention(ctx: AgentContext) -> dict:
    ctx.decide("privacy.retention")
    t = ctx.session.get(Tenant, ctx.tenant_id)
    if t.contract_ends_on is None:
        return {"skipped": "no contract end date"}
    due = t.contract_ends_on + timedelta(days=ctx.settings.student_retention_days_after_contract)
    if utcnow().date() < due:
        return {"due": due.isoformat()}
    n = 0
    for s in ctx.session.scalars(select(Student).where(Student.tenant_id == ctx.tenant_id, Student.deleted_at.is_(None))):
        privacy.delete_student(ctx.session, s, ctx.store, f"agent:{ctx.agent}", "retention after contract end")
        n += 1
    return {"deleted": n}
