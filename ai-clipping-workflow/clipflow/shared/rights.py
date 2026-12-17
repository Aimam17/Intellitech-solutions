"""Rights gate (proposal section 13). Runs before ingestion, before rendering and before every publication.

Permission to use footage and eligibility for monetization are separate questions; this module answers
both and returns every reason a use is refused, so the dashboard can show them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from clipflow.shared.models import ContentRight

GTA_TAGS = {"gta", "gta6", "gta-vi", "gta5", "gta-v", "rockstar"}
GTA_CLEARANCE = "rockstar_gta_commercial"


@dataclass
class RightsDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return self.allowed


def check(right: ContentRight | None, *, on: date | None = None, platform: str | None = None,
          commercial: bool = False, campaign: bool = False, ai_editing: bool = True,
          tags: list[str] | None = None) -> RightsDecision:
    """Return whether this use of the footage is covered. Fails closed on anything missing."""
    on = on or date.today()
    reasons: list[str] = []
    if right is None:
        return RightsDecision(False, ["no rights record: no rights evidence, no publication"])
    if right.status != "active":
        reasons.append(f"rights are {right.status}")
    if not right.evidence_ref:
        reasons.append("no signed agreement on file")
    if right.starts_on and on < right.starts_on:
        reasons.append(f"license starts {right.starts_on}")
    if right.expires_on and on > right.expires_on:
        reasons.append(f"license expired {right.expires_on}")
    if platform and platform not in (right.platforms or []):
        reasons.append(f"license does not cover {platform}")
    if commercial and not right.commercial_use:
        reasons.append("license does not cover commercial use")
    if campaign and not right.campaign_use:
        reasons.append("license does not cover paid campaigns")
    if ai_editing and not right.ai_editing_allowed:
        reasons.append("license does not allow AI-assisted editing")
    if tags and GTA_TAGS & {t.lower() for t in tags} and (commercial or campaign):
        if GTA_CLEARANCE not in (right.third_party_clearances or []):
            reasons.append("GTA footage needs commercial rights clearance before any monetized use")
    return RightsDecision(not reasons, reasons)
