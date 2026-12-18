"""End-to-end pilot demo with a generated source video (no third-party footage).

Sets up StreamRadar (active) plus CultureWire and GTA Culture (held back, as the proposal's staged launch
says), records a license for a fictional creator, enrols a paid campaign, ingests a 90-second "stream",
and runs discovery -> scoring -> render + QC -> human review -> publishing -> analytics -> reconciliation.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

TRANSCRIPT = [
    {"start": 0, "end": 6, "text": "okay chat we're walking down to the pier right now"},
    {"start": 6, "end": 14, "text": "it's pretty quiet out here today, let's see who's around"},
    {"start": 14, "end": 24, "text": "this guy says he can do a backflip off the railing, I don't believe him"},
    {"start": 24, "end": 33, "text": "alright alright go for it, chat watch this"},
    {"start": 33, "end": 38, "text": "no way he actually did it [laughter]"},
    {"start": 38, "end": 45, "text": "bro what was that, are you serious, that was clean"},
    {"start": 45, "end": 55, "text": "give it up for him chat, that was insane"},
    {"start": 55, "end": 66, "text": "okay we're heading back to get food now"},
    {"start": 66, "end": 78, "text": "someone in chat is saying he got arrested last week for fraud, I don't know about that"},
    {"start": 78, "end": 90, "text": "anyway let's keep walking"},
]


def make_source(path: str) -> None:
    """90s 1920x1080 test stream: quiet audio with a loud burst at 33-38s (the moment) and 70-72s."""
    vol = "if(between(t,33,38),1.0,if(between(t,70,72),0.7,0.04))"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=90",
                    "-f", "lavfi", "-i", f"sine=frequency=330:duration=90,volume='{vol}':eval=frame",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", path], check=True)


def chat_signal() -> list[dict]:
    out = []
    for t in range(0, 90, 5):
        msgs = 40 + (t % 3) * 4
        if 33 <= t <= 40:
            msgs = 420
        out.append({"t": t, "messages": msgs, "clips": 4 if t == 35 else 0})
    return out


def main() -> None:
    work = tempfile.mkdtemp(prefix="clipflow-demo-")
    os.environ.setdefault("CLIPFLOW_DATABASE_URL", f"sqlite:///{work}/demo.db")
    os.environ.setdefault("CLIPFLOW_STORAGE_PATH", f"{work}/media")
    os.environ.setdefault("CLIPFLOW_QUEUE_MODE", "inline")

    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from clipflow.api import app
    from clipflow.integrations.publishers import publisher_for
    from clipflow.shared.config import get_settings
    from clipflow.shared.database import session_scope
    from clipflow.shared.models import Account, Publication, utcnow
    from clipflow.shared.queue import dispatch, drain

    get_settings.cache_clear()
    src = f"{work}/stream.mp4"
    make_source(src)

    with TestClient(app) as c:
        post = lambda path, **kw: c.post("/api" + path, **kw).json()  # noqa: E731
        sr = post("/brands", json={"name": "StreamRadar", "slug": "streamradar", "tags": ["irl"], "active": True})
        post("/brands", json={"name": "CultureWire", "slug": "culturewire", "tags": ["podcast", "celebrity"]})
        post("/brands", json={"name": "GTA Culture", "slug": "gta-culture", "tags": ["gta"]})
        yt = post("/accounts", json={"brand_id": sr["id"], "platform": "youtube", "handle": "streamradar",
                                     "publish_mode": "api", "authorized": True})
        post("/accounts", json={"brand_id": sr["id"], "platform": "tiktok", "handle": "streamradar", "authorized": True})
        post("/accounts", json={"brand_id": sr["id"], "platform": "instagram", "handle": "streamradar"})  # not yet verified

        creator = post("/creators", json={"name": "Creator A", "tags": ["irl"], "twitch_user_id": "1001"})
        right = post("/rights", json={
            "creator_id": creator["id"], "platforms": ["youtube", "tiktok", "instagram"], "commercial_use": True,
            "campaign_use": True, "starts_on": str(date.today() - timedelta(days=1)),
            "expires_on": str(date.today() + timedelta(days=180)), "evidence_ref": "contracts/creator-a-license-2026.pdf",
            "royalty_pct": "20", "recorded_by": "owner"})
        camp = post("/campaigns", json={
            "name": "Creator A clipping campaign", "marketplace": "whop", "creator_id": creator["id"],
            "platforms": ["youtube", "tiktok"], "ai_editing_allowed": True, "disclosure_text": "#ad Paid clip campaign with Creator A",
            "brief": {"min_s": 15, "max_s": 60, "hashtags": ["#CreatorA", "#IRL"]}, "rate_per_1k": "1.50", "fee_pct": "10",
            "per_post_cap": "50", "budget_total": "500", "min_payout": "10"})
        c.patch(f"/api/campaigns/{camp['id']}", json={"status": "enrolled", "terms_checked_on": str(date.today()), "by": "owner"})

        with open(src, "rb") as fh:
            up = post("/sources", data={"creator_id": creator["id"], "right_id": right["id"], "title": "Pier walk stream",
                                        "tags": json.dumps(["irl"]), "transcript": json.dumps(TRANSCRIPT),
                                        "chat_signal": json.dumps(chat_signal())},
                      files={"file": ("stream.mp4", fh, "video/mp4")})
        print(f"Ingested {up['duration_s']:.0f}s of licensed footage")
        drain(force_due=True)

        print("\n=== Candidates ===")
        for cand in c.get("/api/candidates").json():
            why = cand["blocked_reason"] or ""
            print(f"  {cand['state']:14} score={cand['score']} {cand['priority'] or '':7} lane={cand['lane']:8} "
                  f"missing={cand['missing_features']} {why}")
        print("\n=== Open tasks ===")
        for t in c.get("/api/tasks").json():
            print(f"  [{t['kind']}] {t['title']}")

        clips = c.get("/api/clips").json()
        clip = clips[0]
        print(f"\n=== Review queue: '{clip['title']}' ({clip['duration_s']}s, QC passed={clip['qc']['passed']}, "
              f"{clip['qc']['lufs']} LUFS) ===")
        print("  Approving without the required checks ->",
              c.post(f"/api/clips/{clip['id']}/review", json={"reviewer": "editor", "approve": True, "checks": {}}).status_code)
        r = c.post(f"/api/clips/{clip['id']}/review", json={"reviewer": "editor", "approve": True, "review_seconds": 140,
                   "checks": {"context_ok": True, "quote_verified": True, "rights_ok": True}})
        print("  Approving with checks ->", r.status_code)
        drain(force_due=True)

        print("\n=== Publications ===")
        pubs = c.get("/api/publications").json()
        for p in pubs:
            print(f"  {p['state']:15} {p['url'] or ''}")
        for t in c.get("/api/tasks").json():
            if t["kind"] in ("manual_upload", "no_destination"):
                print(f"  task: {t['title']}")
        manual = next(p for p in pubs if p["state"] == "manual_pending")
        c.post(f"/api/publications/{manual['id']}/manual-confirm",
               json={"url": "https://www.tiktok.com/@streamradar/video/7400000000000000000", "by": "editor"})
        drain(force_due=True)

        # Simulate a day passing on YouTube: 40k views, and the snapshot job collecting the 24h bucket.
        with session_scope() as s:
            ytpub = s.scalar(select(Publication).join(Account).where(Account.platform == "youtube"))
            ytpub.published_at = utcnow() - timedelta(hours=25)
            publisher_for("youtube", yt["id"], get_settings()).set_views(ytpub.platform_id, 40000, likes=2600)
            dispatch(s, "analytics.collect_due", {}, key="demo-collect")
        drain()
        tt = next(p for p in c.get("/api/publications").json() if "tiktok" in (p["url"] or ""))
        c.post(f"/api/publications/{tt['id']}/metrics", json={"age_bucket": "24h", "views": 18000, "likes": 900})

        print("\n=== Campaign settlement ===")
        subs = [t for t in c.get("/api/tasks").json() if t["kind"] == "submit_to_campaign"]
        for t in subs:
            print(f"  task: {t['title']}")
        views = {0: 40000, 1: 18000}
        for i, t in enumerate(subs):
            c.patch(f"/api/submissions/{t['ref_id']}", json={"status": "submitted", "by": "editor"})
            c.patch(f"/api/submissions/{t['ref_id']}", json={"status": "approved", "verified_views": views.get(i, 0), "by": "editor"})
        c.post(f"/api/campaigns/{camp['id']}/payouts", json={"amount": "45.00", "received_on": str(date.today()), "reference": "whop-1"})
        rec = post(f"/campaigns/{camp['id']}/reconcile")
        print(f"  expected payable ${rec['expected_payable']}, received ${rec['received']}, outstanding ${rec['outstanding']}")

        print("\n=== Daily report ===")
        rep = c.get("/api/reports/daily").json()
        for k, v in rep["segments"].items():
            print(f"  {k:22} approved={v['approved']} pubs={v['publications']} median_views_24h={v['median_views_24h']}")
        print(f"  tech cost ${rep['tech_cost_usd']} | per approved clip ${rep['tech_cost_per_approved_clip']} | "
              f"budget {rep['budget']['pct']}% of ${rep['budget']['cap_usd']}")

        with session_scope() as s:
            from clipflow.shared.models import RenderedClip

            key = s.get(RenderedClip, clip["id"]).storage_key
        print(f"\nRendered clip: {Path(work) / 'media' / key}")


if __name__ == "__main__":
    main()
