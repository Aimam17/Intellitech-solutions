"""Non-negotiable controls: tenant isolation, roles, four eyes, approvals, claims, compliance review, sensitive
audiences, suppression and opt-outs, signed events, forged jobs, budget authority, the pause switch, privacy."""

from conftest import (
    ADMIN,
    MANAGER,
    MARKETER,
    OTHER,
    OWNER,
    REVIEWER,
    VIEWER,
    Api,
    approved_email_campaign,
    dead_jobs,
    drain,
    import_contacts,
    make_business,
    outbox,
    run,
)
from sqlalchemy import select

from mktflow.db import session_scope
from mktflow.models import Contact, Job, Suppression, utcnow


def test_businesses_are_isolated(api, biz):
    T = biz["tenant"]
    R = make_business(api, "devsecops", OTHER)
    import_contacts(api, T)
    lead = api("GET", f"/tenants/{T}/leads", MARKETER)[0]
    api("GET", f"/tenants/{T}/leads", OTHER, expect=404)
    api("GET", f"/tenants/{R}/leads/{lead['id']}", OTHER, expect=404)
    assert api("GET", f"/tenants/{R}/leads", OTHER) == []
    me = api("GET", "/me", OTHER)
    assert [b["slug"] for b in me["businesses"]] == ["devsecops"]
    port = api("GET", "/portfolio", OTHER)
    assert [b["business"] for b in port["businesses"]] == ["AI DevSecOps"]


def test_roles_and_four_eyes(api, biz):
    T = biz["tenant"]
    api("POST", f"/tenants/{T}/campaigns", VIEWER, json={"name": "x y", "kind": "content"}, expect=403)
    api("POST", f"/tenants/{T}/claims", MARKETER, json={"text": "We are great", "evidence": "trust me"}, expect=403)
    api("PUT", f"/tenants/{T}/members", MANAGER, json={"email": "x@biz.test", "role": "owner"}, expect=403)
    api("PUT", f"/tenants/{T}/members", MANAGER, json={"email": "x@biz.test", "role": "marketer", "compliance_reviewer": True}, expect=403)
    api("GET", f"/tenants/{T}/audit", MANAGER, expect=403)
    api("POST", "/tenants", OWNER, json={"config": "education", "owner_email": "a@b.test"}, expect=403)
    # a manager cannot approve a request they filed themselves
    item = api("POST", f"/tenants/{T}/content", MARKETER, json={"kind": "landing_page", "title": "Demo", "body": "See it.",
                                                               "data": {"slug": "demo"}})
    api("POST", f"/tenants/{T}/content/{item['id']}/approve", MANAGER, json={})
    pend = api("POST", f"/tenants/{T}/content/{item['id']}/publish", MARKETER)
    assert pend["status"] == "pending_approval"
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": MARKETER, "role": "manager"})
    api("POST", f"/tenants/{T}/approvals/{pend['approval_id']}", MARKETER, json={"approve": True}, expect=403)
    api("POST", f"/tenants/{T}/approvals/{pend['approval_id']}", MANAGER, json={"approve": True})


def test_unapproved_claims_block_approval(api, biz):
    T = biz["tenant"]
    item = api("POST", f"/tenants/{T}/content", MARKETER, json={"kind": "social_post", "title": "Big news",
                                                               "body": "The #1 flooring tool. Contractors save 10 hours a week."})
    assert item["claims_check"]["ok"] is False
    api("POST", f"/tenants/{T}/content/{item['id']}/submit", MARKETER, expect=409)
    api("POST", f"/tenants/{T}/content/{item['id']}/approve", MANAGER, json={}, expect=409)
    api("POST", f"/tenants/{T}/claims", MANAGER, json={"kind": "testimonial", "text": "Oak Floors loves it", "evidence": "email"}, expect=422)


def test_regulated_business_needs_compliance_review(api):
    T = make_business(api, "pristine")
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": MANAGER, "role": "manager"})
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": REVIEWER, "role": "viewer", "compliance_reviewer": True})
    item = api("POST", f"/tenants/{T}/content", MANAGER, json={"kind": "article", "title": "Habits",
                                                              "body": "Small daily habits are easier to keep when you track them."})
    assert item["claims_check"]["ok"]
    api("POST", f"/tenants/{T}/content/{item['id']}/approve", MANAGER, json={}, expect=409)
    api("POST", f"/tenants/{T}/content/{item['id']}/compliance", MANAGER, json={}, expect=403)
    api("POST", f"/tenants/{T}/content/{item['id']}/compliance", REVIEWER, json={"note": "ok under policy"})
    assert api("POST", f"/tenants/{T}/content/{item['id']}/approve", MANAGER, json={})["status"] == "approved"
    bad = api("POST", f"/tenants/{T}/content", MANAGER, json={"kind": "ad", "title": "x", "body": "Our app helps reverse diabetes."})
    assert not bad["claims_check"]["ok"]
    api("PATCH", f"/tenants/{T}", MANAGER, json={"compliance": {"regulated": False}}, expect=403)


def test_sensitive_audiences_are_refused(api, biz):
    T = biz["tenant"]
    import_contacts(api, T, source="patient list from partner clinic", expect=422)
    api("POST", f"/tenants/{T}/campaigns", MARKETER, json={"name": "x y", "kind": "content", "audience": {"source": "students"}}, expect=422)
    r = api.signed(biz["secret"], f"/events/{T}", {"type": "lead.created", "idempotency_key": "evt-1", "data": {"email": "a@b.test", "diagnosis": "x"}},
                   expect=422)
    assert "health" in r["detail"]


def test_consent_and_work_address_rules(api, biz):
    T = biz["tenant"]
    import_contacts(api, T, csv="email,first_name\nme@gmail.com,Me\nok@biz-example.test,Ok\n")
    with session_scope() as s:
        emails = {c.email for c in s.scalars(select(Contact).where(Contact.tenant_id == T))}
    assert emails == {"ok@biz-example.test"}  # B2B legitimate interest needs a work address
    import_contacts(api, T, csv="email\nfan@gmail.com\n", basis="consent", expect=422)  # consent needs its wording


def test_suppression_and_one_click_unsubscribe(api, biz):
    T = biz["tenant"]
    api("POST", f"/tenants/{T}/suppressions", MARKETER, json={"value": "works-example.test", "reason": "do_not_contact"})
    import_contacts(api, T)
    with session_scope() as s:
        assert s.scalar(select(Contact).where(Contact.email == "jo@works-example.test")) is None  # suppressed domain skipped
    C, _, _ = approved_email_campaign(api, T)
    api("POST", f"/tenants/{T}/campaigns/{C}/launch", MANAGER)
    drain()
    run("outreach.send_due", "email_outreach", T, "s1")
    sent = [m for m in outbox() if m.key.startswith("seq:")]
    assert [m.to for m in sent] == ["dana@oak-example.test"]
    url = sent[0].headers["List-Unsubscribe"].strip("<>")
    path = url.split("8000", 1)[1]
    assert "Unsubscribe" in api.c.get(path).text
    assert api.c.post(path).status_code == 200
    with session_scope() as s:
        assert s.scalar(select(Suppression).where(Suppression.value == "dana@oak-example.test")).reason == "opt_out"
        assert s.scalar(select(Contact).where(Contact.email == "dana@oak-example.test")).status == "opted_out"
    assert api.c.get("/u?t=forged.token").status_code == 401
    sup = api("GET", f"/tenants/{T}/suppressions", MARKETER)
    api("DELETE", f"/tenants/{T}/suppressions/{sup[0]['id']}", MANAGER, json={"reason": "asked"}, expect=403)


def test_reply_opt_out_suppresses(api, biz):
    T = biz["tenant"]
    import_contacts(api, T)
    C, _, _ = approved_email_campaign(api, T)
    api("POST", f"/tenants/{T}/campaigns/{C}/launch", MANAGER)
    drain()
    run("outreach.send_due", "email_outreach", T, "s1")
    api.signed(biz["secret"], f"/hooks/{T}/email", {"type": "reply", "from_email": "jo@works-example.test",
                                                    "text": "Please remove me from your list", "message_id": "m-1"})
    api.signed(biz["secret"], f"/hooks/{T}/email", {"type": "bounce", "from_email": "dana@oak-example.test", "message_id": "b-1"})
    drain()
    with session_scope() as s:
        values = {x.value: x.reason for x in s.scalars(select(Suppression).where(Suppression.tenant_id == T))}
    assert values == {"jo@works-example.test": "opt_out", "dana@oak-example.test": "bounce"}


def test_signed_endpoints(api, biz):
    T = biz["tenant"]
    api.signed("mk_wrong", f"/events/{T}", {"type": "lead.created", "idempotency_key": "evt-x1"}, expect=401)
    api("POST", f"/events/{T}", json={"type": "lead.created", "idempotency_key": "evt-x1"}, expect=401)
    api.signed(biz["secret"], f"/events/{T}", {"type": "made.up", "idempotency_key": "evt-x1"}, expect=422)
    new = api("POST", f"/tenants/{T}/ingest-key", OWNER)["secret"]
    api.signed(biz["secret"], f"/events/{T}", {"type": "lead.created", "idempotency_key": "evt-x2"}, expect=401)  # old secret rotated out
    api.signed(new, f"/events/{T}", {"type": "lead.created", "idempotency_key": "evt-x2"}, expect=202)


def test_forged_launch_job_does_nothing(api, biz):
    T = biz["tenant"]
    C = api("POST", f"/tenants/{T}/campaigns", MARKETER, json={"name": "Sneaky", "kind": "content", "channels": ["email"]})["id"]
    with session_scope() as s:
        s.add(Job(tenant_id=T, type="campaign.launch", bot="master", payload={"campaign_id": C}, campaign_id=C,
                  idempotency_key="forged", next_run_at=utcnow()))
    drain()
    assert ("campaign.launch", ) == tuple(x[0] for x in dead_jobs())[:1]
    assert api("GET", f"/tenants/{T}/campaigns/{C}", MARKETER)["status"] == "draft"


def test_launch_prerequisites(api, biz):
    T = biz["tenant"]
    C = api("POST", f"/tenants/{T}/campaigns", MARKETER, json={"name": "Empty", "kind": "b2b_outreach", "channels": ["email"]})["id"]
    r = api("POST", f"/tenants/{T}/campaigns/{C}/launch", MANAGER, expect=409)
    assert "no content yet" in r["detail"]["cannot_launch"]
    api("POST", f"/tenants/{T}/campaigns", MARKETER, json={"name": "Huge", "kind": "ads", "channels": ["google_ads"], "budget_cap": "99999"},
        expect=422)
    api("POST", f"/tenants/{T}/campaigns", MARKETER, json={"name": "Tiktok", "kind": "ads", "channels": ["tiktok"]}, expect=422)


def test_budget_raise_needs_owner_and_pause_switch(api, biz):
    T = biz["tenant"]
    api("PATCH", f"/tenants/{T}", MANAGER, json={"budgets": {"monthly_total": 3000, "channels": {}}}, expect=403)
    api("PATCH", f"/tenants/{T}", MANAGER, json={"budgets": {"monthly_total": 1000, "channels": {"email": 200}}})  # lowering is fine
    api("PATCH", f"/tenants/{T}", OWNER, json={"budgets": {"monthly_total": 3000, "channels": {}}})
    import_contacts(api, T)
    C, _, _ = approved_email_campaign(api, T)
    api("POST", f"/tenants/{T}/campaigns/{C}/launch", MANAGER)
    drain()
    api("POST", f"/tenants/{T}/pause", MARKETER, json={"reason": "deliverability check"})
    run("outreach.send_due", "email_outreach", T, "s1")
    assert not [m for m in outbox() if m.key.startswith("seq:")]
    assert api("GET", f"/tenants/{T}/campaigns/{C}", MARKETER)["status"] == "paused"
    api("POST", f"/tenants/{T}/resume", MARKETER, expect=403)
    api("POST", f"/tenants/{T}/resume", MANAGER)


def test_contact_export_and_erasure(api, biz):
    T = biz["tenant"]
    import_contacts(api, T)
    lead = next(ld for ld in api("GET", f"/tenants/{T}/leads", MARKETER) if ld["contact"]["email"] == "dana@oak-example.test")
    cid = lead["contact"]["id"]
    data = api("GET", f"/tenants/{T}/contacts/{cid}/export", MANAGER)
    assert data["contact"]["email"] == "dana@oak-example.test"
    api("DELETE", f"/tenants/{T}/contacts/{cid}", MARKETER, json={"reason": "request"}, expect=403)
    api("DELETE", f"/tenants/{T}/contacts/{cid}", MANAGER, json={"reason": "erasure request"})
    with session_scope() as s:
        c = s.get(Contact, cid)
        assert c.email is None and c.first_name is None and c.status == "deleted"
        assert s.scalar(select(Suppression).where(Suppression.value == "dana@oak-example.test"))  # never re-imported
    import_contacts(api, T)
    with session_scope() as s:
        assert s.scalar(select(Contact).where(Contact.email == "dana@oak-example.test")) is None


def test_management_requires_admin_and_token(api):
    from mktflow.management import app

    m = Api(app)
    m("GET", "/manage/tenants", ADMIN, expect=403)
    m("GET", "/manage/tenants", OWNER, headers={"X-Management-Token": "test-management-token-0123456789abcdef"}, expect=403)
    assert isinstance(m("GET", "/manage/tenants", ADMIN, headers={"X-Management-Token": "test-management-token-0123456789abcdef"}), list)


