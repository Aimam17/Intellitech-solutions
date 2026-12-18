import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from clipflow.integrations import twitch
from clipflow.shared import budget
from clipflow.shared.database import session_scope
from clipflow.shared.models import JobExecution, SignalSnapshot, SystemFlag
from clipflow.shared.queue import REGISTRY, Spec, dispatch, drain, run_job


def test_idempotent_dispatch():
    with session_scope() as s:
        a = dispatch(s, "master.budget_check", {}, key="k1")
        b = dispatch(s, "master.budget_check", {}, key="k1")
        assert a.id == b.id


def test_retry_then_dead_letter():
    calls = []

    def boom(ctx):
        calls.append(1)
        raise ConnectionError("upstream timeout")

    REGISTRY["test.boom"] = Spec("test.boom", "test", boom, True, 60)
    try:
        with session_scope() as s:
            dispatch(s, "test.boom", {}, key="boom")
        drain(force_due=True)
        with session_scope() as s:
            j = s.scalar(select(JobExecution).where(JobExecution.idempotency_key == "boom"))
            assert j.status == "dead" and j.attempts == 5 and "upstream timeout" in j.last_error
        assert len(calls) == 5
    finally:
        REGISTRY.pop("test.boom")


def test_budget_alerts_and_pause_hold_nonessential_jobs():
    with session_scope() as s:
        budget.record_cost(s, "gpu", Decimal("160"))
        s.flush()
        st = budget.enforce(s)
        assert st["alert_level"] == 50 and not st["nonessential_paused"]
        budget.record_cost(s, "ai_api", Decimal("150"))
        s.flush()
        st = budget.enforce(s)
        assert st["alert_level"] == 100 and st["nonessential_paused"]
        dispatch(s, "analytics.daily_report", {}, key="report")  # nonessential
        dispatch(s, "master.budget_check", {}, key="essential")
    run_job()
    run_job()
    with session_scope() as s:
        rep = s.scalar(select(JobExecution).where(JobExecution.idempotency_key == "report"))
        ess = s.scalar(select(JobExecution).where(JobExecution.idempotency_key == "essential"))
        assert rep.status == "pending" and "budget" in rep.last_error
        assert ess.status == "succeeded"
        assert s.get(SystemFlag, "budget_pause").enabled


def _eventsub(c, body: dict, msg_id="m1", mtype="notification", ts=None, secret="test-secret"):
    raw = json.dumps(body).encode()
    ts = ts or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f123Z")
    return c.post("/webhooks/twitch", content=raw, headers={
        "Twitch-Eventsub-Message-Id": msg_id, "Twitch-Eventsub-Message-Timestamp": ts,
        "Twitch-Eventsub-Message-Signature": twitch.sign_eventsub(secret, msg_id, ts, raw),
        "Twitch-Eventsub-Message-Type": mtype})


def test_twitch_eventsub(client):
    client.post("/api/creators", json={"name": "A", "twitch_user_id": "1001"})
    r = _eventsub(client, {"challenge": "abc", "subscription": {"type": "channel.chat.message"}}, mtype="webhook_callback_verification")
    assert r.status_code == 200 and r.text == "abc"
    msg = {"subscription": {"type": "channel.chat.message"}, "event": {"broadcaster_user_id": "1001", "message": {"text": "W"}}}
    for i in range(3):
        _eventsub(client, msg, msg_id=f"chat-{i}")
    assert _eventsub(client, msg, msg_id="chat-0").text == "duplicate"
    with session_scope() as s:
        snaps = s.scalars(select(SignalSnapshot)).all()
        assert sum(x.value for x in snaps) == 3 and all("text" not in x.detail for x in snaps)
    assert _eventsub(client, msg, msg_id="bad", secret="wrong").status_code == 403
    old = (datetime.now(UTC) - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert _eventsub(client, msg, msg_id="old", ts=old).status_code == 403


def test_api_key_and_tiktok_api_mode_refused(client, monkeypatch):
    from clipflow.shared.config import get_settings

    b = client.post("/api/brands", json={"name": "X", "slug": "xx", "tags": ["irl"]}).json()
    r = client.post("/api/accounts", json={"brand_id": b["id"], "platform": "tiktok", "handle": "x", "publish_mode": "api"})
    assert r.status_code == 400
    monkeypatch.setenv("CLIPFLOW_API_KEY", "k")
    get_settings.cache_clear()
    assert client.get("/api/brands").status_code == 401
    assert client.get("/api/brands", headers={"X-API-Key": "k"}).status_code == 200
    assert client.get("/health").status_code == 200
