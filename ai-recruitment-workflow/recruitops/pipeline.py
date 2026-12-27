"""Master orchestrator rules: the pipeline every candidate moves through, and who may move them.

Agents prepare information; people move candidates. ``move`` is the only way an Application changes stage, and
it refuses transitions that skip a gate (consent, notice, candidate approval, employer decision).
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy.orm import Session

from recruitops import audit, compliance
from recruitops import queue as q
from recruitops.config import Settings
from recruitops.models import (
    Application,
    Placement,
    Requisition,
    StageEvent,
    Submission,
    Task,
    utcnow,
)

STAGES = ["sourced", "contacted", "interested", "screening", "assessment", "interview", "submitted",
          "employer_interview", "offer", "placed", "rejected", "withdrawn"]

TRANSITIONS: dict[str, set[str]] = {
    "sourced": {"contacted", "interested", "rejected", "withdrawn"},
    "contacted": {"interested", "rejected", "withdrawn"},
    "interested": {"screening", "rejected", "withdrawn"},
    "screening": {"assessment", "interview", "rejected", "withdrawn"},
    "assessment": {"interview", "rejected", "withdrawn"},
    "interview": {"submitted", "assessment", "rejected", "withdrawn"},
    "submitted": {"employer_interview", "offer", "rejected", "withdrawn"},
    "employer_interview": {"offer", "rejected", "withdrawn"},
    "offer": {"placed", "rejected", "withdrawn"},
    "placed": set(),
    "rejected": {"screening"},  # human review / reconsideration may reopen
    "withdrawn": {"interested"},
}

# Stages only the employer (or a recruiter recording the employer's decision) may set.
EMPLOYER_STAGES = {"employer_interview", "offer"}

# Rejections must cite a job-related reason. "Other" needs a written note.
REJECTION_REASONS = {
    "missing_required_qualification": "Does not meet a required qualification for this role",
    "insufficient_relevant_experience": "Relevant experience does not match the role's documented level",
    "assessment_below_standard": "Standardized exercise did not meet the rubric's documented standard",
    "interview_feedback": "Structured interview feedback on the role's criteria",
    "compensation_mismatch": "Compensation expectations outside the approved range",
    "location_or_work_mode": "Work location or mode does not match the role",
    "work_authorization": "Work authorization requirements of the role are not met",
    "clearance_requirement_not_met": "Required clearance not confirmed through the authorized process",
    "role_filled": "Role filled or closed",
    "employer_declined": "Employer's decision",
    "unresponsive": "No response from the candidate",
    "other": "Other (note required)",
}


STATUS_UPDATES = {
    "submitted": "With your approval, we have presented your application to the employer. We will let you know as "
                 "soon as they respond.",
    "employer_interview": "Good news: the employer would like to interview you. We will be in touch about times.",
}


class PipelineError(Exception):
    pass


def move(session: Session, app: Application, to_stage: str, actor: str, settings: Settings, *,
         reason: str | None = None, note: str | None = None, via_employer: bool = False) -> Application:
    if to_stage not in STAGES:
        raise PipelineError(f"unknown stage {to_stage}")
    if to_stage not in TRANSITIONS[app.stage]:
        raise PipelineError(f"cannot move from {app.stage} to {to_stage}")
    req = session.get(Requisition, app.requisition_id)

    if to_stage in ("interested", "screening") and not compliance.has_consent(session, app.candidate_id, "processing"):
        raise PipelineError("the candidate has not agreed to the processing of their application data")
    if to_stage == "screening" and req.criteria_approved_at is None:
        raise PipelineError("approve the requisition's criteria before screening anyone")
    if to_stage == "submitted":
        sub = session.query(Submission).filter_by(application_id=app.id).first()
        if sub is None or sub.status != "sent":
            raise PipelineError("submit through the submission flow (candidate and recruiter approval)")
    if to_stage in EMPLOYER_STAGES and not via_employer and not note:
        raise PipelineError("record whose decision this is (employer contact and date) in the note")
    if to_stage == "placed" and session.query(Placement).filter_by(application_id=app.id).first() is None:
        raise PipelineError("record the placement (salary, start date) first")
    if to_stage == "rejected":
        if reason not in REJECTION_REASONS:
            raise PipelineError(f"a job-related reason is required: one of {sorted(REJECTION_REASONS)}")
        if reason == "other" and not (note and note.strip()):
            raise PipelineError("explain an 'other' rejection in the note")

    from_stage = app.stage
    app.stage = to_stage
    app.stage_changed_at = utcnow()
    app.stage_changed_by = actor
    if to_stage == "rejected":
        app.rejection_reason, app.rejection_note = reason, note
        _adverse_outcome_follow_up(session, app, req, settings, actor)
    session.add(StageEvent(tenant_id=app.tenant_id, application_id=app.id, from_stage=from_stage, to_stage=to_stage,
                           actor=actor, ai_involved=app.ai_involved))
    audit.record(session, app.tenant_id, actor, "application.moved", "application", app.id, None,
                 from_stage=from_stage, to_stage=to_stage, reason=reason)
    _after_move(session, app, req, to_stage)
    return app


def _after_move(session: Session, app: Application, req: Requisition, to_stage: str) -> None:
    """Enqueue the agent work a stage implies. Everything they do is preparation for the next human decision."""
    def job(type_: str, agent: str, key: str, **payload):
        q.enqueue(session, tenant_id=app.tenant_id, type=type_, bot=agent, idempotency_key=key,
                  candidate_id=app.candidate_id, payload={"application_id": app.id, **payload})

    if to_stage == "screening":
        job("compliance.ai_notice", "compliance", f"ai-notice:{app.id}")
        job("qualification.extract", "qualification", f"evidence:{app.id}:v{req.criteria_version}")
    elif to_stage == "assessment":
        job("assessment.assign", "assessment", f"assess:{app.id}")
    elif to_stage == "interview":
        job("interview.propose", "interview", f"interview:{app.id}:technical", kind="technical")
    elif to_stage in STATUS_UPDATES:  # keep the candidate informed (communication agent, approved template)
        q.enqueue(session, tenant_id=app.tenant_id, type="communication.template", bot="communication",
                  idempotency_key=f"status:{app.id}:{to_stage}", candidate_id=app.candidate_id,
                  payload={"candidate_id": app.candidate_id, "template": "status_update", "key": f"status-msg:{app.id}:{to_stage}",
                           "values": {"role": req.title, "text": STATUS_UPDATES[to_stage]}})
    elif to_stage == "placed":
        req.status = "filled"
        req.filled_at = utcnow()


def _adverse_outcome_follow_up(session: Session, app: Application, req: Requisition, settings: Settings,
                               actor: str) -> None:
    """Colorado SB 26-189: when an automated decision-making tool materially influenced an adverse outcome, a
    plain-language explanation is due within 30 days. Applied when AI output was shown to reviewers and the role
    is in a jurisdiction that requires it."""
    if not app.ai_involved or not compliance.explanation_required(req.jurisdictions or []):
        return
    due = date.today() + timedelta(days=settings.adverse_explanation_days)
    app.adverse_explanation_due = due
    session.add(Task(tenant_id=app.tenant_id, candidate_id=app.candidate_id, application_id=app.id,
                     kind="adverse_explanation", title="Send the AI-use explanation for this outcome",
                     due_date=due, assignee=actor.removeprefix("user:"), detail={"reason": app.rejection_reason}))
    q.enqueue(session, tenant_id=app.tenant_id, type="compliance.adverse_explanation", bot="compliance",
              idempotency_key=f"adverse-explanation:{app.id}", candidate_id=app.candidate_id,
              payload={"application_id": app.id})
