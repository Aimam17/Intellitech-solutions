"""End-to-end with real FFmpeg renders: rights gate -> detection -> scoring -> render/QC -> human review ->
publishing -> analytics -> campaign settlement, plus the incident controls."""

from datetime import timedelta

from sqlalchemy import select

from clipflow.integrations import publishers
from clipflow.shared.database import session_scope
from clipflow.shared.models import Account, AuditLog, Publication, RenderedClip, utcnow
from clipflow.shared.queue import drain
from tests.conftest import APPROVE, ingest, setup_world


def _render_one(c, source_video, **world):
    w = setup_world(c, **world)
    assert ingest(c, w, source_video).status_code == 202
    drain(force_due=True)
    clips = c.get("/api/clips").json()
    return w, clips


def test_full_pipeline(client, source_video):
    w, clips = _render_one(client, source_video)
    assert len(clips) == 1
    clip = clips[0]
    assert clip["qc"]["passed"] and clip["qc"]["width"] == 1080 and clip["qc"]["height"] == 1920
    assert clip["campaign_id"] == w["campaign"]["id"] and clip["disclosure"]
    assert "[laughter]" not in clip["title"]

    # Nothing publishes before a person approves, and approval needs the editorial checks.
    assert client.get("/api/publications").json() == []
    assert client.post(f"/api/clips/{clip['id']}/review", json={**APPROVE, "checks": {}}).status_code == 409
    assert client.post(f"/api/clips/{clip['id']}/review", json=APPROVE).status_code == 200
    drain(force_due=True)

    pubs = {p["account_id"]: p for p in client.get("/api/publications").json()}
    assert pubs[w["yt"]["id"]]["state"] == "verified" and pubs[w["yt"]["id"]]["url"].startswith("https://youtube.com/shorts/")
    yt = publishers.publisher_for("youtube", w["yt"]["id"], __import__("clipflow.shared.config", fromlist=["x"]).get_settings())
    assert next(iter(yt._load()["videos"].values()))["privacy"] == "private"   # private until pilot sign-off
    assert pubs[w["tt"]["id"]]["state"] == "manual_pending"  # TikTok: manual queue
    assert w["ig"]["id"] not in pubs  # Instagram access not verified: skipped
    tasks = {t["kind"] for t in client.get("/api/tasks").json()}
    assert "manual_upload" in tasks and "submit_to_campaign" in tasks

    # Same asset is never queued twice on one platform
    with session_scope() as s:
        assert s.scalar(select(RenderedClip)).status == "approved"
        assert len(s.scalars(select(Publication)).all()) == 2

    # Analytics: 24h snapshot from the platform
    with session_scope() as s:
        p = s.get(Publication, pubs[w["yt"]["id"]]["id"])
        p.published_at = utcnow() - timedelta(hours=25)
        publishers.publisher_for("youtube", w["yt"]["id"], __import__("clipflow.shared.config", fromlist=["x"]).get_settings()
                                 ).set_views(p.platform_id, 40000)
        from clipflow.shared.queue import dispatch

        dispatch(s, "analytics.collect_due", {}, key="collect")
    drain()
    rep = client.get("/api/reports/daily").json()
    assert rep["segments"]["brand:streamradar"]["median_views_24h"] == 40000

    # Settlement: 40k views x $1.50 = $60, capped at $50, less 10% fee = $45
    sub = next(t for t in client.get("/api/tasks").json() if t["kind"] == "submit_to_campaign")
    client.patch(f"/api/submissions/{sub['ref_id']}", json={"status": "approved", "verified_views": 40000, "by": "e"})
    rec = client.post(f"/api/campaigns/{w['campaign']['id']}/reconcile").json()
    assert rec["expected_payable"] == "45.00" and rec["outstanding"] == "45.00"


def test_dispute_blocks_and_queues_takedown_review(client, source_video):
    w, clips = _render_one(client, source_video, campaign=False)
    client.post(f"/api/clips/{clips[0]['id']}/review", json=APPROVE)
    drain(force_due=True)
    r = client.post(f"/api/rights/{w['right']['id']}/dispute", json={"by": "owner", "claim": "creator revoked permission"}).json()
    assert r["takedown_reviews"] == 1 and r["cancelled_publications"] == 1  # YouTube live, TikTok still in manual queue
    assert client.get("/api/candidates?state=blocked").json()
    assert {"takedown_review"} <= {t["kind"] for t in client.get("/api/tasks").json()}


def test_kill_switch_holds_publishing(client, source_video):
    w, clips = _render_one(client, source_video, campaign=False)
    client.post("/api/kill-switch", json={"enabled": True, "reason": "incident", "by": "owner"})
    client.post(f"/api/clips/{clips[0]['id']}/review", json=APPROVE)
    drain()  # do not force: held jobs are rescheduled an hour out
    assert client.get("/api/publications").json() == []
    held = [j for j in client.get("/api/jobs?status=pending").json() if j["type"] == "master.schedule"]
    assert held and "kill switch" in held[0]["last_error"]
    client.post("/api/kill-switch", json={"enabled": False, "reason": "resolved", "by": "owner"})
    drain(force_due=True)
    assert any(p["state"] == "verified" for p in client.get("/api/publications").json())


def test_gta_without_commercial_clearance_is_not_published(client, source_video):
    w, clips = _render_one(client, source_video, brand_tags=("gta",), creator_tags=("gta",), campaign=False)
    client.post(f"/api/clips/{clips[0]['id']}/review", json=APPROVE)
    drain(force_due=True)
    assert client.get("/api/publications").json() == []
    task = next(t for t in client.get("/api/tasks").json() if t["kind"] == "no_destination")
    assert any("GTA" in r for reasons in task["detail"]["reasons"].values() for r in reasons)


def test_ingest_refused_without_valid_rights(client, source_video):
    w = setup_world(client, campaign=False)
    client.post(f"/api/rights/{w['right']['id']}/dispute", json={"by": "o", "claim": "x"})
    r = ingest(client, w, source_video)
    assert r.status_code == 403


def test_ambiguous_upload_is_reconciled_not_duplicated(client, source_video, monkeypatch):
    w, clips = _render_one(client, source_video, campaign=False)
    real_upload = publishers.FakeYouTube.upload
    calls = []

    def flaky_upload(self, req, progress=None):
        calls.append(req.reference)
        real_upload(self, req, progress)  # the platform accepted it...
        raise publishers.AmbiguousResponse("connection reset")  # ...but we never heard back

    monkeypatch.setattr(publishers.FakeYouTube, "upload", flaky_upload)
    client.post(f"/api/clips/{clips[0]['id']}/review", json=APPROVE)
    drain(force_due=True)
    assert len(calls) == 1  # reconciled by reference on the next attempt, not re-uploaded
    with session_scope() as s:
        yt = s.scalar(select(Publication).join(Account).where(Account.platform == "youtube"))
        assert yt.state == "verified"
        assert s.scalar(select(AuditLog).where(AuditLog.action == "publication.published"))
