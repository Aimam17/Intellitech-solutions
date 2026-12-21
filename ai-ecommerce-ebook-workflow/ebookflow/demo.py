"""End-to-end walkthrough with stand-in providers. Every step goes through the real HTTP API and the worker:

trend import → scored ideas → character bible → editor approves idea → original manuscript → editor approves →
illustrations → EPUB/PDF/print → narrated video + promo → QA → editor final sign-off → KDP package + Shopify draft
→ publisher approves → order webhook → download + print-on-demand → KDP royalties → reconciliation → weekly
report → ad campaign within caps → reorder point → refund.

    EBOOKFLOW_DATABASE_URL=sqlite:///demo.db ebookflow-demo
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import sys
import time

ADMIN, OWNER, PRODUCER, EDITOR, PUBLISHER = ("admin@platform.test", "owner@studio.test", "producer@studio.test",
                                             "editor@studio.test", "publisher@studio.test")
WEBHOOK_SECRET = "demo-webhook-secret"  # stand-in value for the demo only

TRENDS = """Category: All categories

Week,bedtime animals: (United States),dinosaur adventures: (United States),ocean animals: (United States),paw patrol: (United States)
2026-10-04,61,48,30,90
2026-10-11,63,50,31,92
2026-10-18,66,49,29,91
2026-10-25,70,52,30,95
2026-11-01,78,55,32,96
2026-11-08,83,54,31,97
2026-11-15,88,56,33,99
2026-11-22,92,58,32,100
"""
SIGNALS = """topic,metric,value,period
bedtime animals,competition,25,2026-11
bedtime animals,season,70,2026-12
bedtime animals,profitability,80,2026-11
dinosaur adventures,competition,55,2026-11
ocean animals,competition,40,2026-11
"""


def step(n: int, text: str) -> None:
    print(f"\n[{n:02d}] {text}", flush=True)


def main() -> int:
    os.environ.setdefault("EBOOKFLOW_DATABASE_URL", "sqlite:///ebookflow-demo.db")
    os.environ.setdefault("EBOOKFLOW_PLATFORM_ADMINS", ADMIN)
    os.environ.setdefault("EBOOKFLOW_SHOPIFY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from ebookflow import providers
    from ebookflow.api import app
    from ebookflow.config import get_settings
    from ebookflow.db import init_db, session_scope
    from ebookflow.integrations.commerce import FakeMailer, FakePrinter, FakeShop
    from ebookflow.models import Job, JobStatus, utcnow
    from ebookflow.worker import run_until_idle

    get_settings.cache_clear()
    init_db(get_settings().database_url)
    providers.reset_fakes()
    c = TestClient(app)
    started = time.time()

    def call(method, path, who=None, ok=(200, 201, 202), **kw):
        headers = kw.pop("headers", {})
        if who:
            headers["X-User-Email"] = who
        r = c.request(method, path, headers=headers, **kw)
        if r.status_code not in ok:
            raise SystemExit(f"{method} {path} → {r.status_code}: {r.text[:800]}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r

    def work(rounds: int = 40) -> None:
        for _ in range(rounds):
            with session_scope() as s:  # make rescheduled jobs due now (demo only)
                for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                    j.next_run_at = utcnow()
            if run_until_idle() == 0:
                return

    def approve(who, action=None):
        done = []
        for a in call("GET", f"/tenants/{T}/approvals", who):
            if action is None or a["action"] == action:
                call("POST", f"/tenants/{T}/approvals/{a['id']}/decision", who, json={"approve": True})
                done.append(a["action"])
        work()
        return done

    step(1, "Studio, team and the five starter franchises")
    T = call("POST", "/tenants", ADMIN, json={"name": "Moonbeam Books", "slug": "moonbeam", "imprint": "Moonbeam Books",
                                             "owner_email": OWNER})["id"]
    for email, role in ((PRODUCER, "producer"), (EDITOR, "editor"), (PUBLISHER, "publisher")):
        call("PUT", f"/tenants/{T}/members", OWNER, json={"email": email, "role": role})
    franchises = {f["name"]: f for f in call("GET", f"/tenants/{T}/franchises", PRODUCER)}
    print(f"     franchises: {', '.join(franchises)}")

    step(2, "Trend data from authorized exports → weighted scores, evidence, rights/safety checks")
    call("POST", f"/tenants/{T}/trends/imports", PRODUCER, data={"source": "google_trends",
         "authorization": "Exported from the studio's own Google Trends session"},
         files={"file": ("trends.csv", io.BytesIO(TRENDS.encode()), "text/csv")})
    call("POST", f"/tenants/{T}/trends/imports", PRODUCER, data={"source": "seasonal",
         "authorization": "Studio's own seasonal calendar and competition notes"},
         files={"file": ("signals.csv", io.BytesIO(SIGNALS.encode()), "text/csv")})
    work()
    ideas = call("GET", f"/tenants/{T}/ideas", EDITOR)
    for i in ideas:
        print(f"     {i['score']:5.1f} {i['band']:12} {i['status']:8} {i['topic']}"
              + (f"  ← blocked: {i['checks']['rights']}" if i["status"] == "blocked" else ""))
    top = next(i for i in ideas if i["status"] == "proposed")

    step(3, "Character bible for Milo (drafted, reference sheet drawn, editor approves)")
    milo_franchise = franchises["Milo's Moonlight Adventures"]
    ch = call("POST", f"/tenants/{T}/characters", PRODUCER, json={"franchise_id": milo_franchise["id"], "name": "Milo",
              "hints": {"species": "fox cub", "personality": ["curious", "gentle"]}})
    work()
    call("POST", f"/tenants/{T}/characters/{ch['id']}/approve", EDITOR)

    step(4, f"Editor approves the idea '{top['title']}' → the writer drafts an original manuscript")
    sid = call("POST", f"/tenants/{T}/ideas/{top['id']}/decision", EDITOR,
               json={"approve": True, "franchise_id": milo_franchise["id"], "character_ids": [ch["id"]],
                     "category": "bedtime animals", "budget_usd": 50})["story_id"]
    work()
    story = call("GET", f"/tenants/{T}/stories/{sid}", EDITOR)
    print(f"     '{story['title']}' v{story['version']}: {len(story['pages'])} pages, state {story['state']}")
    print(f"     page 1: {story['pages'][0]['text']}")

    step(5, "Editor revises a page, records the studio's creative contribution, approves the manuscript")
    call("PUT", f"/tenants/{T}/stories/{sid}/pages/16", EDITOR,
         json={"text": "Milo curls up under the window. The moon says goodnight, and so does Milo."})
    call("PATCH", f"/tenants/{T}/stories/{sid}", EDITOR, json={"human_contribution": (
        "Our editors chose the story idea and characters, revised the text and approved every page and illustration.")})
    call("POST", f"/tenants/{T}/franchises/{milo_franchise['id']}/trademark-check", PUBLISHER,
         json={"cleared": True, "note": "Demo: USPTO and EUIPO searches show no conflicting marks in classes 16, 41"})
    call("POST", f"/tenants/{T}/stories/{sid}/manuscript/approve", EDITOR, json={"notes": "Lovely bedtime rhythm."})

    step(6, "Illustrator → book producer (EPUB, PDF, print) → video producer (narration, captions, promo) → QA")
    work(80)
    story = call("GET", f"/tenants/{T}/stories/{sid}", EDITOR)
    for e in story["editions"]:
        v = e["validation"]
        print(f"     {e['format']:7} ok={v.get('ok')} tool={v.get('tool')} {('warnings: ' + str(len(v.get('warnings', [])))) if v.get('warnings') else ''}")
        if not v.get("ok"):
            print(f"       errors: {v.get('errors')}")
    if story["qa"] is None:
        raise SystemExit(f"production stopped at {story['state']}; open tasks: "
                         f"{[t['title'] for t in call('GET', f'/tenants/{T}/tasks', EDITOR)]}")
    for chk in story["qa"]["checks"]:
        print(f"     QA {chk['status']:4} {chk['name']}")
    print(f"     state {story['state']}, production cost so far ${story['spent_usd']}")

    step(7, "Editor's final sign-off on the book and the video (checklists), then the commerce agents prepare listings")
    from ebookflow.api import FINAL_CHECKLIST

    for kind in ("book", "video"):
        call("POST", f"/tenants/{T}/stories/{sid}/final-approval", EDITOR,
             json={"kind": kind, "checklist": {k: True for k in FINAL_CHECKLIST[kind]}})
    work()
    products = call("GET", f"/tenants/{T}/products", PUBLISHER)
    for p in products:
        print(f"     {p['sku']:28} ${p['price']:>6}  " + ", ".join(f"{ls['channel']}:{ls['status']}" for ls in p["listings"]))
    tasks = call("GET", f"/tenants/{T}/tasks", PUBLISHER)
    kdp_task = next(t for t in tasks if t["kind"] == "kdp_upload")
    print(f"     task: {kdp_task['title']} ({len(kdp_task['detail']['checklist'])}-step checklist)")

    step(8, "Publisher approves the Shopify launch; records the KDP ASIN after uploading the package by hand")
    print(f"     approved: {approve(PUBLISHER, 'shopify.publish')}")
    ebook_kdp = next(ls for p in call("GET", f"/tenants/{T}/products", PUBLISHER) if p["format"] == "ebook"
                     for ls in p["listings"] if ls["channel"] == "kdp")
    call("POST", f"/tenants/{T}/listings/{ebook_kdp['id']}/kdp-live", PUBLISHER, json={"asin": "B0DEMO1234"})
    r = c.post(f"/tenants/{T}/listings/{ebook_kdp['id']}/kdp-select", params={"enroll": True},
               headers={"X-User-Email": PUBLISHER})
    print(f"     KDP Select refused while the e-book is sold on Shopify: {r.status_code} {r.json()['detail'][:70]}…")
    print(f"     story state: {call('GET', f'/tenants/{T}/stories/{sid}', EDITOR)['state']}")

    step(9, "A parent buys the book+video bundle and a paperback (signed Shopify webhook)")
    by_format = {p["format"]: p for p in products}
    skus = {f: p["sku"] for f, p in by_format.items()}
    order = {"id": 5550001, "admin_graphql_api_id": "gid://shopify/Order/5550001", "name": "#1001",
             "email": "parent@example.com", "currency": "USD", "financial_status": "paid",
             "subtotal_price": "25.98", "total_discounts": "0.00", "landing_site": "/products/x?utm_source=pinterest&utm_campaign=launch",
             "shipping_address": {"name": "A Parent", "address1": "1 Main St", "city": "Austin", "province_code": "TX",
                                  "zip": "78701", "country_code": "US"},
             "line_items": [{"id": 1, "sku": skus["book_video_bundle"], "quantity": 1, "price": "10.99", "requires_shipping": False},
                            {"id": 2, "sku": skus["paperback"], "quantity": 1, "price": "14.99", "requires_shipping": True}]}
    raw = json.dumps(order).encode()
    secret = get_settings().shopify_webhook_secret
    sig = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest()).decode()
    hdrs = {"X-Shopify-Hmac-Sha256": sig, "X-Shopify-Topic": "orders/paid", "X-Shopify-Webhook-Id": "wh-1",
            "Content-Type": "application/json"}
    call("POST", "/webhooks/shopify/moonbeam", content=raw, headers=hdrs)
    call("POST", "/webhooks/shopify/moonbeam", content=raw, headers=hdrs)  # Shopify retries: deduplicated
    work()
    mail = FakeMailer.sent[-1]
    link = next(w for w in mail["body"].split() if "/d/" in w)
    token = link.rsplit("/d/", 1)[1]
    page = call("GET", f"/d/{token}")
    epub = c.get(f"/d/{token}/epub")
    print(f"     email to {mail['to']}; download page lists {page.text.count('<li>')} files; EPUB {len(epub.content) // 1024} KB")
    print(f"     print-on-demand jobs: {[(j['id'], j['cost']) for j in FakePrinter.jobs.values()]}")
    print(f"     Shopify calls: {[x[0] for x in FakeShop.calls]}")

    step(10, "KDP royalty report import, reconciliation and the weekly optimization report")
    royalties = ("Royalty Date,Title,Author Name,ASIN/ISBN,Marketplace,Royalty Type,Transaction Type,Units Sold,"
                 "Units Refunded,Net Units Sold,Avg. List Price without tax,Royalty,Currency\n"
                 + "".join(f"2026-12-{d:02d},{story['title']},Moonbeam,B0DEMO1234,Amazon.com,70%,Standard,{n},0,{n},4.99,{n * 3.39:.2f},USD\n"
                           for d, n in ((1, 40), (8, 55), (15, 70), (18, 60))))
    call("POST", f"/tenants/{T}/royalties/imports", PRODUCER, data={"period": "2026-12"},
         files={"file": ("kdp.csv", io.BytesIO(royalties.encode()), "text/csv")})
    call("POST", f"/tenants/{T}/reconcile", PRODUCER)
    call("POST", f"/tenants/{T}/reports/weekly", PRODUCER)
    work()
    kpi = call("GET", f"/tenants/{T}/dashboard", PUBLISHER)
    print(f"     30-day gross ${kpi['gross_revenue']} by channel {kpi['revenue_by_channel']}; units {kpi['units']}")
    for cat in kpi["categories"]:
        print(f"     category {cat['category']}: {cat['monthly_units']} units/month, margin {cat['margin_pct']}% → {cat['action']}")

    step(11, "Ad campaign within caps (adults only), approved by the publisher")
    r = c.post(f"/tenants/{T}/campaigns", headers={"X-User-Email": PRODUCER}, json={
        "channel": "pinterest", "name": "Kids bedtime promo", "product_ids": [by_format["ebook"]["id"]],
        "audience": {"min_age": 13, "interests": ["kids"]}, "daily_budget": 10, "total_budget": 100})
    print(f"     child-directed targeting refused: {r.status_code} {r.json()['detail']}")
    call("POST", f"/tenants/{T}/campaigns", PRODUCER, json={
        "channel": "pinterest", "name": "Bedtime story launch", "product_ids": [by_format["ebook"]["id"]],
        "audience": {"min_age": 25, "interests": ["parents of toddlers", "bedtime routines"]},
        "daily_budget": 10, "total_budget": 150})
    work()
    print(f"     approved: {approve(PUBLISHER, 'campaign.launch')}")

    step(12, "Stocked paperbacks: reorder point 5/day × 14 days + 25 = 95; at 80 units a PO waits for approval")
    sup = call("POST", f"/tenants/{T}/suppliers", PUBLISHER, json={"name": "Offset Printer Co", "kind": "offset",
               "lead_time_days": 14, "contact_email": "orders@printer.example"})
    call("PUT", f"/tenants/{T}/inventory", PRODUCER, json={"product_id": by_format["paperback"]["id"], "supplier_id": sup["id"],
         "on_hand": 80, "safety_stock": 25, "unit_cost": 3.20})
    from ebookflow import queue as qmod

    with session_scope() as s:
        qmod.enqueue(s, tenant_id=T, type="inventory.review", bot="inventory",
                     payload={"avg_override": {by_format["paperback"]["sku"]: 5}})
    work()
    po = call("GET", f"/tenants/{T}/approvals", PUBLISHER)
    print(f"     {[a['summary'] for a in po if a['action'] == 'purchase_order.send']}")
    approve(PUBLISHER, "purchase_order.send")

    step(13, "Refund request → publisher approval → refunded in Shopify; downloads revoked")
    oid = call("GET", f"/tenants/{T}/orders", PRODUCER)[0]["id"]
    call("POST", f"/tenants/{T}/orders/{oid}/refunds", PRODUCER, json={"amount": 25.98, "reason": "Duplicate purchase"})
    approve(PUBLISHER, "refund.issue")
    print(f"     download after refund: {c.get(f'/d/{token}').status_code}")

    dead = call("GET", f"/tenants/{T}/jobs", OWNER, params={"status": "dead"})
    if dead:
        raise SystemExit(f"dead-letter jobs: {[(j['type'], j['last_error']) for j in dead]}")
    audit_n = len(call("GET", f"/tenants/{T}/audit", OWNER, params={"limit": 2000}))
    final = call("GET", f"/tenants/{T}/stories/{sid}", EDITOR)["state"]
    print(f"\nDone in {time.time() - started:.0f}s. Story state {final}; {audit_n} audit events; budgets "
          f"{ {k: v['spent_usd'] for k, v in call('GET', f'/tenants/{T}/budgets', OWNER)['agents'].items()} }")
    return 0 if final in ("MONITORING", "OPTIMIZATION") else 1


if __name__ == "__main__":
    sys.exit(main())
