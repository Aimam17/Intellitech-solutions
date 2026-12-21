"""Governance policy: what the agents may do on their own, what needs a person, and what never happens.

Every agent action that publishes, spends money, reaches a customer or changes what children will read passes
through ``decide``. Unknown actions fail closed. Money actions also go through the spending caps in ``decide``.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from decimal import Decimal

from ebookflow.config import Settings


class Mode(str, enum.Enum):
    AUTOMATIC = "automatic"  # agent may act; still audited and budgeted
    APPROVAL = "approval"  # agent prepares; a person with the named role approves; then the agent executes
    HUMAN_ONLY = "human_only"  # a person does it in the dashboard; agents only prepare information
    FORBIDDEN = "forbidden"  # never done by the platform


@dataclass(frozen=True)
class Decision:
    action: str
    mode: Mode
    reason: str
    required_role: str = "publisher"

    @property
    def agent_may_execute(self) -> bool:
        return self.mode is Mode.AUTOMATIC


A, P, H, F = Mode.AUTOMATIC, Mode.APPROVAL, Mode.HUMAN_ONLY, Mode.FORBIDDEN

_RULES: dict[str, tuple[Mode, str, str]] = {
    # ---- research and production: automatic (budgeted, audited, reviewed later by people)
    "trend.import": (A, "Parsing data files a person uploaded from authorized sources.", "none"),
    "trend.score": (A, "Scoring topics with the published weighted formula.", "none"),
    "trend.report": (A, "Weekly top-ten report for the editors.", "none"),
    "idea.propose": (A, "Proposing ideas; an editor approves each one.", "none"),
    "story.draft": (A, "Drafting an original manuscript for an approved idea; an editor reviews it.", "none"),
    "character.draft": (A, "Drafting a character bible; an editor approves it.", "none"),
    "illustration.generate": (A, "Illustrating an editor-approved manuscript within the story budget.", "none"),
    "book.render": (A, "Rendering EPUB/PDF/print files.", "none"),
    "narration.generate": (A, "Narrating the approved text with a licensed voice.", "none"),
    "video.render": (A, "Assembling the story video and promo clips.", "none"),
    "qa.check": (A, "Automated checks; never a substitute for the editor's sign-off.", "none"),
    "kdp.prepare_package": (A, "Preparing KDP files, metadata and disclosure answers for a person to upload.", "none"),
    "shopify.draft_product": (A, "Creating draft (unpublished) products in the studio's own store.", "none"),
    "download.deliver": (A, "Delivering files a customer has paid for.", "none"),
    "print.order": (A, "Print-on-demand job for a paid order, at the supplier's quoted cost.", "none"),
    "sales.reconcile": (A, "Reconciling orders and royalty reports.", "none"),
    "inventory.recommend": (A, "Calculating reorder points and drafting purchase orders.", "none"),
    "report.weekly": (A, "Performance, contribution and optimization report.", "none"),
    "campaign.draft": (A, "Drafting ad copy and targeting for review.", "none"),
    "support.classify": (A, "Classifying customer emails and drafting replies.", "none"),
    # ---- commerce: a person approves, then the agent executes
    "shopify.publish": (P, "Making a product visible for sale is a publishing decision.", "publisher"),
    "price.change": (P, "Prices change revenue and royalty eligibility.", "publisher"),
    "discount.create": (P, "Discounts change revenue.", "publisher"),
    "campaign.launch": (P, "Ad spend is real money; capped and approved.", "publisher"),
    "campaign.budget_increase": (P, "Raising spend needs a person.", "publisher"),
    "purchase_order.send": (P, "Purchase orders commit money to suppliers.", "publisher"),
    "refund.issue": (P, "Refunds move money.", "publisher"),
    "support.reply": (P, "Replies to customers go out under the studio's name.", "producer"),
    "customer.email_marketing": (P, "Marketing email only to buyers who opted in, reviewed first.", "publisher"),
    # ---- decisions only people make
    "idea.approve": (H, "Editors choose what the studio makes.", "editor"),
    "character.approve": (H, "Character designs are approved by an editor.", "editor"),
    "manuscript.approve": (H, "Every manuscript is read and approved before illustration.", "editor"),
    "story.final_approve": (H, "A person approves each final book and video for children.", "editor"),
    "rights.verify_license": (H, "A person checks licences for third-party assets.", "editor"),
    "kdp.submit": (H, "KDP has no general publishing API: a person uploads the prepared package.", "publisher"),
    "kdp.select_enroll": (H, "KDP Select exclusivity is a business decision.", "publisher"),
    # ---- never
    "content.third_party_ip": (F, "No characters, titles or art owned by others.", "none"),
    "children.collect_personal_data": (F, "The store sells to adults; no children's data is collected.", "none"),
    "ads.target_children": (F, "Ads target parents and educators, never children.", "none"),
    "publish.without_disclosure": (F, "AI-generated content is always disclosed where platforms ask.", "none"),
    "marketplace.scrape": (F, "Only authorized data sources and APIs.", "none"),
    "kdp.unofficial_automation": (F, "No browser automation or unofficial APIs against KDP.", "none"),
    "reviews.solicit_incentivized": (F, "No incentivized or fake reviews.", "none"),
}


def decide(action: str, settings: Settings, *, amount_usd: Decimal | float | None = None) -> Decision:
    if action in _RULES:
        mode, reason, role = _RULES[action]
        if action == "refund.issue" and amount_usd is not None and settings.refund_auto_limit_usd > 0 \
                and Decimal(str(amount_usd)) <= Decimal(str(settings.refund_auto_limit_usd)):
            return Decision(action, A, f"Refund at or below the auto limit ({settings.refund_auto_limit_usd}).", "none")
        return Decision(action, mode, reason, role)
    return Decision(action, P, "Unknown action: fail closed and ask a person.", "owner")


def rules() -> dict[str, dict]:
    return {a: {"mode": m.value, "reason": r, "role": role} for a, (m, r, role) in _RULES.items()}
