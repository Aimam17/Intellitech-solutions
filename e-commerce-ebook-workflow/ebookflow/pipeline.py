"""The production state machine. ``advance`` is the only way a story changes state, and each transition checks
the facts that must be true for it (approved manuscript, rendered and validated files, a passing QA report, an
editor's approval of the current version...).

TREND_DISCOVERED → IDEA_APPROVED → STORY_GENERATED → ILLUSTRATIONS_GENERATED → BOOK_RENDERED → VIDEO_RENDERED →
QA_REVIEW → HUMAN_APPROVED → PUBLISHED → MONITORING → OPTIMIZATION

Ideas carry the TREND_DISCOVERED state (StoryIdea); a Story starts at IDEA_APPROVED. Requesting changes sends a
story back to STORY_GENERATED (text) or ILLUSTRATIONS_GENERATED (art) and bumps its version, which invalidates
earlier renders and approvals.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ebookflow import audit
from ebookflow.models import Edition, EditorialApproval, MarketplaceListing, Product, QAReport, Story, StoryPage, utcnow

STATES = ["IDEA_APPROVED", "STORY_GENERATED", "ILLUSTRATIONS_GENERATED", "BOOK_RENDERED", "VIDEO_RENDERED",
          "QA_REVIEW", "HUMAN_APPROVED", "PUBLISHED", "MONITORING", "OPTIMIZATION", "ARCHIVED"]

TRANSITIONS: dict[str, set[str]] = {
    "IDEA_APPROVED": {"STORY_GENERATED", "ARCHIVED"},
    "STORY_GENERATED": {"STORY_GENERATED", "ILLUSTRATIONS_GENERATED", "ARCHIVED"},
    "ILLUSTRATIONS_GENERATED": {"BOOK_RENDERED", "STORY_GENERATED", "ILLUSTRATIONS_GENERATED", "ARCHIVED"},
    "BOOK_RENDERED": {"VIDEO_RENDERED", "STORY_GENERATED", "ILLUSTRATIONS_GENERATED", "ARCHIVED"},
    "VIDEO_RENDERED": {"QA_REVIEW", "STORY_GENERATED", "ILLUSTRATIONS_GENERATED", "ARCHIVED"},
    "QA_REVIEW": {"HUMAN_APPROVED", "STORY_GENERATED", "ILLUSTRATIONS_GENERATED", "ARCHIVED"},
    "HUMAN_APPROVED": {"PUBLISHED", "STORY_GENERATED", "ILLUSTRATIONS_GENERATED", "ARCHIVED"},
    "PUBLISHED": {"MONITORING", "ARCHIVED"},
    "MONITORING": {"OPTIMIZATION", "ARCHIVED"},
    "OPTIMIZATION": {"MONITORING", "ARCHIVED"},
    "ARCHIVED": set(),
}

REQUIRED_EDITIONS = ("epub", "pdf", "print", "video", "promo")


class PipelineError(Exception):
    pass


def _editions(session: Session, story: Story) -> dict[str, Edition]:
    rows = session.scalars(select(Edition).where(Edition.story_id == story.id, Edition.story_version == story.version))
    return {e.format: e for e in rows}


def approval_for(session: Session, story: Story, kind: str) -> EditorialApproval | None:
    return session.scalar(select(EditorialApproval).where(
        EditorialApproval.story_id == story.id, EditorialApproval.story_version == story.version,
        EditorialApproval.kind == kind, EditorialApproval.decision == "approved")
        .order_by(EditorialApproval.created_at.desc()).limit(1))


def latest_qa(session: Session, story: Story) -> QAReport | None:
    return session.scalar(select(QAReport).where(QAReport.story_id == story.id,
                                                 QAReport.story_version == story.version)
                          .order_by(QAReport.created_at.desc()).limit(1))


def check(session: Session, story: Story, to_state: str) -> None:
    """Raise PipelineError unless the story may enter ``to_state`` now."""
    if to_state not in STATES:
        raise PipelineError(f"unknown state {to_state}")
    if to_state not in TRANSITIONS[story.state]:
        raise PipelineError(f"cannot move from {story.state} to {to_state}")
    pages = list(session.scalars(select(StoryPage).where(StoryPage.story_id == story.id)))
    editions = _editions(session, story)
    if to_state == "STORY_GENERATED" and not pages and story.state == "IDEA_APPROVED":
        raise PipelineError("no manuscript pages yet")
    if to_state == "ILLUSTRATIONS_GENERATED":
        if story.manuscript_approved_version != story.version:
            raise PipelineError("an editor must approve this version of the manuscript first")
        missing = [p.number for p in pages if not p.illustration_asset_id]
        if missing:
            raise PipelineError(f"pages without illustrations: {missing[:10]}")
    if to_state == "BOOK_RENDERED":
        for fmt in ("epub", "pdf", "print"):
            e = editions.get(fmt)
            if e is None or not e.validation.get("ok"):
                raise PipelineError(f"{fmt} edition missing or failed validation")
    if to_state == "VIDEO_RENDERED":
        for fmt in ("video", "promo"):
            e = editions.get(fmt)
            if e is None or not e.validation.get("ok"):
                raise PipelineError(f"{fmt} missing or failed validation")
    if to_state == "QA_REVIEW":
        missing = [f for f in REQUIRED_EDITIONS if f not in editions]
        if missing:
            raise PipelineError(f"missing editions: {missing}")
    if to_state == "HUMAN_APPROVED":
        qa = latest_qa(session, story)
        if qa is None or not qa.passed:
            raise PipelineError("automated QA has not passed for this version")
        for kind in ("book", "video"):
            if approval_for(session, story, kind) is None:
                raise PipelineError(f"an editor must approve the final {kind} for version {story.version}")
    if to_state == "PUBLISHED" and not _story_has_live_listing(session, story):
        raise PipelineError("no live listing for this version of the story yet")


def _story_has_live_listing(session: Session, story: Story) -> bool:
    for listing, product in session.execute(
            select(MarketplaceListing, Product).join(Product, Product.id == MarketplaceListing.product_id)
            .where(MarketplaceListing.tenant_id == story.tenant_id, MarketplaceListing.status == "live")):
        if story.id in (product.story_ids or []) and listing.story_version == story.version:
            return True
    return False


def advance(session: Session, story: Story, to_state: str, actor: str, *, note: str | None = None) -> Story:
    check(session, story, to_state)
    previous = story.state
    revision = (to_state in ("STORY_GENERATED", "ILLUSTRATIONS_GENERATED") and previous != "IDEA_APPROVED"
                and STATES.index(previous) >= STATES.index(to_state))
    if revision:
        text_unchanged = to_state == "ILLUSTRATIONS_GENERATED" and story.manuscript_approved_version == story.version
        story.version += 1  # earlier renders, QA and approvals no longer apply
        if text_unchanged:
            story.manuscript_approved_version = story.version  # an art-only revision keeps the manuscript approval
    story.state = to_state
    if to_state == "PUBLISHED" and story.published_at is None:
        story.published_at = utcnow()
    audit.record(session, story.tenant_id, actor, "story.state", "story", story.id, from_state=previous,
                 to_state=to_state, version=story.version, note=note)
    return story


def try_advance(session: Session, story: Story, to_state: str, actor: str) -> bool:
    """Advance when the preconditions hold; return False (no error) when they do not yet."""
    try:
        advance(session, story, to_state, actor)
        return True
    except PipelineError:
        return False
