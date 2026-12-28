"""Governance policy: what agents may do on their own, what a teacher approves, and what nobody's agent does.

The plan's rule: AI prepares, an educator approves official grades and instructional decisions. Every agent action
that reaches a student or parent, changes a grade or touches an LMS passes through ``decide``; unknown actions
fail closed (a teacher approves).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from eduflow.config import Settings


class Mode(str, enum.Enum):
    AUTOMATIC = "automatic"  # agent may act; still audited
    APPROVAL = "approval"  # agent prepares, a person with the named role approves, then the agent executes
    HUMAN_ONLY = "human_only"  # a person does it; agents only prepare information
    FORBIDDEN = "forbidden"  # never done by the platform


@dataclass(frozen=True)
class Decision:
    action: str
    mode: Mode
    reason: str
    required_role: str = "teacher"

    @property
    def agent_may_execute(self) -> bool:
        return self.mode is Mode.AUTOMATIC


_RULES: dict[str, tuple[Mode, str, str]] = {
    # ---- preparation: automatic (audited)
    "submission.extract": (Mode.AUTOMATIC, "Extracting answers from a clean upload is automatic; unreadable work is flagged.", "none"),
    "submission.match_student": (Mode.AUTOMATIC, "Matching by the answer sheet's signed code is automatic; anything else asks the teacher.", "none"),
    "grade.propose": (Mode.AUTOMATIC, "Proposed grades are drafts until a teacher approves them.", "none"),
    "grade.qa": (Mode.AUTOMATIC, "Quality checks only route work to the teacher.", "none"),
    "analytics.update": (Mode.AUTOMATIC, "Mastery estimates are recomputed from approved grades.", "none"),
    "assessment.draft": (Mode.AUTOMATIC, "Practice is drafted for the teacher to review; nothing is assigned.", "none"),
    "curriculum.ingest": (Mode.AUTOMATIC, "Only licensed or teacher-approved content is indexed.", "none"),
    "tutor.hint": (Mode.AUTOMATIC, "Supervised hints on practice, logged for the teacher; refused during graded work.", "none"),
    "notify.teacher": (Mode.AUTOMATIC, "Alerts to the teacher's own dashboard are automatic.", "none"),
    "notify.admin": (Mode.AUTOMATIC, "Processing failures alert the platform administrator.", "none"),
    "report.draft": (Mode.AUTOMATIC, "Progress reports are drafted for the teacher to approve.", "none"),
    "monitoring.daily": (Mode.AUTOMATIC, "Internal monitoring is automatic.", "none"),
    "privacy.retention": (Mode.AUTOMATIC, "Deleting student data after a contract ends follows the agreement.", "none"),
    "lms.roster_import": (Mode.AUTOMATIC, "Reading rosters the school authorized is automatic.", "none"),
    # ---- reaching students, parents or the LMS: a teacher approves
    "grade.release": (Mode.APPROVAL, "Grades reach students only after the teacher approves them.", "teacher"),
    "lms.grade_passback": (Mode.APPROVAL, "Only teacher-approved grades are written to the LMS.", "teacher"),
    "assessment.assign": (Mode.APPROVAL, "Generated practice is assigned only after the teacher reviews it.", "teacher"),
    "message.missing_work": (Mode.APPROVAL, "Missing-work reminders use approved templates and are approved.", "teacher"),
    "message.parent": (Mode.APPROVAL, "Parent messages are reviewed before they are sent.", "teacher"),
    "message.milestone": (Mode.APPROVAL, "Milestone notices are reviewed before they are sent.", "teacher"),
    "report.release": (Mode.APPROVAL, "Weekly and semester reports are approved before release.", "teacher"),
    # ---- decisions people make themselves
    "grade.override": (Mode.HUMAN_ONLY, "Changing a grade is the teacher's decision, with a reason.", "teacher"),
    "grade.approve": (Mode.HUMAN_ONLY, "Official grades are approved by the teacher.", "teacher"),
    "intervention.decide": (Mode.HUMAN_ONLY, "Instructional interventions are the teacher's decision.", "teacher"),
    "student.match": (Mode.HUMAN_ONLY, "Uncertain student matches are confirmed by the teacher.", "teacher"),
    "consent.record": (Mode.HUMAN_ONLY, "Consent and school authorization are recorded by people.", "school_admin"),
    "agent.control": (Mode.HUMAN_ONLY, "Pausing an agent or changing its budget uses the management API.", "platform_admin"),
    "student.delete": (Mode.HUMAN_ONLY, "Deleting a student's records is a school administrator's action.", "school_admin"),
    # ---- never
    "student.label": (Mode.FORBIDDEN, "No permanent ability, risk or behaviour label is assigned to a student.", "none"),
    "student.discipline": (Mode.FORBIDDEN, "Students are never automatically disciplined or categorized.", "none"),
    "student.rank_public": (Mode.FORBIDDEN, "Students are never ranked against each other for students or parents.", "none"),
    "grade.auto_release": (Mode.FORBIDDEN, "No grade is released without the teacher's approval.", "none"),
    "tutor.answer_graded": (Mode.FORBIDDEN, "The tutor never helps with an open graded assessment.", "none"),
    "data.train_vendor": (Mode.FORBIDDEN, "Student records are never used to train vendor models.", "none"),
    "data.advertise": (Mode.FORBIDDEN, "Student data is never used for targeted advertising.", "none"),
    "student.infer_protected": (Mode.FORBIDDEN, "Protected characteristics are never inferred.", "none"),
}


def decide(action: str, settings: Settings | None = None) -> Decision:
    if action in _RULES:
        mode, reason, role = _RULES[action]
        return Decision(action, mode, reason, role)
    return Decision(action, Mode.APPROVAL, "Unknown action: fail closed and ask a teacher.", "teacher")


def rules() -> dict[str, dict]:
    return {a: {"mode": m.value, "reason": r, "role": role} for a, (m, r, role) in _RULES.items()}
