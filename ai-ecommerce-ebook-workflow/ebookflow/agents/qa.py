"""Agent 06 — quality assurance. Automated checks on one story version; an editor still approves every final book
and video (pipeline.py will not reach HUMAN_APPROVED without both)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from ebookflow import content, pipeline
from ebookflow.agents.base import AgentContext, handles, story_spend
from ebookflow.models import Asset, AssetRight, Character, Edition, Franchise, QAReport, Story, StoryPage


def _check(name: str, status: str, detail) -> dict:
    return {"name": name, "status": status, "detail": detail}


def run_checks(ctx: AgentContext, story: Story) -> list[dict]:
    pages = list(ctx.session.scalars(select(StoryPage).where(StoryPage.story_id == story.id).order_by(StoryPage.number)))
    editions = {e.format: e for e in ctx.session.scalars(select(Edition).where(
        Edition.story_id == story.id, Edition.story_version == story.version))}
    text = "\n".join(p.text for p in pages)
    out = []

    issues = content.reading_issues([p.text for p in pages], story.age_band)
    out.append(_check("age_suitability", "fail" if issues else "pass", issues or f"fits ages {story.age_band}"))

    found = content.scan("\n".join([story.title, story.synopsis, text, story.narration_script,
                                    *(p.scene for p in pages), *(p.alt_text for p in pages)]))
    if found.failed:
        out.append(_check("content_policy", "fail", found.as_dict()))
    elif found.review:
        out.append(_check("content_policy", "warn", {"editor_should_check": sorted(set(found.review))}))
    else:
        out.append(_check("content_policy", "pass", "no policy terms found"))

    worst, worst_title = 0.0, None
    for other in ctx.session.scalars(select(Story).where(Story.tenant_id == ctx.tenant_id, Story.id != story.id)):
        other_text = "\n".join(ctx.session.scalars(select(StoryPage.text).where(StoryPage.story_id == other.id)))
        sim = content.similarity(text, other_text)
        if sim > worst:
            worst, worst_title = sim, other.title
    status = "fail" if worst > 0.35 else "warn" if worst > 0.2 else "pass"
    out.append(_check("originality", status, {"most_similar": worst_title, "similarity": round(worst, 3),
                                              "rule": "fail above 0.35, review above 0.20 (word 5-gram overlap)"}))

    asset_ids = {p.illustration_asset_id for p in pages if p.illustration_asset_id}
    for e in editions.values():
        asset_ids.update(e.asset_ids)
    cover = ctx.session.scalar(select(Asset.id).where(Asset.story_id == story.id, Asset.kind == "cover",
                                                      Asset.story_version == story.version))
    if cover:
        asset_ids.add(cover)
    asset_ids.update(ctx.session.scalars(select(Asset.id).where(Asset.story_id == story.id, Asset.kind == "narration",
                                                                Asset.story_version == story.version)))
    rights = {r.asset_id: r for r in ctx.session.scalars(select(AssetRight).where(AssetRight.asset_id.in_(asset_ids)))}
    problems = []
    for aid in sorted(asset_ids):
        r = rights.get(aid)
        if r is None:
            problems.append(f"{aid}: no rights record")
        elif not r.commercial_use:
            problems.append(f"{aid}: commercial use not permitted")
        elif r.origin == "licensed" and not r.verified_by:
            problems.append(f"{aid}: licence not verified by a person")
    out.append(_check("rights_and_provenance", "fail" if problems else "pass",
                      problems or f"{len(asset_ids)} assets with commercial rights recorded"))

    chars = {c.id: c for c in (ctx.owned(Character, cid) for cid in story.character_ids) if c}
    vis = [f"{c.name}: design not approved" for c in chars.values() if not c.approved_by]
    for p in pages:
        a = ctx.owned(Asset, p.illustration_asset_id)
        if a is None:
            vis.append(f"page {p.number}: no illustration")
        elif p.character_ids and not any(a.meta.get("references") or []):
            vis.append(f"page {p.number}: drawn without the character reference sheet")
    out.append(_check("visual_consistency", "fail" if vis else "pass", vis or "every page used the approved references"))

    a11y = [f"page {p.number}: alt text too short" for p in pages if len(content.words(p.alt_text)) < 4]
    epub = editions.get("epub")
    if epub is None or not epub.validation.get("ok"):
        a11y.append("EPUB missing or invalid")
    out.append(_check("accessibility", "fail" if a11y else "pass", a11y or "alt text on every image; EPUB accessibility metadata"))

    fmt_errors, fmt_warnings = [], []
    for fmt in ("epub", "pdf", "print"):
        e = editions.get(fmt)
        if e is None:
            fmt_errors.append(f"{fmt} missing")
            continue
        fmt_errors += [f"{fmt}: {x}" for x in e.validation.get("errors", [])]
        fmt_warnings += [f"{fmt}: {x}" for x in e.validation.get("warnings", [])]
    out.append(_check("formatting", "fail" if fmt_errors else "warn" if fmt_warnings else "pass",
                      fmt_errors or fmt_warnings or "EPUB, PDF and print files validated"))

    av_errors, av_warn = [], []
    for fmt in ("video", "promo"):
        e = editions.get(fmt)
        if e is None:
            av_errors.append(f"{fmt} missing")
            continue
        av_errors += [f"{fmt}: {x}" for x in e.validation.get("errors", [])]
        av_warn += [f"{fmt}: {x}" for x in e.validation.get("warnings", [])]
    video = editions.get("video")
    if video is not None:
        lo, hi = content.age_rules(story.age_band)["video_minutes"]
        minutes = (video.validation.get("duration_s") or 0) / 60
        if not lo <= minutes <= hi:
            av_warn.append(f"story video is {minutes:.1f} min; ages {story.age_band} usually {lo}-{hi} min")
    out.append(_check("audio_video_sync", "fail" if av_errors else "warn" if av_warn else "pass",
                      av_errors or av_warn or "narration, captions and video in sync"))

    disclosure = []
    if (story.ai_generated_text or story.ai_generated_images) and not story.human_contribution.strip():
        disclosure.append("describe the editors' creative contribution (needed for the copyright position and the "
                          "book's AI statement)")
    out.append(_check("marketplace_disclosure", "warn" if disclosure else "pass",
                      disclosure or {"ai_generated_text": story.ai_generated_text,
                                     "ai_generated_images": story.ai_generated_images}))

    franchise = ctx.owned(Franchise, story.franchise_id)
    tm = [] if franchise is None or franchise.trademark_checked else [
        f"franchise name '{franchise.name}' has not been trademark-checked"]
    out.append(_check("trademark_clearance", "fail" if tm else "pass", tm or "cleared"))

    spent = story_spend(ctx.session, story.id)
    budget = min(Decimal(str(story.budget_usd)), Decimal(str(ctx.settings.story_budget_usd)))
    out.append(_check("production_cost", "warn" if spent > budget * Decimal("0.8") else "pass",
                      {"spent_usd": str(spent.quantize(Decimal("0.01"))), "budget_usd": str(budget)}))
    return out


@handles("qa.run", "qa")
def run_qa(ctx: AgentContext) -> dict:
    story = ctx.story()
    if story is None or story.state not in ("VIDEO_RENDERED", "QA_REVIEW"):
        return {"skipped": f"story is {story.state if story else 'missing'}"}
    checks = run_checks(ctx, story)
    passed = not any(c["status"] == "fail" for c in checks)
    report = QAReport(tenant_id=ctx.tenant_id, story_id=story.id, story_version=story.version, checks=checks,
                      passed=passed)
    ctx.session.add(report)
    ctx.session.flush()
    if story.state == "VIDEO_RENDERED":
        pipeline.advance(ctx.session, story, "QA_REVIEW", f"agent:{ctx.agent}")
    failed = [c["name"] for c in checks if c["status"] == "fail"]
    title = (f"Final editorial review of '{story.title}' v{story.version}" if passed
             else f"QA failed for '{story.title}' v{story.version}: {', '.join(failed)}")
    ctx.create_task("final_review" if passed else "qa_failed", title, due=ctx.now().date() + timedelta(days=3),
                    detail={"qa_report_id": report.id})
    return {"passed": passed, "failed": failed}
