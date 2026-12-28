"""Governance policy: what agents may do on their own, what a contractor approves, what only people do, and what
the platform never does.

The overview's rule: measurement, geometry and pricing use validated deterministic services; AI assists
interpretation but never invents quantities or prices; no final quote until the contractor verifies. Unknown
actions fail closed (a manager approves).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from floorflow.config import Settings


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
    required_role: str = "manager"

    @property
    def agent_may_execute(self) -> bool:
        return self.mode is Mode.AUTOMATIC


_RULES: dict[str, tuple[Mode, str, str]] = {
    # ---- preparation: automatic (audited)
    "capture.analyze": (Mode.AUTOMATIC, "Floor segmentation and room hints are suggestions shown for confirmation.", "none"),
    "measurement.extract": (Mode.AUTOMATIC, "Geometry from calibrated plans or scans is a draft with its flags.", "none"),
    "model.build": (Mode.AUTOMATIC, "3D models are generated from the confirmed geometry.", "none"),
    "design.render": (Mode.AUTOMATIC, "Previews apply chosen products; they are illustrative.", "none"),
    "estimate.compute": (Mode.AUTOMATIC, "Quantities and prices come from deterministic rules and configured rates.", "none"),
    "catalog.check": (Mode.AUTOMATIC, "Catalog checks only report problems.", "none"),
    "proposal.draft": (Mode.AUTOMATIC, "Proposal drafts stay in the contractor's workspace until approved.", "none"),
    "lead.suggest": (Mode.AUTOMATIC, "Suggesting contractors shares nothing; the homeowner chooses.", "none"),
    "notify.company": (Mode.AUTOMATIC, "Alerts inside the contractor's workspace are automatic.", "none"),
    "notify.homeowner": (Mode.AUTOMATIC, "Status emails about the homeowner's own project are automatic.", "none"),
    "notify.admin": (Mode.AUTOMATIC, "Processing failures alert the platform administrator.", "none"),
    "monitoring.daily": (Mode.AUTOMATIC, "Internal monitoring is automatic.", "none"),
    "privacy.retention": (Mode.AUTOMATIC, "Deleting inactive homeowner data follows the retention policy.", "none"),
    # ---- reaching a customer or changing commercial terms: a person approves
    "proposal.send": (Mode.APPROVAL, "A proposal reaches the customer only after a manager approves it.", "manager"),
    "message.customer": (Mode.APPROVAL, "Drafted customer messages are reviewed before they are sent.", "estimator"),
    "price.change": (Mode.APPROVAL, "Imported catalog price changes are approved before they apply.", "manager"),
    "discount.large": (Mode.APPROVAL, "Discounts above the company's limit need the owner.", "owner"),
    # ---- decisions people make themselves
    "measurement.verify": (Mode.HUMAN_ONLY, "Site dimensions and conditions are verified by the contractor.", "estimator"),
    "estimate.review": (Mode.HUMAN_ONLY, "A contractor reviews geometry and pricing.", "estimator"),
    "estimate.signoff": (Mode.HUMAN_ONLY, "Only a manager signs off a final estimate.", "manager"),
    "project.share": (Mode.HUMAN_ONLY, "Only the homeowner shares a project, its photos, plans or contact details.", "homeowner"),
    "proposal.accept": (Mode.HUMAN_ONLY, "Only the customer accepts a proposal.", "homeowner"),
    "agent.control": (Mode.HUMAN_ONLY, "Pausing an agent or changing its budget uses the management API.", "platform_admin"),
    # ---- never
    "price.invent": (Mode.FORBIDDEN, "AI never sets a price, rate or quantity.", "none"),
    "quote.final_unverified": (Mode.FORBIDDEN, "No final quote before verification and sign-off.", "none"),
    "share.without_consent": (Mode.FORBIDDEN, "Home images, contact details and plans are never shared without permission.", "none"),
    "contact.sell": (Mode.FORBIDDEN, "Homeowner contact details are never sold or listed.", "none"),
    "lead.fee_undisclosed": (Mode.FORBIDDEN, "A lead fee is charged only when enabled and disclosed to the contractor.", "none"),
    "texture.unauthorized": (Mode.FORBIDDEN, "Product textures are used only with recorded authorization.", "none"),
}


def decide(action: str, settings: Settings | None = None) -> Decision:
    if action in _RULES:
        mode, reason, role = _RULES[action]
        return Decision(action, mode, reason, role)
    return Decision(action, Mode.APPROVAL, "Unknown action: fail closed and ask a manager.", "manager")


def rules() -> dict[str, dict]:
    return {a: {"mode": m.value, "reason": r, "role": role} for a, (m, r, role) in _RULES.items()}
