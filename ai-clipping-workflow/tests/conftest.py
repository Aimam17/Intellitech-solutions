import json
import os
import subprocess
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import clipflow.bots  # noqa: F401  (registers job handlers)
from clipflow.shared.config import get_settings
from clipflow.shared.database import init_db

TRANSCRIPT = [
    {"start": 0, "end": 6, "text": "okay chat we're walking down to the pier right now"},
    {"start": 6, "end": 12, "text": "this guy says he can do a backflip off the railing"},
    {"start": 12, "end": 17, "text": "no way he actually did it [laughter]"},
    {"start": 17, "end": 23, "text": "bro what was that, are you serious, that was clean"},
    {"start": 23, "end": 30, "text": "okay let's keep walking"},
]
CHAT = [{"t": t, "messages": 400 if 12 <= t <= 17 else 40 + (t % 3), "clips": 3 if t == 14 else 0} for t in range(0, 30, 2)]


@pytest.fixture(scope="session")
def source_video(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("media") / "src.mp4")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc2=size=1280x720:rate=30:duration=30", "-f", "lavfi",
                    "-i", "sine=frequency=330:duration=30,volume='if(between(t,12,17),1.0,0.04)':eval=frame",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", path], check=True)
    return path


PG_URL = os.environ.get("CLIPFLOW_TEST_DATABASE_URL")  # run the suite on PostgreSQL when set (CI does)


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    url = PG_URL or f"sqlite:///{tmp_path}/t.db"
    monkeypatch.setenv("CLIPFLOW_DATABASE_URL", url)
    monkeypatch.setenv("CLIPFLOW_STORAGE_PATH", str(tmp_path / "media"))
    monkeypatch.setenv("CLIPFLOW_QUEUE_MODE", "inline")
    monkeypatch.setenv("CLIPFLOW_RETRY_BASE_SECONDS", "0")
    monkeypatch.setenv("CLIPFLOW_TWITCH_EVENTSUB_SECRET", "test-secret")
    get_settings.cache_clear()
    if PG_URL:
        from clipflow.shared.database import Base, get_engine

        engine = get_engine(url)
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
    else:
        init_db(url)
    yield
    get_settings.cache_clear()


@pytest.fixture
def client():
    from clipflow.api import app

    with TestClient(app) as c:
        yield c


def setup_world(c, *, brand_tags=("irl",), creator_tags=("irl",), clearances=(), campaign=True, platforms=None):
    post = lambda p, **kw: c.post("/api" + p, **kw)  # noqa: E731
    brand = post("/brands", json={"name": "StreamRadar", "slug": "streamradar", "tags": list(brand_tags), "active": True}).json()
    yt = post("/accounts", json={"brand_id": brand["id"], "platform": "youtube", "handle": "sr", "publish_mode": "api",
                                 "authorized": True}).json()
    tt = post("/accounts", json={"brand_id": brand["id"], "platform": "tiktok", "handle": "sr", "authorized": True}).json()
    ig = post("/accounts", json={"brand_id": brand["id"], "platform": "instagram", "handle": "sr"}).json()
    creator = post("/creators", json={"name": "Creator A", "tags": list(creator_tags), "twitch_user_id": "1001"}).json()
    right = post("/rights", json={
        "creator_id": creator["id"], "platforms": platforms or ["youtube", "tiktok", "instagram"], "commercial_use": True,
        "campaign_use": True, "third_party_clearances": list(clearances), "starts_on": str(date.today() - timedelta(days=1)),
        "expires_on": str(date.today() + timedelta(days=90)), "evidence_ref": "contracts/a.pdf", "recorded_by": "owner"}).json()
    camp = None
    if campaign:
        camp = post("/campaigns", json={"name": "A campaign", "marketplace": "whop", "creator_id": creator["id"],
                                        "platforms": ["youtube", "tiktok"], "ai_editing_allowed": True,
                                        "disclosure_text": "#ad Paid clip campaign", "brief": {"min_s": 10, "max_s": 60},
                                        "rate_per_1k": "1.50", "fee_pct": "10", "per_post_cap": "50",
                                        "budget_total": "500"}).json()
        c.patch(f"/api/campaigns/{camp['id']}", json={"status": "enrolled", "terms_checked_on": str(date.today()), "by": "o"})
    return {"brand": brand, "yt": yt, "tt": tt, "ig": ig, "creator": creator, "right": right, "campaign": camp}


def ingest(c, w, path, tags=("irl",)):
    with open(path, "rb") as fh:
        r = c.post("/api/sources", data={"creator_id": w["creator"]["id"], "right_id": w["right"]["id"],
                                         "tags": json.dumps(list(tags)), "transcript": json.dumps(TRANSCRIPT),
                                         "chat_signal": json.dumps(CHAT)}, files={"file": ("s.mp4", fh, "video/mp4")})
    return r


APPROVE = {"reviewer": "editor", "approve": True, "checks": {"context_ok": True, "quote_verified": True, "rights_ok": True}}
