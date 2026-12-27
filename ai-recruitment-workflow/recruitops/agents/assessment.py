"""Assessment, verification and interview-coordination agents."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from recruitops import compliance, plans
from recruitops.agents.base import AgentContext, NotAuthorized, handles
from recruitops.models import (
    Application,
    Assessment,
    AssessmentAssignment,
    EvidenceReport,
    Interview,
    Requisition,
    Verification,
    utcnow,
)
from recruitops.queue import Reschedule


# ------------------------------------------------------------------------------------------ assessment
@handles("assessment.assign", "assessment")
def assign(ctx: AgentContext) -> dict:
    """Send the requisition's frozen, standardized exercise(s). Same version for every candidate on the role."""
    app = ctx.application()
    if app is None or app.stage != "assessment":
        return {"skipped": "not in assessment"}
    req = ctx.session.get(Requisition, app.requisition_id)
    created = []
    for aid in req.assessment_ids or []:
        a = ctx.owned(Assessment, aid)
        if a is None:
            continue
        exists = ctx.session.scalar(select(AssessmentAssignment).where(AssessmentAssignment.application_id == app.id,
                                                                       AssessmentAssignment.assessment_id == a.id))
        if exists:
            continue
        due = utcnow() + timedelta(days=7)
        asg = AssessmentAssignment(tenant_id=ctx.tenant_id, application_id=app.id, assessment_id=a.id,
                                   assessment_version=a.version, due_at=due)
        ctx.session.add(asg)
        ctx.session.flush()
        plans.meter(ctx.session, ctx.tenant, "talentassess", "assessment_assignment", asg.id)
        created.append(a)
    if not created:
        return {"assigned": 0}
    first = created[0]
    ctx.enqueue("communication.template", "communication",
                {"candidate_id": app.candidate_id, "template": "assessment_invite", "with_portal_link": True,
                 "values": {"role": req.title, "title": first.title, "minutes": first.time_limit_minutes,
                            "due": (utcnow() + timedelta(days=7)).strftime("%A %d %B")},
                 "key": f"assessment-invite:{app.id}"},
                key=f"assessment-invite-job:{app.id}", candidate_id=app.candidate_id)
    return {"assigned": len(created)}


@handles("assessment.summarize", "assessment")
def summarize(ctx: AgentContext) -> dict:
    asg = ctx.owned(AssessmentAssignment, ctx.payload["assignment_id"])
    if asg is None or asg.status != "submitted":
        return {"skipped": "not submitted"}
    app = ctx.session.get(Application, asg.application_id)
    a = ctx.session.get(Assessment, asg.assessment_id)
    if app.review_mode == "ai_assisted" and asg.submission_text:
        asg.ai_summary = ctx.llm.summarize_submission(a.rubric, asg.submission_text)
        app.ai_involved = True
    req = ctx.session.get(Requisition, app.requisition_id)
    ctx.create_task("assessment_scoring", f"Score the exercise '{a.title}' against its rubric", application_id=app.id,
                    assignee=req.owner, detail={"assignment_id": asg.id})
    return {"summarized": bool(asg.ai_summary)}


# ------------------------------------------------------------------------------------------ verification
@handles("verification.run", "verification")
def verify(ctx: AgentContext) -> dict:
    v = ctx.owned(Verification, ctx.payload["verification_id"])
    if v is None:
        return {"skipped": "not found"}
    purpose = "background_check" if v.is_consumer_report else "verification"
    if not compliance.has_consent(ctx.session, v.candidate_id, purpose):
        raise NotAuthorized("verification.request", f"the candidate has not authorized this check ({purpose})")
    if v.kind == "clearance":
        # Clearance is confirmed only through the authorized process (e.g. the sponsoring FSO), by a person.
        ctx.create_task("clearance_verification", "Confirm clearance through the authorized process (FSO/DISS); "
                        "record the result yourself", candidate_id=v.candidate_id, detail={"verification_id": v.id})
        v.provider, v.status = "manual", "requested"
        return {"manual": True}
    if v.provider_ref is None:
        v.provider = ctx.verifier.name
        v.provider_ref = ctx.verifier.request(v.kind, v.claim, {"candidate_id": v.candidate_id})
        if v.provider == "manual":
            ctx.create_task("verification", f"Verify {v.kind}: {v.claim}", candidate_id=v.candidate_id,
                            detail={"verification_id": v.id})
            return {"manual": True}
    res = ctx.verifier.result(v.provider_ref)
    if res.status == "pending":
        raise Reschedule(3600, "verification pending", keep_changes=True)
    v.status, v.result, v.discrepancies = res.status, res.reported, res.discrepancies
    plans.meter(ctx.session, ctx.tenant, "talentverify", "verification", v.id)
    if res.status in ("discrepancy", "unable_to_verify"):
        # Never an automatic rejection: a person investigates and the candidate can explain.
        ctx.create_task("verification_review", f"{v.kind} check: {res.status.replace('_', ' ')} — review and ask the "
                        "candidate before drawing conclusions", candidate_id=v.candidate_id,
                        application_id=v.application_id, detail={"verification_id": v.id})
    ctx.audit("verification.completed", "verification", v.id, status=res.status)
    return {"status": res.status}


# ------------------------------------------------------------------------------------------ interviews
def _slots(ctx: AgentContext, minutes: int, count: int = 4) -> list[str]:
    tz = ZoneInfo(ctx.settings.firm_timezone)
    now = datetime.now(tz)
    day = (now + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
    out = []
    while len(out) < count and (day - now).days < 10:
        if day.weekday() < 5:
            for hour in (10, 13, 15):
                start = day.replace(hour=hour)
                end = start + timedelta(minutes=minutes)
                busy = ctx.calendar.busy(start.astimezone(ZoneInfo("UTC")).replace(tzinfo=None),
                                         end.astimezone(ZoneInfo("UTC")).replace(tzinfo=None))
                if not busy and len(out) < count:
                    out.append(start.isoformat())
        day += timedelta(days=1)
    return out


@handles("interview.propose", "interview")
def propose(ctx: AgentContext) -> dict:
    app = ctx.application()
    if app is None:
        return {"skipped": "not found"}
    kind = ctx.payload.get("kind", "technical")
    req = ctx.session.get(Requisition, app.requisition_id)
    itv = ctx.session.scalar(select(Interview).where(Interview.application_id == app.id, Interview.kind == kind,
                                                     Interview.status.in_(["proposed", "scheduled"])))
    if itv is None:
        itv = Interview(tenant_id=ctx.tenant_id, application_id=app.id, kind=kind,
                        interviewers=[req.owner] if req.owner else [], duration_minutes=45 if kind != "employer" else 60)
        ctx.session.add(itv)
    itv.proposed_slots = _slots(ctx, itv.duration_minutes)
    ctx.session.flush()
    ctx.enqueue("interview.guide", "interview", {"requisition_id": req.id}, key=f"guide:{req.id}:v{req.criteria_version}")
    ctx.enqueue("communication.template", "communication",
                {"candidate_id": app.candidate_id, "template": "interview_slots", "with_portal_link": True,
                 "values": {"role": req.title, "kind": kind.replace("_", " "), "minutes": itv.duration_minutes},
                 "key": f"slots:{itv.id}"}, key=f"slots-job:{itv.id}", candidate_id=app.candidate_id)
    return {"interview_id": itv.id, "slots": itv.proposed_slots}


@handles("interview.book", "interview")
def book(ctx: AgentContext) -> dict:
    itv = ctx.owned(Interview, ctx.payload["interview_id"])
    if itv is None or itv.status != "proposed":
        return {"skipped": "not bookable"}
    slot = ctx.payload["slot"]
    if slot not in itv.proposed_slots:
        raise NotAuthorized("interview.book", "slot was not offered")
    start = datetime.fromisoformat(slot)
    start_utc = start.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    end_utc = start_utc + timedelta(minutes=itv.duration_minutes)
    if ctx.calendar.busy(start_utc, end_utc):
        itv.proposed_slots = [s for s in itv.proposed_slots if s != slot]
        return {"conflict": True}
    app = ctx.session.get(Application, itv.application_id)
    cand = ctx.candidate(app.candidate_id)
    req = ctx.session.get(Requisition, app.requisition_id)
    itv.calendar_event_id = ctx.calendar.create_event(f"{itv.kind.title()} interview: {req.title}", start_utc, end_utc,
                                                      [cand.email, *itv.interviewers])
    itv.start_at, itv.status = start_utc, "scheduled"
    ctx.enqueue("communication.template", "communication",
                {"candidate_id": cand.id, "template": "interview_confirmed",
                 "values": {"role": req.title, "kind": itv.kind, "when": start.strftime("%A %d %B, %H:%M"),
                            "tz": ctx.settings.firm_timezone}, "key": f"confirmed:{itv.id}"},
                key=f"confirmed-job:{itv.id}", candidate_id=cand.id)
    return {"event": itv.calendar_event_id}


@handles("interview.guide", "interview")
def guide(ctx: AgentContext) -> dict:
    """Structured interview guide: the same questions, from the approved criteria, for every candidate."""
    req = ctx.requisition(ctx.payload["requisition_id"])
    if req is None or not req.criteria_approved_at:
        return {"skipped": "criteria not approved"}
    questions = [{"id": f"q{i}", "criterion_id": c["id"],
                  "question": f"Tell us about a specific time you worked with: {c['text']}. What was your role, what "
                              "did you decide, and what was the result?",
                  "scale": "Meets / Partially / Not demonstrated, with notes on what was said"}
                 for i, c in enumerate(req.criteria, start=1) if c["category"] in ("skill", "experience", "certification")]
    req.interview_guide = {"version": req.criteria_version, "questions": questions,
                           "rules": ["Ask every candidate the same questions in the same order.",
                                     "Record what was said, not impressions of the person.",
                                     "Do not ask about age, family, health, religion, nationality or other protected topics."]}
    return {"questions": len(questions)}


@handles("interview.summarize", "interview")
def summarize_notes(ctx: AgentContext) -> dict:
    itv = ctx.owned(Interview, ctx.payload["interview_id"])
    if itv is None or not itv.notes:
        return {"skipped": "no notes"}
    app = ctx.session.get(Application, itv.application_id)
    if app.review_mode != "ai_assisted":
        return {"skipped": "human-only review"}
    itv.summary = ctx.llm.summarize_notes(itv.notes)
    app.ai_involved = True
    return {"summarized": True}


def evidence_for(ctx: AgentContext, application_id: str) -> EvidenceReport | None:
    return ctx.session.scalar(select(EvidenceReport).where(EvidenceReport.application_id == application_id)
                              .order_by(EvidenceReport.created_at.desc()).limit(1))
