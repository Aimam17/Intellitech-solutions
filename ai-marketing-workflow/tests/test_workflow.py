"""The B2B sales engine and the B2C growth engine end to end, through the API and the agents."""

from conftest import MANAGER, MARKETER, approved_email_campaign, dead_jobs, drain, import_contacts, make_business, outbox, run

from mktflow.config import get_settings


def test_b2b_engine_import_score_outreach_reply_book_propose_sell(api, biz):
    T, secret = biz["tenant"], biz["secret"]
    rep = import_contacts(api, T)
    leads = {ld["contact"]["email"]: ld for ld in api("GET", f"/tenants/{T}/leads", MARKETER)}
    assert leads["dana@oak-example.test"]["band"] == "nurture" and leads["sam@carpet-example.test"]["band"] == "low"
    assert any("Timing" in f for f in leads["dana@oak-example.test"]["flags"])  # unknown stays unknown
    assert rep["job_id"]

    C, seq, _ = approved_email_campaign(api, T)
    launch = api("POST", f"/tenants/{T}/campaigns/{C}/launch", MARKETER)
    assert launch["status"] == "pending_approval"
    api("POST", f"/tenants/{T}/approvals/{launch['approval_id']}", MARKETER, json={"approve": True}, expect=403)  # managers approve
    api("POST", f"/tenants/{T}/approvals/{launch['approval_id']}", MANAGER, json={"approve": True})
    drain()
    run("outreach.send_due", "email_outreach", T, "send-1")
    sent = [m for m in outbox() if m.key.startswith("seq:")]
    assert {m.to for m in sent} == {"dana@oak-example.test", "jo@works-example.test"}  # the low-band lead is not in this audience
    dana = next(m for m in sent if m.to.startswith("dana"))
    jo = next(m for m in sent if m.to.startswith("jo"))
    assert "100 Example St" in dana.body and "/u?t=" in dana.body and dana.headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "I noticed you opened a second showroom." in dana.body and "noticed" not in jo.body
    assert dana.sender == "Riley <riley@biz.test>"
    run("outreach.send_due", "email_outreach", T, "send-2")
    assert len([m for m in outbox() if m.key.startswith("seq:")]) == 2  # step two waits for its delay

    api.signed(secret, f"/hooks/{T}/email", {"type": "reply", "from_email": dana.to, "text": "Interested, can we book a demo?",
                                             "message_id": "reply-1"})
    drain()
    lead = next(ld for ld in api("GET", f"/tenants/{T}/leads", MARKETER) if ld["contact"]["email"] == dana.to)
    assert lead["stage"] == "responded"
    slots = api("GET", f"/tenants/{T}/booking/slots", MARKETER)
    r = api.c.post("/book/flooring", data={"starts_at": slots[0]["starts_at"], "name": "Dana Reyes", "email": dana.to})
    assert r.status_code == 200 and "booked" in r.text
    assert api.c.post("/book/flooring", data={"starts_at": slots[0]["starts_at"], "name": "X Y", "email": "x@y.test"}).status_code == 409
    drain()
    assert any(m.key.startswith("meeting:") and m.to == dana.to for m in outbox())

    api("POST", f"/tenants/{T}/leads/{lead['id']}/proposals", MARKETER, json={"offer": "contractor_pro"})
    drain()
    prop = api("GET", f"/tenants/{T}/leads/{lead['id']}", MARKETER)["proposals"][0]
    assert prop["price"] in ("499.00", 499, "499")
    pend = api("POST", f"/tenants/{T}/proposals/{prop['id']}/send", MARKETER)
    assert pend["status"] == "pending_approval"
    api("POST", f"/tenants/{T}/approvals/{pend['approval_id']}", MANAGER, json={"approve": True})
    drain()
    mail = next(m for m in outbox() if m.key == f"proposal:{prop['id']}")
    pdf_link = mail.body.split("Read the full proposal: ")[1].split()[0]
    assert api.c.get(pdf_link.replace(get_settings().public_base_url, "")).content[:4] == b"%PDF"

    api.signed(secret, f"/events/{T}", {"type": "subscription.started", "idempotency_key": "sub-1", "amount": "499",
                                        "data": {"email": dana.to, "subscription_id": "sub_1", "mrr": "499"}})
    dup = api.signed(secret, f"/events/{T}", {"type": "subscription.started", "idempotency_key": "sub-1", "amount": "499",
                                              "data": {"email": dana.to, "subscription_id": "sub_1", "mrr": "499"}})
    assert dup["duplicate"] is True
    api("POST", f"/tenants/{T}/spend", MANAGER, json={"campaign_id": C, "channel": "email", "day": "2026-12-28", "amount": "100"})
    drain()
    k = api("GET", f"/tenants/{T}/analytics/kpis", MARKETER, params={"days": 60})
    assert k["new_customers"] == 1 and k["mrr"] == "499.00" and k["attributed_revenue"] == "499.00"
    ch = {r["channel"]: r for r in k["channels"]}
    assert ch["email"]["revenue"] == "499.00" and ch["email"]["sample"] == "too early to tell"
    assert dead_jobs() == []


def test_b2c_landing_page_requires_consent_for_marketing(api, biz):
    T = make_business(api, "ebooks", owner="owner@books.test")
    api("PUT", f"/tenants/{T}/members", "owner@books.test", json={"email": MARKETER, "role": "marketer"})
    api("PUT", f"/tenants/{T}/members", "owner@books.test", json={"email": MANAGER, "role": "manager"})
    C = api("POST", f"/tenants/{T}/campaigns", MARKETER, json={"name": "Bedtime bundle", "code": "bundle-launch", "kind": "b2c_acquisition",
                                                              "channels": ["pinterest"], "offer": "bundle"})["id"]
    api("POST", f"/tenants/{T}/content/draft", MARKETER, json={"kind": "landing_page", "campaign_id": C, "slug": "bedtime"})
    drain()
    page = api("GET", f"/tenants/{T}/content", MARKETER, params={"kind": "landing_page"})[0]
    api("POST", f"/tenants/{T}/content/{page['id']}/approve", MANAGER, json={})
    assert api.c.get("/l/ebooks/bedtime").status_code == 404  # approved is not yet published
    api("POST", f"/tenants/{T}/content/{page['id']}/publish", MANAGER)
    drain()
    html = api.c.get("/l/ebooks/bedtime?utm_source=pinterest").text
    assert "unsubscribe at any time" in html and "$10.99" in html
    api.c.post("/l/ebooks/bedtime", data={"name": "Pat Lee", "email": "pat@gmail.com", "campaign": "bundle-launch", "source": "pinterest"})
    api.c.post("/l/ebooks/bedtime", data={"name": "Al Roe", "email": "al@gmail.com", "consent": "1", "campaign": "bundle-launch"})
    drain()
    from sqlalchemy import select

    from mktflow.db import session_scope
    from mktflow.models import Contact, Touch

    with session_scope() as s:
        by = {c.email: c for c in s.scalars(select(Contact).where(Contact.tenant_id == T))}
        assert by["pat@gmail.com"].lawful_basis == "request" and by["al@gmail.com"].lawful_basis == "consent"
        assert by["al@gmail.com"].consent["via"] == "/l/ebooks/bedtime"
        assert s.scalar(select(Touch).where(Touch.tenant_id == T, Touch.kind == "form", Touch.campaign_code == "bundle-launch"))


def test_research_strategy_and_creative(api, biz):
    T = biz["tenant"]
    api("POST", f"/tenants/{T}/research/notes", MARKETER, json={"kind": "competitor", "title": "Visualizers", "body": "Retail visualizers abound.",
                                                                "sources": ["overview"]})
    api("POST", f"/tenants/{T}/research/brief", MARKETER)
    C = api("POST", f"/tenants/{T}/campaigns", MARKETER, json={"name": "Ads test", "kind": "ads", "channels": ["google_ads", "linkedin"],
                                                              "budget_cap": "1000"})["id"]
    api("POST", f"/tenants/{T}/campaigns/{C}/plan", MARKETER)
    api("POST", f"/tenants/{T}/assets/render", MARKETER, json={"headline": "Quotes your customers can picture", "campaign_id": C,
                                                              "label": "Illustrative concept"})
    api("POST", f"/tenants/{T}/assets/render", MARKETER, json={"headline": "The best flooring tool, guaranteed"})
    drain()
    notes = api("GET", f"/tenants/{T}/research", MARKETER)
    brief = next(n for n in notes if n["kind"] == "positioning")
    assert brief["verified"] is False and "overview" in brief["sources"]
    plan = api("GET", f"/tenants/{T}/campaigns/{C}", MARKETER)["plan"]
    assert set(plan["budget_split"]) == {"google_ads", "linkedin"} and float(plan["budget_split"]["google_ads"]) <= 600
    assets = api("GET", f"/tenants/{T}/assets", MARKETER)
    assert len(assets) == 1 and assets[0]["origin"] == "generated" and assets[0]["provenance"]["template"]
    assert dead_jobs() and dead_jobs()[0][0] == "creative.render"  # the superlative headline was refused


def test_spend_cap_pauses_campaign_and_business(api, biz):
    T = biz["tenant"]
    import_contacts(api, T)
    C, _, _ = approved_email_campaign(api, T, budget="150")
    launch = api("POST", f"/tenants/{T}/campaigns/{C}/launch", MANAGER)
    assert launch["status"] == "approved"
    drain()
    api("POST", f"/tenants/{T}/spend", MANAGER, json={"campaign_id": C, "channel": "email", "day": "2026-12-28", "amount": "150"})
    drain()
    c = api("GET", f"/tenants/{T}/campaigns/{C}", MARKETER)
    assert c["status"] == "paused" and "cap" in c["paused_reason"]
    api("POST", f"/tenants/{T}/spend", MANAGER, json={"channel": "google_ads", "day": "2026-12-28", "amount": "1400"})
    drain()
    assert api("GET", f"/tenants/{T}", MARKETER)["paused"] is True
    run("outreach.send_due", "email_outreach", T, "send-paused")
    assert not [m for m in outbox() if m.key.startswith("seq:")]


def test_seo_import_and_brief(api, biz):
    import io

    T = biz["tenant"]
    csv = "keyword,volume,difficulty,intent,url,position\nflooring estimate software,320,35,commercial,https://flooring.example/estimate,14\n"
    api("POST", f"/tenants/{T}/keywords/import", MARKETER, files={"file": ("k.csv", io.BytesIO(csv.encode()), "text/csv")})
    drain()
    kw = api("GET", f"/tenants/{T}/keywords", MARKETER)[0]
    assert kw["volume"] == 320 and kw["position"] == 14
    api("POST", f"/tenants/{T}/keywords/{kw['id']}/brief", MARKETER)
    drain()
    assert api("GET", f"/tenants/{T}/content", MARKETER, params={"kind": "seo_brief"})
