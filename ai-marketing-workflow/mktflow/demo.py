"""``mktflow-demo``: the proposal's recommended first release on this machine, for AI Flooring, with stand-in AI, mail
and billing: lead discovery from an authorized import, qualification, approved content and outreach, replies and
opt-outs, demo booking, a proposal, a sale reported by the product, spend, attribution and the command center.

Contacts are fictional (reserved ``.test`` domains). Figures come from this simulated run: they show the mechanics,
not expected results. Output files go to ./data/demo/.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import sys
from pathlib import Path

OUT = Path("data/demo")
CONTACTS = """email,first_name,last_name,title,company,domain,industry,employees,locations,region,note,note_source,signal,signal_detail,signal_source
dana@oakfloors-example.test,Dana,Reyes,Owner,Oak Floors Co,oakfloors-example.test,flooring,24,3,US,you opened a second showroom in October,company website news page,expansion,second showroom,company website news page
li@tilehouse-example.test,Li,Chen,Sales Manager,Tile House,tilehouse-example.test,flooring retail,40,2,US,,,,,
sam@carpetpro-example.test,Sam,Patel,Estimator,Carpet Pro,carpetpro-example.test,flooring,8,1,US,,,,,
jo@floorworks-example.test,Jo,Kim,General Manager,FloorWorks,floorworks-example.test,flooring,60,4,US,,,running_ads,search ads for flooring installation,ad transparency search
max@homefix-example.test,Max,Green,Office Admin,HomeFix,homefix-example.test,home improvement,15,1,US,,,,,
"""


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    db = OUT / "demo.db"
    db.unlink(missing_ok=True)
    for f in (OUT / "fake").glob("*"):
        f.unlink()
    os.environ.update({"MKTFLOW_DATABASE_URL": f"sqlite:///{db}", "MKTFLOW_DOCUMENT_STORE_PATH": str(OUT / "documents"),
                       "MKTFLOW_FAKE_STATE_DIR": str(OUT / "fake"), "MKTFLOW_PLATFORM_ADMINS": "ops@example.com",
                       "MKTFLOW_AUTH_MODE": "dev", "MKTFLOW_ENVIRONMENT": "development", "MKTFLOW_JOB_BACKOFF_BASE_SECONDS": "0"})
    import logging

    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from mktflow.api import app
    from mktflow.config import get_settings
    from mktflow.db import session_scope
    from mktflow.models import Job, JobStatus, utcnow
    from mktflow.providers import mail_for
    from mktflow.worker import run_until_idle

    get_settings.cache_clear()
    owner, manager, marketer = "owner@flooring.example", "manager@flooring.example", "marketer@flooring.example"

    with TestClient(app) as c:
        logging.getLogger().setLevel(logging.WARNING)

        def call(method, path, who=marketer, **kw):
            headers = kw.pop("headers", None) or ({"X-User-Email": who} if who else {})
            r = c.request(method, path, headers=headers, **kw)
            if r.status_code >= 400:
                raise SystemExit(f"{method} {path}: {r.status_code} {r.text}")
            return r.json() if r.headers.get("content-type", "").startswith("application/json") else r

        def drain():
            for _ in range(40):
                with session_scope() as s:
                    for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                        j.next_run_at = utcnow()
                if run_until_idle() == 0:
                    break
            with session_scope() as s:
                dead = [(j.type, j.last_error) for j in s.scalars(select(Job).where(Job.status == JobStatus.dead))]
            if dead:
                raise SystemExit(f"jobs failed: {dead}")

        def signed(T, secret, path, body):
            raw = json.dumps(body).encode()
            sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
            return call("POST", path, None, content=raw, headers={"X-Signature": f"sha256={sig}", "Content-Type": "application/json"})

        # ---- onboarding
        T = call("POST", "/tenants", "ops@example.com", json={"config": "flooring", "owner_email": owner})["id"]
        call("PUT", f"/tenants/{T}/members", owner, json={"email": manager, "role": "manager"})
        call("PUT", f"/tenants/{T}/members", owner, json={"email": marketer, "role": "marketer"})
        call("PATCH", f"/tenants/{T}", manager, json={"sender": {"from_name": "Riley at AI Flooring", "from_email": "riley@flooring.example",
                                                                   "postal_address": "100 Example Street, Austin, TX 78701"},
                                                        "booking": {"owner": manager, "min_notice_hours": 1}})
        secret = call("POST", f"/tenants/{T}/ingest-key", owner)["secret"]
        call("POST", f"/tenants/{T}/claims", manager, json={"text": "Create a branded flooring proposal from a room photo and measurements",
                                                            "evidence": "Product capability, see the AI Flooring README"})
        call("POST", f"/tenants/{T}/research/notes", json={"kind": "competitor", "title": "Visualizers in the market",
                                                           "body": "Several retail visualizers exist; few connect the design to a quote.",
                                                           "sources": ["AI Flooring overview, section 08"]})
        call("POST", f"/tenants/{T}/research/brief")
        print("onboarded AI Flooring from business-configs/flooring.json (proposed test price $499/mo)")

        # ---- campaign, content, approvals
        C = call("POST", f"/tenants/{T}/campaigns", json={"name": "Multi-location dealers: demo", "code": "flooring-dealers-q1",
                                                          "kind": "b2b_outreach", "channels": ["email"], "offer": "contractor_pro",
                                                          "objective": "Book demos with multi-location flooring dealers",
                                                          "audience": {"bands": ["prioritize", "nurture"]}, "budget_cap": "200"})
        cid = C["id"]
        call("POST", f"/tenants/{T}/campaigns/{cid}/plan")
        for topic in ("Quotes your customers can picture", "Following up on quotes they can picture"):
            call("POST", f"/tenants/{T}/content/draft", json={"kind": "email", "campaign_id": cid, "topic": topic})
        call("POST", f"/tenants/{T}/content/draft", json={"kind": "landing_page", "campaign_id": cid, "slug": "demo",
                                                          "topic": "See the floor before you quote it"})
        drain()
        items = call("GET", f"/tenants/{T}/content", params={"campaign_id": cid})
        for it in items:
            if not it["claims_check"]["ok"]:
                raise SystemExit(f"draft needs claims: {it['claims_check']}")
            call("POST", f"/tenants/{T}/content/{it['id']}/submit")
            call("POST", f"/tenants/{T}/content/{it['id']}/approve", manager, json={"note": "checked"})
        emails = sorted([i for i in items if i["kind"] == "email"], key=lambda x: x["created_at"])
        page = next(i for i in items if i["kind"] == "landing_page")
        call("POST", f"/tenants/{T}/content/{page['id']}/publish", manager)
        seq = call("POST", f"/tenants/{T}/campaigns/{cid}/sequences", json={"name": "Two-touch demo", "daily_limit": 50,
                                                                            "steps": [{"content_id": emails[0]["id"]},
                                                                                      {"content_id": emails[1]["id"], "delay_days": 3}]})
        pending = call("POST", f"/tenants/{T}/sequences/{seq['id']}/submit")
        call("POST", f"/tenants/{T}/approvals/{pending['approval_id']}", manager, json={"approve": True})
        call("POST", f"/tenants/{T}/assets/render", json={"headline": "Quotes your customers can picture", "campaign_id": cid,
                                                         "subline": "Visualizer, takeoff and proposal in one workflow", "label": "Illustrative concept"})

        # ---- lead discovery and qualification
        call("POST", f"/tenants/{T}/contacts/import", data={"source": "dealer list export (authorized), Dec 2026", "basis": "legitimate_interest_b2b",
                                                           "campaign_id": cid},
             files={"file": ("dealers.csv", io.BytesIO(CONTACTS.encode()), "text/csv")})
        drain()
        leads = call("GET", f"/tenants/{T}/leads")
        print("leads: " + ", ".join(f"{ld['account']['name']} {ld['score']:.0f} ({ld['band']})" for ld in leads))

        # ---- launch and outreach
        launch = call("POST", f"/tenants/{T}/campaigns/{cid}/launch")
        call("POST", f"/tenants/{T}/approvals/{launch['approval_id']}", manager, json={"approve": True})
        drain()
        with session_scope() as s:
            from mktflow import queue as q

            q.enqueue(s, tenant_id=T, type="outreach.send_due", bot="email_outreach", idempotency_key="demo-send", payload={})
        drain()
        outbox = [m for m in mail_for(T, get_settings()).sent if m.key.startswith("seq:")]
        (OUT / "sample-outreach.txt").write_text(f"To: {outbox[0].to}\nFrom: {outbox[0].sender}\nSubject: {outbox[0].subject}\n"
                                                 f"Headers: {outbox[0].headers}\n\n{outbox[0].body}\n")
        print(f"outreach: {len(outbox)} first-step emails sent to the prioritize/nurture leads, each with postal address and one-click unsubscribe")

        # ---- replies, opt-out, booking
        first = outbox[0]
        signed(T, secret, f"/hooks/{T}/email", {"type": "reply", "from_email": first.to, "subject": "Re: " + first.subject,
                                               "text": "Sounds good, can we book a demo next week?", "message_id": "demo-reply-1"})
        unsub = next(m for m in outbox if m.to != first.to)
        token = unsub.headers["List-Unsubscribe"].split("t=", 1)[1].rstrip(">")
        c.post(f"/u?t={token}")
        drain()
        slots = call("GET", f"/tenants/{T}/booking/slots")
        c.post("/book/flooring", data={"starts_at": slots[0]["starts_at"], "name": "Dana Reyes", "email": first.to, "company": "Oak Floors Co"})
        drain()
        lead = next(ld for ld in call("GET", f"/tenants/{T}/leads") if ld["contact"] and ld["contact"]["email"] == first.to)
        print(f"reply classified, sequence stopped; {unsub.to} unsubscribed; demo booked {slots[0]['label']} (lead stage {lead['stage']})")

        # ---- proposal, sale, spend, attribution
        call("POST", f"/tenants/{T}/leads/{lead['id']}/proposals", json={"offer": "contractor_pro"})
        drain()
        prop = call("GET", f"/tenants/{T}/leads/{lead['id']}")["proposals"][0]
        call("POST", f"/tenants/{T}/proposals/{prop['id']}/send", manager)
        drain()
        (OUT / f"{prop['number']}.pdf").write_bytes(call("GET", f"/tenants/{T}/proposals/{prop['id']}/pdf").content)
        signed(T, secret, f"/events/{T}", {"type": "subscription.started", "idempotency_key": "demo-sub-1", "amount": "499",
                                           "campaign_code": "flooring-dealers-q1",
                                           "data": {"email": first.to, "subscription_id": "sub_demo_1", "mrr": "499", "plan": "contractor_pro"}})
        call("POST", f"/tenants/{T}/spend", manager, json={"campaign_id": cid, "channel": "email", "day": utcnow().date().isoformat(), "amount": "120"})
        drain()
        k = call("GET", f"/tenants/{T}/analytics/kpis")
        print(f"attributed revenue ${k['attributed_revenue']} on ${k['marketing_expense']} spend; {k['leads']} leads, "
              f"{k['qualified_leads']} qualified, {k['demos_booked']} demo, {k['new_customers']} customer, CAC ${k['cac']}, MRR ${k['mrr']}")
        assets = call("GET", f"/tenants/{T}/assets")
        (OUT / "social-card.png").write_bytes(call("GET", f"/tenants/{T}/assets/{assets[0]['id']}/file").content)
        cc = call("GET", f"/tenants/{T}/command-center")
        print("pipeline: " + ", ".join(f"{p['stage']} {p['count']}" for p in cc["pipeline"] if p["count"]))
        print(f"files: {', '.join(sorted(p.name for p in OUT.iterdir() if p.suffix in ('.png', '.pdf', '.txt')))} in {OUT}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
