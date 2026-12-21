"""Agents 04 (book producer) and 05 (video producer)."""

from __future__ import annotations

import io
import json
import zipfile

from sqlalchemy import select

from ebookflow import pipeline
from ebookflow.agents.base import AgentContext, handles
from ebookflow.assets import save_asset
from ebookflow.models import Asset, AssetRight, Edition, Story, StoryPage
from ebookflow.render import BookSpec, PageSpec
from ebookflow.render.epub import render_epub
from ebookflow.render.pdf import render_digital_pdf, render_print_cover, render_print_interior
from ebookflow.render.video import Segment, render_promo, render_story_video

STUDIO_RIGHTS = {"origin": "derived", "provider": "studio", "model": "ebookflow-renderer",
                 "license_ref": "studio-owned composite of rights-cleared assets", "commercial_use": True}


def ai_statement(story: Story) -> str:
    parts = []
    if story.ai_generated_text:
        parts.append("text")
    if story.ai_generated_images:
        parts.append("illustrations")
    if not parts:
        return "Written and illustrated by the studio."
    made = " and ".join(parts)
    return (f"The {made} in this book were created with the help of AI tools, then reviewed, edited and approved by "
            f"our editors. {story.human_contribution}".strip())


def latest_asset(ctx: AgentContext, story: Story, kind: str) -> Asset | None:
    return ctx.session.scalar(select(Asset).where(Asset.story_id == story.id, Asset.kind == kind,
                                                  Asset.story_version == story.version)
                              .order_by(Asset.created_at.desc()).limit(1))


def book_spec(ctx: AgentContext, story: Story) -> BookSpec:
    pages = list(ctx.session.scalars(select(StoryPage).where(StoryPage.story_id == story.id).order_by(StoryPage.number)))
    cover = latest_asset(ctx, story, "cover")
    imprint = ctx.tenant.imprint or ctx.tenant.name
    year = ctx.now().year
    return BookSpec(
        story_id=story.id, title=story.title, subtitle=f"A picture book for ages {story.age_band}", imprint=imprint,
        byline=f"{imprint} Studio", age_band=story.age_band, language="en", synopsis=story.synopsis,
        copyright_line=f"Copyright © {year} {imprint}. All rights reserved.", ai_statement=ai_statement(story),
        cover_png=ctx.store.get(cover.storage_key),
        pages=[PageSpec(p.number, p.text, p.alt_text, ctx.store.get(ctx.owned(Asset, p.illustration_asset_id).storage_key),
                        p.motion) for p in pages],
        modified=ctx.now().strftime("%Y-%m-%dT%H:%M:%SZ"))


def _edition(ctx: AgentContext, story: Story, fmt: str, asset_ids: list[str], validation: dict) -> Edition:
    ed = ctx.session.scalar(select(Edition).where(Edition.story_id == story.id, Edition.format == fmt,
                                                  Edition.story_version == story.version))
    if ed is None:
        ed = Edition(tenant_id=ctx.tenant_id, story_id=story.id, story_version=story.version, format=fmt)
        ctx.session.add(ed)
    ed.asset_ids, ed.validation = asset_ids, validation
    ctx.session.flush()
    return ed


def _source_ids(ctx: AgentContext, story: Story) -> list[str]:
    pages = ctx.session.scalars(select(StoryPage.illustration_asset_id).where(StoryPage.story_id == story.id))
    cover = latest_asset(ctx, story, "cover")
    return [a for a in pages if a] + ([cover.id] if cover else [])


@handles("book.render", "book")
def render_book(ctx: AgentContext) -> dict:
    story = ctx.story()
    if story is None or story.state != "ILLUSTRATIONS_GENERATED":
        return {"skipped": f"story is {story.state if story else 'missing'}"}
    spec = book_spec(ctx, story)
    actor = f"agent:{ctx.agent}"
    rights = {**STUDIO_RIGHTS, "source_asset_ids": _source_ids(ctx, story)}
    results = {}

    def keep(kind: str, fmt: str, rendered, extra_assets: list[str] | None = None) -> None:
        asset = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind=kind,
                           data=rendered.data, ext=rendered.ext, mime=rendered.mime_type, actor=actor,
                           story_version=story.version, meta={**rendered.meta, "validation": rendered.validation},
                           rights=rights)
        _edition(ctx, story, fmt, [asset.id, *(extra_assets or [])], rendered.validation)
        results[fmt] = rendered.validation

    keep("epub", "epub", render_epub(spec))
    keep("pdf", "pdf", render_digital_pdf(spec, ctx.settings.trim_inches))
    interior = render_print_interior(spec, ctx.settings.trim_inches, ctx.settings.bleed_inches, ctx.settings.print_dpi)
    cover = render_print_cover(spec, interior.meta["page_count"], ctx.settings.trim_inches, ctx.settings.bleed_inches,
                               ctx.settings.print_dpi)
    cover_asset = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind="print_cover",
                             data=cover.data, ext=".pdf", mime="application/pdf", actor=actor, story_version=story.version,
                             meta={**cover.meta, "validation": cover.validation}, rights=rights)
    combined = {"ok": interior.validation["ok"] and cover.validation["ok"],
                "errors": interior.validation["errors"] + [f"cover: {e}" for e in cover.validation["errors"]],
                "warnings": interior.validation["warnings"] + [f"cover: {w}" for w in cover.validation["warnings"]],
                "tool": "pypdf", "page_count": interior.meta["page_count"], "spine_in": cover.meta["spine_in"]}
    interior.validation = combined
    keep("print_interior", "print", interior, [cover_asset.id])
    if all(v["ok"] for v in results.values()):
        pipeline.advance(ctx.session, story, "BOOK_RENDERED", actor)
        ctx.enqueue("video.render", "video", {"story_id": story.id}, key=f"video:{story.id}:v{story.version}")
    else:
        ctx.create_task("render_failed", f"Book files for '{story.title}' failed validation",
                        detail={k: v["errors"] for k, v in results.items() if not v["ok"]})
    return {k: v["ok"] for k, v in results.items()}


@handles("video.render", "video")
def render_video(ctx: AgentContext) -> dict:
    story = ctx.story()
    if story is None or story.state != "BOOK_RENDERED":
        return {"skipped": f"story is {story.state if story else 'missing'}"}
    actor = f"agent:{ctx.agent}"
    pages = list(ctx.session.scalars(select(StoryPage).where(StoryPage.story_id == story.id).order_by(StoryPage.number)))
    est = sum(len(p.text) for p in pages) / 1000 * ctx.settings.tts_cost_per_1k_chars
    ctx.check_budget(est)
    segments, narration_ids = [], []
    for p in pages:
        n = ctx.tts.speak(p.text)
        ctx.spend(n.provider, "narration", n.cost_usd, len(p.text), story_id=story.id)
        a = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind="narration",
                       data=n.audio, ext=n.ext, mime=n.mime_type, actor=actor, story_version=story.version,
                       duration_s=n.duration_s, meta={"page": p.number, "words": n.words, "voice": n.voice},
                       rights={"origin": "generated", "provider": n.provider, "model": n.model,
                               "license_ref": n.license_ref, "commercial_use": True, "prompt": p.text})
        narration_ids.append(a.id)
        art = ctx.store.get(ctx.owned(Asset, p.illustration_asset_id).storage_key)
        segments.append(Segment(p.number, art, p.text, n.audio, n.ext, n.duration_s, n.words, p.motion))
    music_asset = ctx.owned(Asset, ctx.payload.get("music_asset_id"))
    music = None
    if music_asset is not None:
        right = ctx.session.scalar(select(AssetRight).where(AssetRight.asset_id == music_asset.id))
        if right and right.commercial_use and right.verified_by:
            music = ctx.store.get(music_asset.storage_key)
    rights = {**STUDIO_RIGHTS, "source_asset_ids": _source_ids(ctx, story) + narration_ids
              + ([music_asset.id] if music else [])}
    video, vtt = render_story_video(segments, width=ctx.settings.video_width, height=ctx.settings.video_height,
                                    music=music, music_ext=".mp3")
    v_asset = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind="video",
                         data=video.data, ext=".mp4", mime="video/mp4", actor=actor, story_version=story.version,
                         duration_s=video.meta["duration_s"], meta={**video.meta, "validation": video.validation},
                         rights=rights)
    c_asset = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind="captions",
                         data=vtt.encode(), ext=".vtt", mime="text/vtt", actor=actor, story_version=story.version,
                         rights=rights)
    _edition(ctx, story, "video", [v_asset.id, c_asset.id], video.validation)
    pw, ph = (ctx.settings.video_height * 9 // 16) // 2 * 2, ctx.settings.video_height
    if ctx.settings.video_width >= 1920:
        pw, ph = 1080, 1920
    cover = latest_asset(ctx, story, "cover")
    promo = render_promo(segments, story.title, width=pw, height=ph, max_seconds=min(30, ctx.settings.promo_seconds + 10),
                         min_seconds=min(15, ctx.settings.promo_seconds), end_card_png=ctx.store.get(cover.storage_key))
    p_asset = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind="promo",
                         data=promo.data, ext=".mp4", mime="video/mp4", actor=actor, story_version=story.version,
                         duration_s=promo.meta["duration_s"], meta={**promo.meta, "validation": promo.validation},
                         rights=rights)
    _edition(ctx, story, "promo", [p_asset.id], promo.validation)
    # Bundle: everything a buyer of the complete bundle receives.
    bundle = _bundle(ctx, story)
    b_asset = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind="bundle",
                         data=bundle, ext=".zip", mime="application/zip", actor=actor, story_version=story.version,
                         rights=rights)
    _edition(ctx, story, "bundle", [b_asset.id], {"ok": True, "errors": [], "warnings": [], "tool": "zip"})
    if video.validation["ok"] and promo.validation["ok"]:
        pipeline.advance(ctx.session, story, "VIDEO_RENDERED", actor)
        ctx.enqueue("qa.run", "qa", {"story_id": story.id}, key=f"qa:{story.id}:v{story.version}")
    else:
        ctx.create_task("render_failed", f"Video for '{story.title}' failed validation",
                        detail={"video": video.validation["errors"], "promo": promo.validation["errors"]})
    return {"video_s": video.meta["duration_s"], "promo_s": promo.meta["duration_s"]}


def _bundle(ctx: AgentContext, story: Story) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for fmt, name in (("epub", f"{story.slug}.epub"), ("pdf", f"{story.slug}.pdf"), ("video", f"{story.slug}.mp4")):
            ed = ctx.session.scalar(select(Edition).where(Edition.story_id == story.id, Edition.format == fmt,
                                                          Edition.story_version == story.version))
            if ed:
                z.writestr(name, ctx.store.get(ctx.owned(Asset, ed.asset_ids[0]).storage_key))
        z.writestr("about.json", json.dumps({"title": story.title, "age_band": story.age_band, "version": story.version,
                                             "ai_statement": ai_statement(story)}, indent=2))
    return buf.getvalue()
