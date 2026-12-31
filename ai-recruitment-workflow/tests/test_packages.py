"""Phase 1 of the SaaS build plan: three agency packages, agent gating, limits, AI budget, sign-up, trial,
onboarding and package changes."""

import re
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from recruitops import plans, providers, scheduler, workforce
from recruitops import queue as q
from recruitops.config import get_settings
from recruitops.db import session_scope
from recruitops.models import AuditEvent, Job, JobStatus, LlmUsage, Task, Tenant, utcnow
from tests.conftest import ADMIN, DESCRIPTION, OWNER, RECRUITER, drain

SIGNUP = {"agency_name": "Harbor Tech Talent", "owner_name": "Dana Lee", "email": "dana@harbor.test",
          "package": "starter", "accept_terms": True, "phone": "+1 (212) 555-0101", "markets": ["New York City"]}


def _agency(api, plan, slug="pkg"):
    return api("POST", "/tenants", ADMIN, json={"name": "Pkg Agency", "slug": slug, "plan": plan, "owner_email": OWNER})["id"]


def test_three_packages_add_agents_and_raise_limits():
    s, g, sc = (plans.describe(n) for n in ("starter", "growth", "scale"))
    assert (len(s["agents"]), len(g["agents"]), len(sc["agents"])) == (6, 11, 15)
    assert set(s["agents"]) < set(g["agents"]) < set(sc["agents"]) == set(workforce.AGENTS)
    assert (s["price_usd"], g["price_usd"], sc["price_usd"]) == (299, 999, 2499)
    assert s["limits"] == {"seats": 2, "open_roles": 5, "clients": 3, "ai_budget_usd": 50}
    assert sc["limits"]["open_roles"] is None and sc["white_label"] and not s["contracts"]
    assert plans.canonical("professional") == "growth" and plans.canonical("enterprise") == "scale"


def test_old_plan_names_are_stored_as_packages(api):
    T = _agency(api, "professional")
    with session_scope() as s:
        assert s.get(Tenant, T).plan == "growth"
    assert api("GET", f"/tenants/{T}/package", OWNER)["title"] == "Growth"


def test_agents_outside_the_package_never_run(api):
    T = _agency(api, "starter")
    with session_scope() as s:
        job = q.enqueue(s, tenant_id=T, type="discovery.scan", bot="discovery", idempotency_key="scan-1").id
    drain()
    with session_scope() as s:
        j = s.get(Job, job)
        assert j.status == JobStatus.dead and j.attempts == 1 and "not in the Starter package" in j.last_error
        assert "included from Growth" in j.last_error
        assert s.scalar(select(AuditEvent).where(AuditEvent.action == "package.blocked", AuditEvent.entity_id == job))
    # The API answers 402 and names the package that includes the feature.
    r = api("GET", f"/tenants/{T}/analytics", OWNER, expect=402)
    assert "Growth" in r["detail"]


def test_scheduler_queues_nothing_for_agents_outside_the_package(api, monkeypatch):
    T = _agency(api, "starter")
    monkeypatch.setattr(scheduler, "due_jobs", lambda *a: [("discovery.scan", "discovery", "d1"),
                                                            ("monitoring.daily", "monitoring", "m1"),
                                                            ("orchestrator.plan_sweep", "orchestrator", "p1")])
    scheduler.tick(get_settings(), None)
    with session_scope() as s:
        types = set(s.scalars(select(Job.type).where(Job.tenant_id == T)))
    assert types == {"monitoring.daily", "orchestrator.plan_sweep"}  # duties every agency needs still run


def test_seat_and_client_limits(api):
    T = _agency(api, "starter")
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": RECRUITER, "role": "recruiter"})
    r = api("PUT", f"/tenants/{T}/members", OWNER, json={"email": "third@agency.test", "role": "viewer"}, expect=402)
    assert "2 staff seats" in r["detail"]
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": RECRUITER, "role": "lead"})  # changing a role is fine
    for i in range(3):
        api("POST", f"/tenants/{T}/employers", RECRUITER, json={"name": f"Client {i}"})
    assert "3 clients" in api("POST", f"/tenants/{T}/employers", RECRUITER, json={"name": "One more"}, expect=402)["detail"]
    used = api("GET", f"/tenants/{T}/package", OWNER)["used"]
    assert used == {"seats": 2, "open_roles": 0, "clients": 3}


def test_ai_budget_comes_from_the_package_with_top_ups(api):
    T = _agency(api, "starter")
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": RECRUITER, "role": "recruiter"})
    E = api("POST", f"/tenants/{T}/employers", RECRUITER, json={"name": "Orbital", "status": "active"})["id"]
    with session_scope() as s:
        s.add(LlmUsage(tenant_id=T, bot="qualification", purpose="test", model="fake", input_tokens=0,
                       output_tokens=0, cost_usd=Decimal("41")))
    api("POST", f"/tenants/{T}/requisitions", RECRUITER, json={"employer_id": E, "title": "Platform Engineer",
                                                               "description": DESCRIPTION, "location": "Remote"})
    drain()
    with session_scope() as s:  # past 80% of $50: the owner gets one task this month
        assert len(list(s.scalars(select(Task).where(Task.tenant_id == T, Task.kind == "ai_budget")))) == 1
        s.add(LlmUsage(tenant_id=T, bot="qualification", purpose="test", model="fake", input_tokens=0,
                       output_tokens=0, cost_usd=Decimal("10")))
    R2 = api("POST", f"/tenants/{T}/requisitions", RECRUITER, json={"employer_id": E, "title": "Data Engineer",
                                                                    "description": DESCRIPTION, "location": "Remote"})["id"]
    from recruitops.worker import run_until_idle

    run_until_idle()
    with session_scope() as s:  # at 100% model work waits; nothing breaks
        j = s.scalar(select(Job).where(Job.type == "requisition.draft_criteria", Job.payload["requisition_id"].as_string() == R2))
        assert j.status == JobStatus.pending and "AI budget" in (j.last_error or "")
    api("POST", f"/tenants/{T}/ai-topups", RECRUITER, json={"usd": "25"}, expect=403)
    out = api("POST", f"/tenants/{T}/ai-topups", OWNER, json={"usd": "25", "note": "busy month"})
    assert out["budget_usd"] == "75.00"
    drain()
    with session_scope() as s:
        j = s.scalar(select(Job).where(Job.type == "requisition.draft_criteria", Job.payload["requisition_id"].as_string() == R2))
        assert j.status == JobStatus.succeeded


def _sign_up(api, key="signup-key-0001", **over):
    return api.c.post("/api/v1/agencies", json={**SIGNUP, **over}, headers={"Idempotency-Key": key})


def test_sign_up_is_idempotent_and_needs_a_key(api):
    assert api.c.post("/api/v1/agencies", json=SIGNUP).status_code == 400
    assert _sign_up(api, accept_terms=False).status_code == 422
    assert _sign_up(api, key="bad-phone-key", phone="12").status_code == 422
    first = _sign_up(api)
    assert first.status_code == 201 and first.json()["status"] == "pending_verification"
    again = _sign_up(api)
    assert again.status_code == 201 and again.json() == first.json()  # same receipt, one agency
    assert _sign_up(api, agency_name="Other Name").status_code == 409
    with session_scope() as s:
        assert len(list(s.scalars(select(Tenant).where(Tenant.name == "Harbor Tech Talent")))) == 1


def test_sign_up_verification_approval_and_trial(api):
    receipt = _sign_up(api).json()["receipt_id"]
    drain()
    mail = providers.mail_for("platform", get_settings())
    msg = next(m for m in mail.sent if m["to"] == "dana@harbor.test")
    link = re.search(r"/api/v1/agencies/verify\?\S+", msg["body"]).group(0)
    assert api.c.get(f"/api/v1/agencies/verify?agency={receipt}&token={'0' * 64}").status_code == 404
    assert api("GET", link)["status"] == "pending_approval"
    api("GET", f"/tenants/{receipt}/package", "dana@harbor.test", expect=404)  # no access before approval
    assert [a["id"] for a in api("GET", "/platform/agencies", ADMIN)] == [receipt]
    api("POST", f"/platform/agencies/{receipt}/approve", OWNER, expect=403)
    out = api("POST", f"/platform/agencies/{receipt}/approve", ADMIN)
    assert out["status"] == "trialing" and out["package"] == "growth"
    pkg = api("GET", f"/tenants/{receipt}/package", "dana@harbor.test")
    assert pkg["test_data_only"] is True and pkg["title"] == "Growth"
    # Trial agencies hold test people only.
    E = api("POST", f"/tenants/{receipt}/employers", "dana@harbor.test", json={"name": "Test Co"})["id"]
    api("POST", f"/tenants/{receipt}/employers/{E}/contacts", "dana@harbor.test",
        json={"name": "Real Person", "email": "person@realcompany.com"}, expect=403)
    api("POST", f"/tenants/{receipt}/employers/{E}/contacts", "dana@harbor.test",
        json={"name": "Test Person", "email": "person@example.com"})


def test_onboarding_and_payment_unlock_live_data(api):
    T = _agency(api, "growth")
    with session_scope() as s:
        t = s.get(Tenant, T)
        t.sandbox, t.subscription_status = True, "trialing"
    form = {"legal_name": "Pkg Agency LLC", "address": "1 Main St, New York, NY 10001", "billing_email": "ap@pkg.test",
            "sender_email": "jobs@pkg.test", "recruiting_types": ["contract", "direct_hire"], "hiring_states": ["ny", "FL"]}
    api("PUT", f"/tenants/{T}/onboarding", OWNER, json={**form, "hiring_states": ["ZZ"]}, expect=422)
    assert api("PUT", f"/tenants/{T}/onboarding", OWNER, json=form) == {"onboarded": True, "test_data_only": True}
    with session_scope() as s:
        s.get(Tenant, T).subscription_status = "active"  # what the Stripe webhook records once paid
    assert api("PUT", f"/tenants/{T}/onboarding", OWNER, json=form)["test_data_only"] is False
    assert api("GET", f"/tenants/{T}/onboarding", OWNER)["profile"]["hiring_states"] == ["FL", "NY"]
    S = _agency(api, "starter", slug="pkg-starter")
    api("PUT", f"/tenants/{S}/onboarding", OWNER, json=form, expect=402)  # contract recruiting starts at Growth


def test_trial_ends_and_downgrades_wait_for_the_month_end(api):
    T = _agency(api, "growth")
    with session_scope() as s:
        t = s.get(Tenant, T)
        t.subscription_status, t.trial_ends_at = "trialing", utcnow() - timedelta(minutes=1)
        q.enqueue(s, tenant_id=T, type="orchestrator.plan_sweep", bot="orchestrator", idempotency_key="sweep-1")
    drain()
    with session_scope() as s:
        assert s.get(Tenant, T).subscription_status == "paused"
    api("GET", f"/tenants/{T}/analytics", OWNER, expect=402)

    P = _agency(api, "growth", slug="pkg-paid")
    with session_scope() as s:
        s.get(Tenant, P).stripe_subscription_id = "sub_paid"
    assert api("POST", f"/tenants/{P}/package/change", OWNER, json={"package": "scale"}) == {"package": "scale", "effective": "now"}
    billing = providers.billing_for(get_settings())
    assert billing.changes[-1] == {"subscription": "sub_paid", "price": "price_scale", "prorate": True,
                                   "metadata": {"tenant_id": P, "plan": "scale"}}
    down = api("POST", f"/tenants/{P}/package/change", OWNER, json={"package": "starter"})
    assert down["package"] == "scale" and down["pending"] == "starter" and billing.changes[-1]["prorate"] is False
    assert api("GET", f"/tenants/{P}/package", OWNER)["pending_change"]["package"] == "starter"
    with session_scope() as s:
        s.get(Tenant, P).pending_plan_at = utcnow() - timedelta(seconds=1)
        q.enqueue(s, tenant_id=P, type="orchestrator.plan_sweep", bot="orchestrator", idempotency_key="sweep-2")
    drain()
    pkg = api("GET", f"/tenants/{P}/package", OWNER)
    assert pkg["title"] == "Starter" and pkg["pending_change"] is None
    api("PUT", f"/tenants/{P}/members", OWNER, json={"email": RECRUITER, "role": "recruiter"})
    api("POST", f"/tenants/{P}/package/change", RECRUITER, json={"package": "growth"}, expect=403)  # owners only


def test_public_package_list(api):
    out = api("GET", "/api/v1/packages")
    assert [p["package"] for p in out["packages"]] == ["starter", "growth", "scale"]
    assert "not confirmed" in out["note"] and out["trial_days"] == 14
