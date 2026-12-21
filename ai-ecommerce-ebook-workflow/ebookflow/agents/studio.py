"""Agents 02 (story writer) and 03 (illustrator), plus character bibles.

The writer drafts an original manuscript for an editor-approved idea and checks it against the age band and the
content policy, retrying with the problems listed; it never moves a draft forward with policy failures. The
illustrator only runs after an editor approves the manuscript version, builds every prompt from the character bible
and the franchise style guide, passes character reference sheets so characters stay consistent, and records
provenance and commercial terms for each image.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from ebookflow import content, pipeline
from ebookflow.agents.base import AgentContext, BudgetExceeded, NotAuthorized, StoryBudgetExceeded, handles
from ebookflow.assets import save_asset
from ebookflow.models import Asset, Character, Franchise, Story, StoryIdea, StoryPage
from ebookflow.queue import Reschedule

MAX_ATTEMPTS = 3


def _brief(ctx: AgentContext, story: Story) -> dict:
    chars = [ctx.owned(Character, cid) for cid in story.character_ids]
    franchise = ctx.owned(Franchise, story.franchise_id)
    idea = ctx.owned(StoryIdea, story.idea_id)
    return {"title": story.title, "premise": idea.premise if idea else story.synopsis, "topic": idea.topic if idea else story.category,
            "age_band": story.age_band, "franchise": franchise.name if franchise else None,
            "franchise_description": franchise.description if franchise else "",
            "characters": [{"name": c.name, "bible": c.bible} for c in chars if c],
            "editor_notes": ctx.payload.get("editor_notes", "")}


@handles("story.write", "writer")
def write_story(ctx: AgentContext) -> dict:
    story = ctx.story()
    if story is None or story.state not in ("IDEA_APPROVED", "STORY_GENERATED", "QA_REVIEW", "HUMAN_APPROVED",
                                            "ILLUSTRATIONS_GENERATED", "BOOK_RENDERED", "VIDEO_RENDERED"):
        return {"skipped": "story not in a writable state"}
    brief = _brief(ctx, story)
    draft = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        draft = ctx.llm.write_story(brief)
        if not draft.problems:
            break
        brief["editor_notes"] = (brief.get("editor_notes", "") + "\nFix these problems: " + "; ".join(draft.problems))[:3000]
        ctx.audit("story.draft_rejected", "story", story.id, attempt=attempt, problems=draft.problems[:10])
    if draft.problems:
        ctx.create_task("manuscript_problems", f"Writer could not produce a clean draft of '{story.title}'",
                        detail={"problems": draft.problems[:20]})
        return {"problems": draft.problems}
    # Replace pages (a revision clears art links; the illustrator re-runs for the new version).
    for p in list(ctx.session.scalars(select(StoryPage).where(StoryPage.story_id == story.id))):
        ctx.session.delete(p)
    ctx.session.flush()
    names = {c.name: c.id for c in (ctx.owned(Character, cid) for cid in story.character_ids) if c}
    for i, p in enumerate(draft.pages, start=1):
        ctx.session.add(StoryPage(tenant_id=ctx.tenant_id, story_id=story.id, number=i, text=p.text, scene=p.scene,
                                  character_ids=[names[n] for n in p.characters if n in names],
                                  environment=p.environment, alt_text=p.alt_text, motion=p.motion))
    story.title, story.synopsis, story.objectives = draft.title or story.title, draft.synopsis, draft.objectives
    story.narration_script, story.sequel_ideas = draft.narration_script, draft.sequel_ideas
    story.ai_generated_text = True
    ctx.session.flush()
    pipeline.advance(ctx.session, story, "STORY_GENERATED", f"agent:{ctx.agent}")
    ctx.create_task("manuscript_review", f"Review and approve the manuscript of '{story.title}' (v{story.version})",
                    due=ctx.now().date() + timedelta(days=3))
    return {"pages": len(draft.pages), "version": story.version}


@handles("character.draft", "writer")
def draft_character(ctx: AgentContext) -> dict:
    ch = ctx.owned(Character, ctx.payload["character_id"])
    franchise = ctx.owned(Franchise, ch.franchise_id)
    ch.bible = ctx.llm.draft_character({"name": ch.name, "franchise": franchise.name, "theme": franchise.theme,
                                        "style_guide": franchise.style_guide, **ctx.payload.get("hints", {})})
    ch.approved_by = ch.approved_at = None
    ctx.enqueue("character.reference", "illustrator", {"character_id": ch.id}, key=f"charref:{ch.id}:{ch.version}")
    return {"character": ch.id}


def _prompt(page_scene: str, chars: list[Character], franchise: Franchise | None, environment: str) -> str:
    style = franchise.style_guide if franchise else {}
    who = "; ".join(f"{c.name}: {c.bible.get('species', '')}, {c.bible.get('appearance', '')}, wearing "
                    f"{c.bible.get('clothing', '')}, proportions {c.bible.get('proportions', '')}, never "
                    f"{', '.join(c.bible.get('never', []))}" for c in chars)
    return (f"Children's picture-book illustration, original characters only, no text or letters in the image. "
            f"Scene: {page_scene}. Setting: {environment}. Characters exactly as their reference sheets: {who}. "
            f"Style: {style.get('line', 'soft shapes')}, palette {', '.join(style.get('palette', []))}, lighting "
            f"{style.get('lighting', 'warm')}. Gentle, friendly, safe for ages 3-6.")


def _image(ctx: AgentContext, prompt: str, refs: list[bytes], palette: list[str], chars: list[Character],
           story_id: str | None) -> tuple:
    ctx.check_budget(ctx.settings.image_cost_usd)  # stop before spending past a cap
    if content.scan(prompt).failed:
        raise NotAuthorized("content.third_party_ip", "illustration prompt failed the content policy")
    img = ctx.images.generate(prompt, size=1024, references=refs, palette=palette,
                              characters=[{"name": c.name, "bible": c.bible} for c in chars])
    ctx.spend(img.provider, "illustration", img.cost_usd, 1, story_id=story_id)
    return img


@handles("character.reference", "illustrator")
def character_reference(ctx: AgentContext) -> dict:
    ch = ctx.owned(Character, ctx.payload["character_id"])
    franchise = ctx.owned(Franchise, ch.franchise_id)
    prompt = _prompt(f"character reference sheet of {ch.name}, front view, neutral pose, plain background", [ch],
                     franchise, "plain studio background")
    img = _image(ctx, prompt, [], (franchise.style_guide or {}).get("palette", []), [ch], None)
    asset = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=None, kind="reference",
                       data=img.png, ext=".png", mime="image/png", actor=f"agent:{ctx.agent}", character_id=ch.id,
                       rights={"origin": "generated", "provider": img.provider, "model": img.model,
                               "license_ref": img.license_ref, "commercial_use": True, "prompt": prompt})
    ch.reference_asset_ids = [*ch.reference_asset_ids, asset.id][-4:]
    ctx.create_task("character_review", f"Approve the character bible and reference art for {ch.name}")
    return {"asset": asset.id}


@handles("illustrations.generate", "illustrator")
def illustrate(ctx: AgentContext) -> dict:
    story = ctx.story()
    if story is None:
        return {"skipped": "no story"}
    if story.manuscript_approved_version != story.version:
        raise NotAuthorized("illustration.generate", "the current manuscript version is not approved by an editor")
    chars = {c.id: c for c in (ctx.owned(Character, cid) for cid in story.character_ids) if c}
    unapproved = [c.name for c in chars.values() if not c.approved_by]
    if unapproved:
        raise NotAuthorized("illustration.generate", f"character designs not approved: {unapproved}")
    franchise = ctx.owned(Franchise, story.franchise_id)
    palette = (franchise.style_guide or {}).get("palette", []) if franchise else []
    only = set(ctx.payload.get("pages") or [])
    pages = [p for p in ctx.session.scalars(select(StoryPage).where(StoryPage.story_id == story.id)
                                            .order_by(StoryPage.number)) if not only or p.number in only]
    # Price the whole batch first: a story never starts illustrating if it cannot finish within its budget.
    ctx.check_budget(Decimal(str(ctx.settings.image_cost_usd)) * (len([p for p in pages if not p.illustration_asset_id or only]) + 1))
    made = 0
    for p in pages:
        if p.illustration_asset_id and not only:
            continue  # idempotent: a retried job continues where it stopped
        on_page = [chars[c] for c in p.character_ids if c in chars] or list(chars.values())[:1]
        refs = [ctx.store.get(a.storage_key) for c in on_page for a in
                (ctx.owned(Asset, aid) for aid in c.reference_asset_ids[-1:]) if a]
        prompt = _prompt(p.scene, on_page, franchise, p.environment)
        try:
            img = _image(ctx, prompt, refs, palette, on_page, story.id)
        except (BudgetExceeded, NotAuthorized, StoryBudgetExceeded):
            raise
        except Exception as e:  # provider error mid-batch: keep the paid-for pages, retry the rest later
            if made:
                raise Reschedule(120, f"image provider error after {made} pages: {e}", keep_changes=True) from e
            raise
        asset = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind="illustration",
                           data=img.png, ext=".png", mime="image/png", actor=f"agent:{ctx.agent}",
                           story_version=story.version, meta={"page": p.number, "characters": [c.id for c in on_page],
                                                              "references": [c.reference_asset_ids[-1:] for c in on_page]},
                           rights={"origin": "generated", "provider": img.provider, "model": img.model,
                                   "license_ref": img.license_ref, "commercial_use": True, "prompt": prompt,
                                   "source_asset_ids": [aid for c in on_page for aid in c.reference_asset_ids[-1:]]})
        p.illustration_asset_id = asset.id
        made += 1
        ctx.session.flush()
    cover = ctx.session.scalar(select(Asset).where(Asset.story_id == story.id, Asset.kind == "cover",
                                                   Asset.story_version == story.version))
    if cover is None or only:
        prompt = _prompt(f"book cover for '{story.title}', the main characters together, space at the top for a title",
                         list(chars.values()), franchise, "the story's main setting")
        img = _image(ctx, prompt, [ctx.store.get(a.storage_key) for c in chars.values()
                                   for a in (ctx.owned(Asset, aid) for aid in c.reference_asset_ids[-1:]) if a],
                     palette, list(chars.values()), story.id)
        save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind="cover", data=img.png,
                   ext=".png", mime="image/png", actor=f"agent:{ctx.agent}", story_version=story.version,
                   rights={"origin": "generated", "provider": img.provider, "model": img.model,
                           "license_ref": img.license_ref, "commercial_use": True, "prompt": prompt})
    story.ai_generated_images = True
    pipeline.advance(ctx.session, story, "ILLUSTRATIONS_GENERATED", f"agent:{ctx.agent}")
    # The art that makes up this version (including pages kept from the previous one) carries the new version.
    current = {p.illustration_asset_id for p in ctx.session.scalars(select(StoryPage).where(StoryPage.story_id == story.id))}
    newest_cover = ctx.session.scalar(select(Asset).where(Asset.story_id == story.id, Asset.kind == "cover")
                                      .order_by(Asset.created_at.desc()).limit(1))
    for a in ctx.session.scalars(select(Asset).where(Asset.id.in_(current))):
        a.story_version = story.version
    if newest_cover is not None:
        newest_cover.story_version = story.version
    ctx.enqueue("book.render", "book", {"story_id": story.id}, key=f"book:{story.id}:v{story.version}")
    return {"illustrations": made, "version": story.version}
