"""Bot 5: publishing. approved -> scheduled -> submitting -> published -> verified -> monitoring.

Idempotent per publication; an ambiguous platform response is reconciled (look the upload up by its
reference tag) before any retry. Kill switches and a final rights check run immediately before upload.
"""

from __future__ import annotations

from sqlalchemy import select

from clipflow.integrations.publishers import AmbiguousResponse, UploadRequest, publisher_for
from clipflow.shared import licensing as rights
from clipflow.shared.models import (
    Account,
    Brand,
    ClipCandidate,
    ContentRight,
    Event,
    Publication,
    RenderedClip,
    utcnow,
)
from clipflow.shared.queue import JobContext, PolicyBlocked, Reschedule, job
from clipflow.shared.states import transition

BOT = "publishing"


def _mark_published(ctx: JobContext, pub: Publication, platform_id: str, url: str) -> None:
    pub.platform_id, pub.url, pub.state, pub.published_at = platform_id, url, "published", utcnow()
    clip = ctx.session.get(RenderedClip, pub.clip_id)
    cand = ctx.session.get(ClipCandidate, clip.candidate_id)
    if cand.state == "scheduled":
        transition(ctx.session, cand, "published", ctx.actor)
    ctx.audit("publication.published", "publication", pub.id, platform_id=platform_id, url=url)


@job("publishing.publish", BOT)
def publish(ctx: JobContext) -> dict:
    s = ctx.session
    pub = s.get(Publication, ctx.payload["publication_id"])
    if pub.state in ("published", "verified", "monitoring", "manual_pending", "cancelled", "taken_down"):
        return {"state": pub.state, "skipped": True}
    acct = s.get(Account, pub.account_id)
    clip = s.get(RenderedClip, pub.clip_id)
    cand = s.get(ClipCandidate, clip.candidate_id)
    brand = s.get(Brand, acct.brand_id)
    if ctx.flag("kill_switch") or acct.kill_switch:
        raise Reschedule(3600, "kill switch on; holding publication")
    gate = rights.check(s.get(ContentRight, cand.right_id), platform=acct.platform, commercial=brand.monetized,
                        campaign=bool(pub.campaign_id), tags=s.get(Event, cand.event_id).tags)
    if not gate.allowed:
        pub.state = "cancelled"
        raise PolicyBlocked("publish refused: " + "; ".join(gate.reasons))

    publisher = publisher_for(acct.platform, acct.id, ctx.settings) if acct.publish_mode == "api" else None
    if publisher is None:
        pub.state = "manual_pending"
        from clipflow.integrations.tiktok import export_package

        pkg = export_package(storage_key=clip.storage_key, title=clip.title, description=clip.description,
                             hashtags=clip.hashtags, disclosure=clip.disclosure, duration_s=clip.duration_s)
        ctx.review_task("manual_upload", f"Upload to {acct.platform} @{acct.handle}: {clip.title}", "publication", pub.id,
                        **pkg.as_dict())
        ctx.audit("publication.manual_queue", "publication", pub.id, platform=acct.platform)
        return {"state": "manual_pending"}

    reference = f"cf-{pub.id}"
    tags = [h.lstrip("#") for h in clip.hashtags]
    req = UploadRequest(reference=reference, path=ctx.storage.local_path(clip.storage_key), title=clip.title,
                        description=clip.description + ("\n\n" + " ".join(clip.hashtags) if clip.hashtags else ""),
                        tags=tags, paid_promotion=bool(clip.disclosure), privacy=ctx.settings.youtube_privacy,
                        media_url=ctx.storage.presigned_get(clip.storage_key, 3600))
    if pub.attempts > 0:  # a previous attempt may have succeeded without us hearing back
        found = publisher.reconcile(reference, dict(pub.progress or {}), req)
        if found:
            _mark_published(ctx, pub, found.platform_id, found.url)
            ctx.dispatch("publishing.verify", {"publication_id": pub.id}, key=f"verify:{pub.id}", delay_s=60)
            return {"state": "published", "reconciled": True}
    pub.attempts += 1
    pub.state = "submitting"
    progress = dict(pub.progress or {})
    try:
        res = publisher.upload(req, progress)
    except AmbiguousResponse as e:
        pub.progress = progress  # keep intermediate ids (e.g. Instagram container) for reconciliation
        pub.last_error = f"ambiguous: {e}"
        raise Reschedule(120, "ambiguous upload response; will reconcile before retrying", keep_changes=True) from e
    _mark_published(ctx, pub, res.platform_id, res.url)
    ctx.dispatch("publishing.verify", {"publication_id": pub.id}, key=f"verify:{pub.id}", delay_s=60)
    return {"state": "published", "url": res.url}


@job("publishing.verify", BOT)
def verify(ctx: JobContext) -> dict:
    s = ctx.session
    pub = s.get(Publication, ctx.payload["publication_id"])
    if pub.state != "published":
        return {"state": pub.state}
    acct = s.get(Account, pub.account_id)
    publisher = publisher_for(acct.platform, acct.id, ctx.settings)
    if publisher and not publisher.is_live(pub.platform_id):
        raise Reschedule(300, "not live yet")
    pub.state, pub.verified_at = "verified", utcnow()
    clip = s.get(RenderedClip, pub.clip_id)
    cand = s.get(ClipCandidate, clip.candidate_id)
    if cand.state == "published":
        transition(s, cand, "monitored", ctx.actor)
    if pub.campaign_id:
        ctx.dispatch("campaign.prepare_submission", {"publication_id": pub.id}, key=f"submit:{pub.id}")
    ctx.audit("publication.verified", "publication", pub.id)
    return {"state": "verified"}


def confirm_manual(session, pub: Publication, url: str, platform_id: str | None, by: str) -> None:
    """A person uploaded through the manual queue and reports the result."""
    from clipflow.shared import audit
    from clipflow.shared.queue import dispatch

    if pub.state != "manual_pending":
        raise ValueError(f"publication is {pub.state}")
    pub.url, pub.platform_id = url, platform_id or url
    pub.state, pub.published_at, pub.verified_at = "verified", utcnow(), utcnow()
    clip = session.get(RenderedClip, pub.clip_id)
    cand = session.get(ClipCandidate, clip.candidate_id)
    if cand.state == "scheduled":
        transition(session, cand, "published", f"user:{by}")
    if cand.state == "published":
        transition(session, cand, "monitored", f"user:{by}")
    if pub.campaign_id:
        dispatch(session, "campaign.prepare_submission", {"publication_id": pub.id}, key=f"submit:{pub.id}")
    audit.record(session, f"user:{by}", "publication.manual_confirmed", "publication", pub.id, url=url)


def active_publications(session):
    return session.scalars(select(Publication).where(Publication.state.in_(["verified", "monitoring"])))
