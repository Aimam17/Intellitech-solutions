"""Governance policy: what the bots may do on their own and what needs a person.

This is the permission table from the proposal (section 09) expressed as code. Every action a bot
takes that leaves the platform, changes a record or reaches a client goes through ``decide``.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from intellitech.config import Settings


class Mode(str, enum.Enum):
    AUTOMATIC = "automatic"  # bot may act; still audited
    DRAFT_ONLY = "draft_only"  # bot prepares, a person publishes
    APPROVAL = "approval"  # bot prepares, a named role approves, then bot executes
    PROFESSIONAL_ONLY = "professional_only"  # routed to an authorized professional; bot never executes
    FORBIDDEN = "forbidden"  # never executed autonomously, no approval path through a bot


@dataclass(frozen=True)
class Decision:
    action: str
    mode: Mode
    reason: str
    required_role: str = "accountant"

    @property
    def bot_may_execute(self) -> bool:
        return self.mode is Mode.AUTOMATIC


# Static rules. Keys are action names used throughout the bots.
_RULES: dict[str, tuple[Mode, str, str]] = {
    "email.categorize": (Mode.AUTOMATIC, "Categorizing email is automatic, subject to policy.", "none"),
    "email.quarantine": (Mode.AUTOMATIC, "Suspected phishing is quarantined, never deleted.", "none"),
    "document.extract": (Mode.AUTOMATIC, "Extraction is automatic; results stay in staging.", "none"),
    "document.file": (Mode.AUTOMATIC, "Filing is automatic for verified clients only.", "none"),
    "accounting.calculate": (Mode.AUTOMATIC, "Totals are computed with decimal arithmetic.", "none"),
    "accounting.stage": (Mode.AUTOMATIC, "Staging never touches the system of record.", "none"),
    "calendar.propose_slots": (Mode.AUTOMATIC, "Reading availability is automatic.", "none"),
    "calendar.book": (Mode.AUTOMATIC, "Booking a slot the client chose is routine.", "none"),
    "task.create": (Mode.AUTOMATIC, "Internal tasks are automatic.", "none"),
    "report.financial": (Mode.DRAFT_ONLY, "Financial reports are drafts until an accountant releases them.", "accountant"),
    "transaction.categorize_uncertain": (Mode.APPROVAL, "Uncertain categories need an accountant.", "accountant"),
    "accounting.post": (Mode.APPROVAL, "Changing official accounting records needs approval.", "accountant"),
    "email.send_sensitive": (Mode.APPROVAL, "Sensitive financial information needs approval to send.", "accountant"),
    "tax.advice": (Mode.PROFESSIONAL_ONLY, "Individual tax advice is for an authorized professional.", "cpa"),
    "tax.submit": (Mode.PROFESSIONAL_ONLY, "Tax submissions are for an authorized professional.", "cpa"),
    "irs.correspondence": (Mode.PROFESSIONAL_ONLY, "IRS correspondence gets urgent human review.", "cpa"),
    "funds.transfer": (Mode.FORBIDDEN, "Moving funds is never executed autonomously.", "owner"),
    "banking.change_details": (Mode.FORBIDDEN, "Changing banking details is never executed autonomously.", "owner"),
}


def decide(action: str, settings: Settings, *, sensitive: bool = False, confidence: float | None = None) -> Decision:
    """Return the governing decision for an action. Unknown actions default to APPROVAL (fail closed)."""

    if action == "email.send":
        if sensitive:
            mode, reason, role = _RULES["email.send_sensitive"]
            return Decision(action, mode, reason, role)
        if settings.email_auto_send_enabled:
            return Decision(action, Mode.AUTOMATIC, "Routine template send enabled after pilot sign-off.", "none")
        return Decision(action, Mode.APPROVAL, "Email is draft-only until accuracy is established.", "staff")

    if action == "reminder.send":
        if settings.reminder_auto_send_enabled:
            return Decision(action, Mode.AUTOMATIC, "Approved reminders enabled after pilot validation.", "none")
        return Decision(action, Mode.APPROVAL, "Reminders need approval until the pilot validates them.", "staff")

    if action == "transaction.categorize":
        threshold = settings.classification_confidence_threshold
        if confidence is not None and confidence >= threshold:
            return Decision(action, Mode.AUTOMATIC, f"Confidence {confidence:.2f} >= {threshold:.2f}.", "none")
        mode, reason, role = _RULES["transaction.categorize_uncertain"]
        return Decision(action, mode, reason, role)

    if action in _RULES:
        mode, reason, role = _RULES[action]
        return Decision(action, mode, reason, role)

    return Decision(action, Mode.APPROVAL, "Unknown action: fail closed and ask a person.", "accountant")
