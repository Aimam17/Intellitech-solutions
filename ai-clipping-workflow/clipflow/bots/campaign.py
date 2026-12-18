"""Bot 3: campaign intelligence. Eligibility, expected contribution, submission records and payout reconciliation.

Enrollment is manual. Submission is prepared automatically but sent by a person unless the campaign's terms
expressly permit automation. Views are never inflated, reposted to dodge caps, or otherwise manipulated.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clipflow.engines import scoring
from clipflow.shared import licensing as rights
from clipflow.shared.models import Campaign, ClipCandidate, ContentRight, Payout, Publication, RenderedClip, Submission
from clipflow.shared.queue import JobContext, PermanentError, PolicyBlocked, job

BOT = "campaign"


def eligibility(c: Campaign, right: ContentRight | None, *, platform: str | None = None, duration_s: float | None = None,
                tags: list[str] | None = None, on: date | None = None) -> list[str]:
    """Reasons this campaign cannot be used. Empty list = eligible."""
    reasons = []
    if c.status != "enrolled":
        reasons.append(f"campaign is {c.status}, not enrolled")
    if c.budget_remaining is not None and c.budget_remaining <= 0:
        reasons.append("campaign budget exhausted")
    if platform and c.platforms and platform not in c.platforms:
        reasons.append(f"campaign does not allow {platform}")
    if not c.ai_editing_allowed:
        reasons.append("campaign does not allow AI-assisted editing")
    brief = c.brief or {}
    if duration_s is not None:
        if brief.get("min_s") and duration_s < brief["min_s"]:
            reasons.append(f"shorter than campaign minimum {brief['min_s']}s")
        if brief.get("max_s") and duration_s > brief["max_s"]:
            reasons.append(f"longer than campaign maximum {brief['max_s']}s")
    gate = rights.check(right, on=on, platform=platform, commercial=True, campaign=True, tags=tags)
    reasons += gate.reasons
    return reasons


def best_campaign(session: Session, cand: ClipCandidate, right: ContentRight | None, tags: list[str],
                  duration_s: float, settings) -> tuple[Campaign | None, Decimal]:
    """Highest expected contribution among eligible enrolled campaigns for this creator (or open campaigns)."""
    best, best_val = None, None
    incremental = Decimal(str(settings.render_cost_per_output_min)) * Decimal(str(duration_s / 60))
    for c in session.scalars(select(Campaign).where(Campaign.status == "enrolled")):
        if c.creator_id and c.creator_id != cand.creator_id:
            continue
        eligible = not eligibility(c, right, duration_s=duration_s, tags=tags)
        val = scoring.expected_contribution(
            p_approval=settings.default_p_approval, expected_views=settings.default_expected_views,
            rate_per_1k=c.rate_per_1k, fee_pct=c.fee_pct, per_post_cap=c.per_post_cap,
            budget_remaining=c.budget_remaining, incremental_cost=incremental, eligible=eligible)
        if eligible and (best_val is None or val > best_val):
            best, best_val = c, val
    if best is None:
        return None, -incremental.quantize(scoring.CENT)
    return best, best_val


@job("campaign.prepare_submission", BOT)
def prepare_submission(ctx: JobContext) -> dict:
    pub = ctx.session.get(Publication, ctx.payload["publication_id"])
    if not pub.campaign_id:
        raise PermanentError("publication has no campaign")
    c = ctx.session.get(Campaign, pub.campaign_id)
    clip = ctx.session.get(RenderedClip, pub.clip_id)
    cand = ctx.session.get(ClipCandidate, clip.candidate_id)
    right = ctx.session.get(ContentRight, cand.right_id)
    from clipflow.shared.models import Account, Event

    acct = ctx.session.get(Account, pub.account_id)
    tags = ctx.session.get(Event, cand.event_id).tags
    reasons = eligibility(c, right, platform=acct.platform, duration_s=clip.duration_s, tags=tags)
    if reasons:  # second eligibility check, before submission
        raise PolicyBlocked("submission refused: " + "; ".join(reasons))
    existing = ctx.session.scalar(select(Submission).where(Submission.campaign_id == c.id, Submission.publication_id == pub.id))
    if existing:
        return {"submission_id": existing.id, "existing": True}
    sub = Submission(campaign_id=c.id, publication_id=pub.id)
    ctx.session.add(sub)
    ctx.session.flush()
    # No marketplace submission API is integrated; even where automation is permitted, a person submits.
    ctx.review_task("submit_to_campaign", f"Submit {pub.url} to campaign '{c.name}'", "submission", sub.id,
                    url=pub.url, campaign=c.name, marketplace=c.marketplace, auto_permitted=c.auto_submit_permitted)
    ctx.audit("submission.prepared", "submission", sub.id, campaign_id=c.id)
    return {"submission_id": sub.id}


def reconcile_campaign(session: Session, c: Campaign) -> dict:
    subs = list(session.scalars(select(Submission).where(Submission.campaign_id == c.id)))
    expected = Decimal("0")
    for s in subs:
        if s.status in ("approved", "settled") and s.verified_views is not None:
            s.payable_amount = scoring.payable(s.verified_views, c.rate_per_1k, c.fee_pct, c.per_post_cap)
            expected += s.payable_amount
    received = Decimal(str(session.scalar(select(func.coalesce(func.sum(Payout.amount), 0)).where(Payout.campaign_id == c.id))))
    if c.budget_total is not None:
        c.budget_remaining = max(Decimal("0"), c.budget_total - expected)
    rejected = [s for s in subs if s.status == "rejected"]
    return {
        "campaign_id": c.id,
        "submissions": len(subs),
        "approved": sum(s.status in ("approved", "settled") for s in subs),
        "rejected": len(rejected),
        "rejection_reasons": [s.rejection_reason for s in rejected if s.rejection_reason],
        "expected_payable": str(expected.quantize(scoring.CENT)),
        "received": str(received.quantize(scoring.CENT)),
        "outstanding": str((expected - received).quantize(scoring.CENT)),
        "below_min_payout": bool(c.min_payout and expected < c.min_payout),
    }


@job("campaign.reconcile", BOT)
def reconcile(ctx: JobContext) -> dict:
    c = ctx.session.get(Campaign, ctx.payload["campaign_id"])
    result = reconcile_campaign(ctx.session, c)
    if Decimal(result["outstanding"]) < 0:
        ctx.review_task("payout_discrepancy", f"Received more than expected for '{c.name}'", "campaign", c.id, **result)
    ctx.audit("campaign.reconciled", "campaign", c.id, **result)
    return result
