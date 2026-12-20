"""Production workflow: trend scoring, editorial gates, the state machine, budgets and QA."""

import pytest
from sqlalchemy import select

from ebookflow import pipeline
from ebookflow.agents.research import band, weighted_score
from ebookflow.db import session_scope
from ebookflow.models import AssetRight, Job, JobStatus, Story, StoryIdea, StoryPage
from tests.conftest import EDITOR, PRODUCER, PUBLISHER, approve_all, csv_file, drain, new_story, sign_off, to_qa


def test_demo_runs_end_to_end():
    from ebookflow import demo

    assert demo.main() == 0


def test_weighted_score_matches_the_specification():
    f = {"demand": 90, "competition": 75, "growth": 85, "profitability": 80, "seasonality": 70, "brand": 95}
    assert weighted_score(f) == 83.0
    assert band(83) == "prioritize" and band(80) == "prioritize" and band(79.9) == "investigate"
    assert band(65) == "investigate" and band(64.9) == "deprioritize"


def test_trend_import_scores_with_evidence_and_blocks_others_ip(api, studio):
    T = studio["tenant"]
    series = ("Week,bedtime animals: (United States),paw patrol: (United States)\n"
              + "".join(f"2026-11-{d:02d},{50 + d},{90 + d % 3}\n" for d in range(1, 9)))
    api("POST", f"/tenants/{T}/trends/imports", PRODUCER, data={"source": "google_trends",
        "authorization": "Exported from our own Google Trends session"}, files=csv_file("t.csv", series))
    api("POST", f"/tenants/{T}/trends/imports", PRODUCER, data={"source": "seasonal",
        "authorization": "Studio seasonal calendar"},
        files=csv_file("s.csv", "topic,metric,value\nbedtime animals,competition,20\nbedtime animals,season,80\n"))
    drain()
    ideas = {i["topic"]: i for i in api("GET", f"/tenants/{T}/ideas", EDITOR)}
    assert ideas["paw patrol"]["status"] == "blocked" and ideas["paw patrol"]["checks"]["rights"] == ["paw patrol"]
    bedtime = ideas["bedtime animals"]
    assert bedtime["factors"]["competition"] == 80  # low competition = 100 - 20
    assert {e["metric"] for e in bedtime["evidence"]} >= {"interest", "growth", "competition", "season"}
    report = api("GET", f"/tenants/{T}/reports", EDITOR, params={"kind": "trend_top10"})[0]
    assert report["body"]["ideas"][0]["topic"] == "bedtime animals"
    api("POST", f"/tenants/{T}/ideas/{ideas['paw patrol']['id']}/decision", EDITOR, expect=409,
        json={"approve": True, "character_ids": [studio["character"]]})


def test_unknown_trend_layout_dead_letters_with_a_clear_error(api, studio):
    T = studio["tenant"]
    api("POST", f"/tenants/{T}/trends/imports", PRODUCER, data={"source": "social", "authorization": "Our own exports"},
        files=csv_file("x.csv", "a,b\n1,2\n"))
    drain()
    dead = api("GET", f"/tenants/{T}/jobs", PUBLISHER, params={"status": "dead"})
    assert dead and "unrecognised layout" in dead[0]["last_error"]


def test_manuscript_gate_and_state_machine(api, studio):
    T = studio["tenant"]
    sid = new_story(api, studio)
    story = api("GET", f"/tenants/{T}/stories/{sid}", EDITOR)
    assert story["state"] == "STORY_GENERATED" and 16 <= len(story["pages"]) <= 32
    # A forged illustration job without manuscript approval is refused and nothing is drawn.
    from ebookflow import queue as q

    with session_scope() as s:
        q.enqueue(s, tenant_id=T, type="illustrations.generate", bot="illustrator", story_id=sid, payload={"story_id": sid})
    drain()
    with session_scope() as s:
        job = s.scalar(select(Job).where(Job.type == "illustrations.generate"))
        assert job.status == JobStatus.dead and "not approved" in job.last_error
        assert all(p.illustration_asset_id is None for p in s.scalars(select(StoryPage).where(StoryPage.story_id == sid)))
        st = s.get(Story, sid)
        for bad in ("BOOK_RENDERED", "QA_REVIEW", "HUMAN_APPROVED", "PUBLISHED"):
            with pytest.raises(pipeline.PipelineError):
                pipeline.check(s, st, bad)
    # Producers cannot approve manuscripts; editors can.
    api("POST", f"/tenants/{T}/stories/{sid}/manuscript/approve", PRODUCER, json={}, expect=403)
    api("POST", f"/tenants/{T}/stories/{sid}/manuscript/approve", EDITOR, json={})


def test_editing_a_page_resets_manuscript_approval_and_policy_applies(api, studio):
    T = studio["tenant"]
    sid = new_story(api, studio)
    api("PUT", f"/tenants/{T}/stories/{sid}/pages/1", EDITOR, json={"text": "Milo meets Paw Patrol."}, expect=422)
    api("PUT", f"/tenants/{T}/stories/{sid}/pages/1", EDITOR, json={"text": "Milo meets a sleepy owl."})
    with session_scope() as s:
        assert s.get(Story, sid).manuscript_approved_version is None


def test_full_production_reaches_qa_with_valid_editions(api, studio):
    T = studio["tenant"]
    sid = to_qa(api, studio)
    story = api("GET", f"/tenants/{T}/stories/{sid}", EDITOR)
    assert story["state"] == "QA_REVIEW", story["state"]
    formats = {e["format"]: e["validation"]["ok"] for e in story["editions"]}
    assert formats == {"epub": True, "pdf": True, "print": True, "video": True, "promo": True, "bundle": True}
    checks = {c["name"]: c["status"] for c in story["qa"]["checks"]}
    assert story["qa"]["passed"] and checks["rights_and_provenance"] == "pass" and checks["visual_consistency"] == "pass"
    with session_scope() as s:  # every page's art used the approved reference sheet; rights recorded for all
        pages = list(s.scalars(select(StoryPage).where(StoryPage.story_id == sid)))
        for p in pages:
            r = s.scalar(select(AssetRight).where(AssetRight.asset_id == p.illustration_asset_id))
            assert r.origin == "generated" and r.commercial_use and r.prompt_sha256 and r.source_asset_ids


def test_final_approval_needs_checklist_and_both_kinds(api, studio):
    T = studio["tenant"]
    sid = to_qa(api, studio)
    api("POST", f"/tenants/{T}/stories/{sid}/final-approval", EDITOR, expect=422,
        json={"kind": "book", "checklist": {"read_every_page_aloud": True}})
    from ebookflow.api import FINAL_CHECKLIST

    api("POST", f"/tenants/{T}/stories/{sid}/final-approval", EDITOR,
        json={"kind": "book", "checklist": {k: True for k in FINAL_CHECKLIST["book"]}})
    assert api("GET", f"/tenants/{T}/stories/{sid}", EDITOR)["state"] == "QA_REVIEW"  # video still needs sign-off
    sign_off(api, T, sid)
    assert api("GET", f"/tenants/{T}/stories/{sid}", EDITOR)["state"] == "HUMAN_APPROVED"


def test_changes_after_approval_bump_version_and_invalidate_publishing(api, studio):
    T = studio["tenant"]
    sid = to_qa(api, studio)
    sign_off(api, T, sid)
    approval = next(a for a in api("GET", f"/tenants/{T}/approvals", PUBLISHER) if a["action"] == "shopify.publish")
    api("POST", f"/tenants/{T}/stories/{sid}/request-changes", EDITOR, json={"target": "art", "notes": "Warmer colours on page 3", "pages": [3]})
    drain()
    story = api("GET", f"/tenants/{T}/stories/{sid}", EDITOR)
    assert story["version"] == 2 and story["state"] == "QA_REVIEW"  # art revision re-rendered and re-checked
    assert story["manuscript_approved_version"] == 2  # text unchanged: manuscript approval carries over
    api("POST", f"/tenants/{T}/approvals/{approval['id']}/decision", PUBLISHER, json={"approve": True}, expect=409)


def test_story_budget_stops_paid_work_before_overspending(api, studio, monkeypatch):
    T = studio["tenant"]
    monkeypatch.setenv("EBOOKFLOW_IMAGE_COST_USD", "5")
    from ebookflow.config import get_settings

    get_settings.cache_clear()
    sid = new_story(api, studio, title="Pricey Pictures", budget=20)
    api("POST", f"/tenants/{T}/stories/{sid}/manuscript/approve", EDITOR, json={})
    drain()
    with session_scope() as s:
        job = s.scalar(select(Job).where(Job.type == "illustrations.generate"))
        assert job.status == JobStatus.dead and "budget" in job.last_error
        assert all(p.illustration_asset_id is None for p in s.scalars(select(StoryPage).where(StoryPage.story_id == sid)))
    budgets = api("GET", f"/tenants/{T}/budgets", PUBLISHER)
    assert budgets["agents"]["illustrator"]["spent_usd"] == "0.00"


def test_agent_monthly_cap_pauses_work(api, studio, monkeypatch):
    monkeypatch.setenv("EBOOKFLOW_AGENT_BUDGETS_USD", '{"writer": 0}')
    from ebookflow.config import get_settings

    get_settings.cache_clear()
    T = studio["tenant"]
    idea = api("POST", f"/tenants/{T}/ideas", PRODUCER, json={"title": "Capped", "topic": "owls", "franchise_id": studio["franchise"]})
    api("POST", f"/tenants/{T}/ideas/{idea['id']}/decision", EDITOR, json={"approve": True, "character_ids": [studio["character"]]})
    from ebookflow.worker import run_until_idle

    run_until_idle()
    with session_scope() as s:
        job = s.scalar(select(Job).where(Job.type == "story.write"))
        assert job.status == JobStatus.pending and "budget reached" in (job.last_error or "")


def test_qa_fails_without_trademark_clearance_or_licence(api, studio):
    T = studio["tenant"]
    api("POST", f"/tenants/{T}/franchises/{studio['franchise']}/trademark-check", PUBLISHER,
        json={"cleared": False, "note": "conflict found in class 16, rename needed"})
    sid = to_qa(api, studio)
    story = api("GET", f"/tenants/{T}/stories/{sid}", EDITOR)
    assert not story["qa"]["passed"]
    assert {c["name"]: c["status"] for c in story["qa"]["checks"]}["trademark_clearance"] == "fail"
    from ebookflow.api import FINAL_CHECKLIST

    api("POST", f"/tenants/{T}/stories/{sid}/final-approval", EDITOR, expect=409,
        json={"kind": "book", "checklist": {k: True for k in FINAL_CHECKLIST["book"]}})


def test_idea_approval_requires_characters_from_the_franchise(api, studio):
    T = studio["tenant"]
    other = next(f for f in api("GET", f"/tenants/{T}/franchises", EDITOR) if f["name"].startswith("Dino"))
    idea = api("POST", f"/tenants/{T}/ideas", PRODUCER, json={"title": "Dino Day", "topic": "dinosaurs", "franchise_id": other["id"]})
    api("POST", f"/tenants/{T}/ideas/{idea['id']}/decision", EDITOR, expect=422,
        json={"approve": True, "character_ids": [studio["character"]]})
    with session_scope() as s:
        assert s.get(StoryIdea, idea["id"]).status == "proposed"
    _ = approve_all
