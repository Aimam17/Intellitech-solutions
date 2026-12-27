"""Governance policy: what the agents may do on their own, what needs a person, and what nobody's agent does.

The proposal's rule is that conventional software enforces sensitive actions and AI never makes a hiring
decision. Every action an agent takes that reaches a person, changes a pipeline or touches money passes
through ``decide``; unknown actions fail closed.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from recruitops.config import Settings


class Mode(str, enum.Enum):
    AUTOMATIC = "automatic"  # agent may act; still audited
    APPROVAL = "approval"  # agent prepares, a person with the named role approves, then the agent executes
    HUMAN_ONLY = "human_only"  # a person does it in the dashboard/portal; agents only prepare information
    FORBIDDEN = "forbidden"  # never done by the platform at all


@dataclass(frozen=True)
class Decision:
    action: str
    mode: Mode
    reason: str
    required_role: str = "recruiter"

    @property
    def agent_may_execute(self) -> bool:
        return self.mode is Mode.AUTOMATIC


_RULES: dict[str, tuple[Mode, str, str]] = {
    # ---- preparation: automatic
    "lead.discover": (Mode.AUTOMATIC, "Reading public job-board APIs for target companies is automatic.", "none"),
    "lead.brief": (Mode.AUTOMATIC, "Preparing a sales brief is internal.", "none"),
    "requisition.draft_criteria": (Mode.AUTOMATIC, "Drafting job-related criteria is automatic; a person approves them.", "none"),
    "sourcing.search": (Mode.AUTOMATIC, "Searching the agency's own authorized pool is automatic.", "none"),
    "document.extract": (Mode.AUTOMATIC, "Text extraction from a clean, consented document is automatic.", "none"),
    "qualification.extract_evidence": (Mode.AUTOMATIC, "Evidence extraction is allowed after notice and consent.", "none"),
    "assessment.summarize": (Mode.AUTOMATIC, "Quoting a submission against the rubric is automatic; people score.", "none"),
    "interview.propose_slots": (Mode.AUTOMATIC, "Reading interviewer availability is automatic.", "none"),
    "interview.book": (Mode.AUTOMATIC, "Booking the slot the candidate picked is routine.", "none"),
    "interview.guide": (Mode.AUTOMATIC, "The structured guide is generated from approved criteria.", "none"),
    "interview.summarize_notes": (Mode.AUTOMATIC, "Summarizing the interviewers' own notes is automatic.", "none"),
    "verification.request": (Mode.AUTOMATIC, "Verification runs only with the candidate's recorded authorization.", "none"),
    "message.classify_reply": (Mode.AUTOMATIC, "Reading replies is automatic; unsubscribes are honoured at once.", "none"),
    "task.create": (Mode.AUTOMATIC, "Internal tasks are automatic.", "none"),
    "notice.ai_use": (Mode.AUTOMATIC, "Legally required AI-use notices are sent from approved templates.", "none"),
    "report.daily": (Mode.AUTOMATIC, "Internal metrics and bias monitoring are automatic.", "none"),
    "interview.reschedule": (Mode.AUTOMATIC, "Offering new times when a candidate asks to reschedule is routine (limited).", "none"),
    "followup.checkin": (Mode.AUTOMATIC, "Retention check-ins to a placed candidate use an approved template.", "none"),
    "billing.report_usage": (Mode.AUTOMATIC, "Contracted per-use prices are reported to the agency's subscription.", "none"),
    "careerai.feedback": (Mode.AUTOMATIC, "Career advice to a subscriber about their own résumé; never used in recruiting.", "none"),
    # ---- reaching people / changing records: approval
    "message.first_outreach": (Mode.APPROVAL, "First contact with a person is always reviewed.", "recruiter"),
    "message.free_text": (Mode.APPROVAL, "AI-drafted messages are reviewed before they are sent.", "recruiter"),
    "lead.pitch": (Mode.APPROVAL, "Sales emails to hiring managers are reviewed.", "recruiter"),
    "submission.send": (Mode.APPROVAL, "A candidate goes to an employer only with their approval and a recruiter's.", "recruiter"),
    "notice.adverse_explanation": (Mode.APPROVAL, "The explanation after an adverse outcome is reviewed before it goes out.", "lead"),
    "fcra.pre_adverse": (Mode.APPROVAL, "FCRA pre-adverse notices are reviewed.", "lead"),
    "fcra.final_adverse": (Mode.APPROVAL, "FCRA final notices are reviewed, after the waiting period.", "lead"),
    "placement.invoice": (Mode.APPROVAL, "Invoices go to the employer after a lead checks the placement terms.", "lead"),
    "placement.refund": (Mode.APPROVAL, "Guarantee refunds and credits need the owner.", "owner"),
    "candidate.import_licensed": (Mode.APPROVAL, "Bulk imports need a check of the licence terms.", "lead"),
    "employer.agreement": (Mode.APPROVAL, "Placement fees and terms take effect only after the owner approves them.", "owner"),
    "message.follow_up": (Mode.APPROVAL, "A follow-up to someone who has not replied is reviewed like first contact.", "recruiter"),
    # ---- decisions people make themselves
    "application.advance": (Mode.HUMAN_ONLY, "Moving a candidate forward is a recruiter's decision.", "recruiter"),
    "application.reject": (Mode.HUMAN_ONLY, "Rejecting a candidate is a person's decision, with a job-related reason.", "recruiter"),
    "assessment.score": (Mode.HUMAN_ONLY, "Rubric points are entered by a person.", "recruiter"),
    "verification.resolve": (Mode.HUMAN_ONLY, "Discrepancies are investigated by a person, never auto-rejected.", "recruiter"),
    "clearance.verify": (Mode.HUMAN_ONLY, "Clearance is confirmed only through an authorized process by a person.", "lead"),
    "employer.select": (Mode.HUMAN_ONLY, "The employer makes hiring decisions.", "employer"),
    "requisition.approve_criteria": (Mode.HUMAN_ONLY, "Criteria are approved by a person before anyone is evaluated.", "recruiter"),
    "candidate.merge": (Mode.HUMAN_ONLY, "Possible duplicates are flagged; a person decides whether to merge.", "lead"),
    "offer.accept": (Mode.HUMAN_ONLY, "Only the candidate accepts or declines an offer.", "candidate"),
    "agent.control": (Mode.HUMAN_ONLY, "Pausing an agent or changing its budget is the owner's decision.", "owner"),
    "access.review": (Mode.HUMAN_ONLY, "Access reviews are decided by a compliance officer or the owner.", "lead"),
    # ---- never
    "candidate.rank": (Mode.FORBIDDEN, "No AI score, rank or recommendation is produced for a candidate.", "none"),
    "candidate.infer_protected": (Mode.FORBIDDEN, "Protected characteristics are never inferred.", "none"),
    "candidate.infer_deception": (Mode.FORBIDDEN, "Deception is never inferred from faces, voice or behaviour.", "none"),
    "clearance.infer": (Mode.FORBIDDEN, "Clearance eligibility is never inferred.", "none"),
    "sourcing.scrape": (Mode.FORBIDDEN, "No unauthorized scraping (e.g. LinkedIn).", "none"),
    "application.auto_reject": (Mode.FORBIDDEN, "No candidate is rejected automatically.", "none"),
}


def decide(action: str, settings: Settings, *, engaged: bool = False) -> Decision:
    """Return the governing decision. ``engaged``: the candidate is actively in process with us."""
    if action == "message.transactional":
        # Templated scheduling/assessment/status messages to a candidate who is already engaged.
        if engaged and settings.transactional_auto_send_enabled:
            return Decision(action, Mode.AUTOMATIC, "Templated message to an engaged candidate.", "none")
        return Decision(action, Mode.APPROVAL, "Templated message needs review (not engaged, or auto-send off).", "coordinator")
    if action in _RULES:
        mode, reason, role = _RULES[action]
        return Decision(action, mode, reason, role)
    return Decision(action, Mode.APPROVAL, "Unknown action: fail closed and ask a person.", "lead")


def rules() -> dict[str, dict]:
    """The table, for the dashboard and docs/compliance.md."""
    return {a: {"mode": m.value, "reason": r, "role": role} for a, (m, r, role) in _RULES.items()}
