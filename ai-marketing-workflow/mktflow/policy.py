"""Governance policy: what agents may do on their own, what a person approves, what only people do, and what the
platform never does.

The proposal's non-negotiable controls: human-approved spend, claims and outreach; caps, rate limits, audit trails
and a pause switch; honoured opt-outs, suppression, consent and authorized sources; no sensitive patient, student or
candidate data in marketing audiences. The master agent is a control plane, not an autonomous decision maker with
unrestricted access to ad accounts or payments. Unknown actions fail closed (a manager approves).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from mktflow.config import Settings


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
    # ---- preparation and measurement: automatic (audited)
    "research.brief": (Mode.AUTOMATIC, "Research summaries are internal and marked unverified until a person checks them.", "none"),
    "strategy.plan": (Mode.AUTOMATIC, "Plans are drafts; nothing launches without approval.", "none"),
    "content.draft": (Mode.AUTOMATIC, "Drafts stay internal until approved; claims are checked.", "none"),
    "creative.render": (Mode.AUTOMATIC, "Generated assets are originals with provenance; publishing needs approval.", "none"),
    "seo.brief": (Mode.AUTOMATIC, "Content briefs are internal.", "none"),
    "leads.import": (Mode.AUTOMATIC, "Imports require a declared source and lawful basis; suppressed contacts are skipped.", "none"),
    "leads.enrich": (Mode.AUTOMATIC, "Enrichment only from contracted providers; facts keep their source.", "none"),
    "lead.score": (Mode.AUTOMATIC, "Scores are heuristics with evidence; unknowns stay unknown.", "none"),
    "reply.process": (Mode.AUTOMATIC, "Replies stop sequences; opt-outs are suppressed at once.", "none"),
    "event.process": (Mode.AUTOMATIC, "Product events update CRM, revenue and attribution.", "none"),
    "spend.guard": (Mode.AUTOMATIC, "Pausing a campaign at its cap is always allowed (it only reduces spend).", "none"),
    "analytics.daily": (Mode.AUTOMATIC, "Reports and recommendations; nothing is applied automatically.", "none"),
    "meeting.book": (Mode.AUTOMATIC, "A prospect books a slot the business published; a confirmation is sent.", "none"),
    "notify.team": (Mode.AUTOMATIC, "Alerts inside the business's workspace are automatic.", "none"),
    "notify.admin": (Mode.AUTOMATIC, "Processing failures alert the platform administrator.", "none"),
    "privacy.retention": (Mode.AUTOMATIC, "Deleting stale contacts and messages follows the retention policy.", "none"),
    "proposal.draft": (Mode.AUTOMATIC, "Proposal drafts stay internal until approved.", "none"),
    # ---- anything public, outbound or paid: a person approves
    "content.publish": (Mode.APPROVAL, "Public content and claims are approved before they go live.", "manager"),
    "campaign.launch": (Mode.APPROVAL, "Campaigns (audience, contact rules, creative rights, spend) are approved before launch.", "manager"),
    "outreach.sequence": (Mode.APPROVAL, "Outreach sequences are approved before any message is sent.", "manager"),
    "message.reply": (Mode.APPROVAL, "Drafted replies to prospects are reviewed before they are sent.", "marketer"),
    "spend.increase": (Mode.APPROVAL, "Raising a budget cap needs the owner.", "owner"),
    "proposal.send": (Mode.APPROVAL, "A proposal reaches the prospect only after a manager approves it.", "manager"),
    "recommendation.apply": (Mode.APPROVAL, "Budget shifts and tests suggested by analytics are decided by a person.", "manager"),
    "content.compliance": (Mode.APPROVAL, "Regulated businesses (health) need a compliance reviewer's sign-off.", "compliance_reviewer"),
    # ---- decisions people make themselves
    "claim.approve": (Mode.HUMAN_ONLY, "Only people approve the claims, statistics and case studies content may use.", "manager"),
    "suppression.remove": (Mode.HUMAN_ONLY, "Only an owner removes a suppression, with the person's documented request.", "owner"),
    "business.configure": (Mode.HUMAN_ONLY, "Brand, offers, audience, budgets and channels are set by people.", "manager"),
    "business.pause": (Mode.HUMAN_ONLY, "The pause switch is a person's decision (pausing is always allowed).", "marketer"),
    "agent.control": (Mode.HUMAN_ONLY, "Pausing an agent or changing its budget uses the management API.", "platform_admin"),
    # ---- never
    "contact.invent": (Mode.FORBIDDEN, "Personal details, claims and quotes are never invented.", "none"),
    "audience.sensitive": (Mode.FORBIDDEN, "Patient, student and candidate data are never used as marketing audiences.", "none"),
    "send.suppressed": (Mode.FORBIDDEN, "Suppressed, opted-out or bounced contacts are never contacted.", "none"),
    "spend.over_cap": (Mode.FORBIDDEN, "Spend never exceeds the approved cap.", "none"),
    "claim.unapproved": (Mode.FORBIDDEN, "Public content uses only approved claims.", "none"),
    "source.unauthorized": (Mode.FORBIDDEN, "No scraping or contact data from unauthorized sources.", "none"),
    "payment.autonomous": (Mode.FORBIDDEN, "Agents never move money or change payment settings.", "none"),
}


def decide(action: str, settings: Settings | None = None) -> Decision:
    if action in _RULES:
        mode, reason, role = _RULES[action]
        return Decision(action, mode, reason, role)
    return Decision(action, Mode.APPROVAL, "Unknown action: fail closed and ask a manager.", "manager")


def rules() -> dict[str, dict]:
    return {a: {"mode": m.value, "reason": r, "role": role} for a, (m, r, role) in _RULES.items()}
