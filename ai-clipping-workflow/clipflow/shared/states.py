"""Candidate state machine (proposal section 10).

discovered -> rights_verified -> scored -> queued -> processing -> quality_check -> human_approved
-> scheduled -> published -> monitored. Rejected and disputed content goes to ``blocked``; low scores
go to ``deferred``. Every transition is checked against this table and written to the audit log.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from clipflow.shared import audit
from clipflow.shared.models import ClipCandidate

TRANSITIONS: dict[str, set[str]] = {
    "discovered": {"rights_verified", "blocked"},
    "rights_verified": {"scored", "blocked"},
    "scored": {"queued", "deferred", "blocked"},
    "deferred": {"queued", "blocked"},
    "queued": {"processing", "blocked", "deferred"},
    "processing": {"quality_check", "queued", "blocked"},
    "quality_check": {"human_approved", "rejected", "processing", "blocked"},
    "human_approved": {"scheduled", "blocked"},
    "scheduled": {"published", "blocked"},
    "published": {"monitored", "blocked"},
    "monitored": {"blocked"},
    "rejected": {"processing"},  # a reviewer may request a re-render
    "blocked": {"rights_verified"},  # only after a dispute is resolved, by a person
}


class InvalidTransition(Exception):
    pass


def transition(session: Session, cand: ClipCandidate, to: str, actor: str, reason: str | None = None) -> None:
    if to == cand.state:
        return
    allowed = TRANSITIONS.get(cand.state, set())
    if to not in allowed:
        raise InvalidTransition(f"{cand.state} -> {to} is not allowed")
    frm = cand.state
    cand.state = to
    if to in ("blocked", "deferred", "rejected"):
        cand.blocked_reason = reason  # why it is not moving forward
    elif to != "processing":
        cand.blocked_reason = None
    audit.record(session, actor, "candidate.transition", "candidate", cand.id, frm=frm, to=to, reason=reason)
