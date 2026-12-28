"""Workforce, scheduling, retention, analytics guardrails, pages, billing webhook, readiness."""

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from conftest import MANAGER, MARKETER, OWNER, drain, import_contacts, make_business, run
from sqlalchemy import select

from mktflow import workforce
from mktflow.agents.base import REGISTRY
from mktflow.config import get_settings
from mktflow.db import session_scope
from mktflow.models import Contact, Event, Recommendation
from mktflow.scheduler import due_jobs, tick
from mktflow.services import analytics


def test_thirteen_agents_and_every_job_has_one():
    assert len(workforce.AGENTS) == 13 and "master" in workforce.AGENTS
    assert {spec.agent for spec in REGISTRY.values()} <= set(workforce.AGENTS)
    for t in ("campaign.launch", "research.brief", "leads.import", "strategy.plan", "content.draft", "creative.render", "seo.brief",
              "social.publish_due", "spend.guard", "outreach.send_due", "lead.score", "proposal.send", "analytics.daily"):
        assert t in REGISTRY


def test_schedule():
    s = get_settings()
    now = datetime(2027, 1, 4, 6, 40, tzinfo=ZoneInfo(s.timezone))
    jobs = {j[0] for j in due_jobs(now, s)}
    assert {"spend.guard", "outreach.send_due", "social.publish_due", "sales.followups", "analytics.daily", "monitoring.daily",
            "privacy.retention"} <= jobs
    paused = {j[0] for j in due_jobs(now, s, paused=True)}
    assert "outreach.send_due" not in paused and "spend.guard" in paused  # pausing never stops the spend guard
    keys = [j[2] for j in due_jobs(now, s)]
    assert keys == [j[2] for j in due_jobs(now + timedelta(minutes=3), s)]


def test_tick_is_idempotent(api, biz):
    tick(get_settings())
    tick(get_settings())
    drain()


def test_retention_deletes_stale_non_customers(api, biz):
    T = biz["tenant"]
    import_contacts(api, T)
    with session_scope() as s:
        for c in s.scalars(select(Contact).where(Contact.tenant_id == T)):
            c.created_at = c.last_activity_at = datetime(2020, 1, 1)
    run("privacy.retention", "master", T, "ret-1")
    with session_scope() as s:
        assert {c.status for c in s.scalars(select(Contact).where(Contact.tenant_id == T))} == {"deleted"}


def test_recommendations_wait_for_enough_data(api, biz):
    T = biz["tenant"]
    run("analytics.daily", "analytics", T, "an-1")
    with session_scope() as s:
        recs = list(s.scalars(select(Recommendation).where(Recommendation.tenant_id == T)))
    assert [r.kind for r in recs] == ["too_early"]
    rep = {"model": "last_touch", "channels": [
        {"channel": "email", "leads": 200, "customers": 12, "revenue_per_spend": 12.0, "qualified_rate": 0.4, "sample": "ok"},
        {"channel": "meta_ads", "leads": 150, "customers": 6, "revenue_per_spend": 2.5, "qualified_rate": 0.1, "sample": "ok"}]}
    out = analytics.recommendations(rep)
    assert out[0]["kind"] == "budget" and "needs approval" in out[0]["body"] and any(r["kind"] == "test" for r in out)


def test_attribution_window(api, biz):
    T = biz["tenant"]
    api("POST", f"/tenants/{T}/campaigns", MARKETER, json={"name": "LinkedIn", "code": "li-test", "kind": "content", "channels": ["linkedin"]})
    from mktflow.models import Touch, utcnow

    with session_scope() as s:
        c = Contact(tenant_id=T, email="buyer@shop-example.test", source="t", lawful_basis="consent", evidence=[])
        s.add(c)
        s.flush()
        s.add(Touch(tenant_id=T, contact_id=c.id, campaign_code="li-test", channel="linkedin", kind="visit", occurred_at=utcnow() - timedelta(days=5)))
        s.add(Event(tenant_id=T, type="sale.completed", idempotency_key="s1", occurred_at=utcnow(), contact_id=c.id, amount=100))
        s.add(Event(tenant_id=T, type="sale.completed", idempotency_key="s2", occurred_at=utcnow() - timedelta(days=1), amount=50))
    end = utcnow() + timedelta(minutes=1)
    with session_scope() as s:
        rows = analytics.attribute(s, T, end - timedelta(days=30), end)
    by = {str(r["amount"]): r for r in rows}
    assert by["100.00"]["channel"] == "linkedin" and by["50.00"]["channel"] == "unattributed"


def test_stripe_checkout_becomes_a_sale(api, biz, monkeypatch):
    monkeypatch.setenv("MKTFLOW_STRIPE_WEBHOOK_SECRET", "whsec_test")
    get_settings.cache_clear()
    T = biz["tenant"]
    event = {"id": "evt_1", "type": "checkout.session.completed",
             "data": {"object": {"id": "cs_1", "mode": "subscription", "amount_total": 49900, "subscription": "sub_9",
                                 "customer_details": {"email": "new@buyer-example.test"}, "metadata": {"tenant_id": T}}}}
    body = json.dumps(event).encode()
    ts = str(int(time.time()))
    sig = hmac.new(b"whsec_test", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    api("POST", "/billing/webhook", content=body, headers={"stripe-signature": f"t={ts},v1={sig}"})
    assert api("POST", "/billing/webhook", content=body, headers={"stripe-signature": f"t={ts},v1={sig}"})["duplicate"]
    api("POST", "/billing/webhook", content=body, headers={"stripe-signature": f"t={ts},v1=bad"}, expect=400)
    drain()
    k = api("GET", f"/tenants/{T}/analytics/kpis", MARKETER)
    assert k["mrr"] == "499.00"


def test_all_business_configs_load():
    from mktflow.services import business

    names = sorted(p.stem for p in business.config_dir().glob("*.json"))
    assert names == ["accounting", "clipping", "devsecops", "ebooks", "education", "flooring", "pristine", "recruitment"]
    for n in names:
        cfg = business.load_config(n)
        assert business.validate(cfg["profile"], cfg["budgets"], cfg["sender"], cfg["compliance"]) == []
        for o in cfg["profile"]["offers"]:
            assert "not confirmed" in o["note"]
    assert business.load_config("pristine")["compliance"]["regulated"] is True


def test_pages_and_health(api):
    for path in ("/", "/portal", "/studio", "/sales"):
        r = api("GET", path)
        assert "<html" in r.text and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "function api" in api("GET", "/static/common.js").text
    assert api("GET", "/health")["ok"] and api("GET", "/ready")["ready"]
    assert api("GET", "/economics/arr", OWNER)[0]["arr"] == "119880.00"


def test_onboarding_checklist(api):
    T = make_business(api, "accounting")
    b = api("GET", f"/tenants/{T}", OWNER)
    missing = {c["item"] for c in b["checklist"] if not c["done"]}
    assert {"offers with prices", "verified sender and postal address", "budgets"} <= missing
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": MANAGER, "role": "manager"})
    api("PATCH", f"/tenants/{T}", MANAGER, json={"profile": {**b["profile"], "channels_enabled": ["fax"]}}, expect=422)
