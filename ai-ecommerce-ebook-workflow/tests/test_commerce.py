"""Rendering checks, commerce flows, finance and integrations."""

import io
import json
import zipfile
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from ebookflow import content
from ebookflow.agents.commerce import kdp_ebook_royalty
from ebookflow.agents.growth import audience_problem, category_action, reorder_point
from ebookflow.db import session_scope
from ebookflow.importers import parse_kdp_royalties, parse_trends, read_table
from ebookflow.integrations.commerce import FakePrinter, FakeShop, LuluPrinter, PrintRequest, ShopifyAdmin, ShopifyProductInput
from ebookflow.integrations.media import FakeImages, FakeTTS, words_from_alignment
from ebookflow.models import DownloadGrant, MarketplaceListing, OrderLine, PurchaseOrder, utcnow
from ebookflow.render import BookSpec, PageSpec
from ebookflow.render.epub import render_epub
from ebookflow.render.pdf import INCH, print_page_count, render_print_cover, render_print_interior, spine_width_in
from ebookflow.render.video import Segment, render_story_video
from tests.conftest import EDITOR, OWNER, PRODUCER, PUBLISHER, approve_all, csv_file, drain, order_body, sign_off, to_qa, webhook


# ------------------------------------------------------------------------------------------ rendering
def _spec(n=16):
    fi = FakeImages()
    png = lambda s: fi.generate(s, size=512).png  # noqa: E731
    return BookSpec("s1", "Test Book", "Sub", "Imprint", "By Studio", "3-6", "en", "Synopsis.", "© 2026", "AI statement.",
                    png("cover"), [PageSpec(i, f"Page {i} text here.", f"Alt text for page {i}.", png(str(i))) for i in range(1, n + 1)])


def test_epub_is_valid_accessible_and_in_order():
    r = render_epub(_spec())
    assert r.validation["ok"], r.validation
    with zipfile.ZipFile(io.BytesIO(r.data)) as z:
        opf = z.read("OEBPS/content.opf").decode()
        assert "schema:accessibilityFeature\">alternativeText" in opf and "accessibilityHazard\">none" in opf
        assert 'alt="Alt text for page 3."' in z.read("OEBPS/page003.xhtml").decode()


def test_print_interior_and_cover_follow_kdp_geometry():
    spec = _spec()
    interior = render_print_interior(spec)
    assert interior.validation["ok"], interior.validation
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(interior.data))
    assert len(reader.pages) == print_page_count(16) == 24  # padded to KDP's 24-page minimum, even count
    page = reader.pages[0]
    assert round(float(page.mediabox.width) / INCH, 3) == 8.625 and round(float(page.mediabox.height) / INCH, 3) == 8.75
    cover = render_print_cover(spec, 24)
    assert cover.validation["ok"]
    assert cover.meta["width_in"] == pytest.approx(0.125 + 8.5 + spine_width_in(24) + 8.5 + 0.125)
    assert any("upscaled" in w for w in interior.validation["warnings"])  # 512px art → proof warning


def test_video_is_in_sync_with_captions():
    tts, fi = FakeTTS(), FakeImages()
    segs = []
    for i in range(1, 4):
        n = tts.speak(f"Milo counts {i} stars tonight.")
        segs.append(Segment(i, fi.generate(str(i), size=256).png, f"Milo counts {i} stars tonight.", n.audio, n.ext,
                            n.duration_s, n.words))
    video, vtt = render_story_video(segs, width=320, height=180)
    assert video.validation["ok"], video.validation
    assert vtt.startswith("WEBVTT") and vtt.count("-->") >= 3
    assert abs(video.validation["duration_s"] - sum(s.duration_s + 0.6 for s in segs)) < 0.5


def test_content_policy_and_reading_level():
    assert content.scan("Milo and Elsa build a snowman").ip == ["elsa"]
    assert content.scan("Do not tell your mom about our secret").failed is False  # not the exact grooming phrase…
    assert content.scan("keep it a secret from your parents").blocked
    assert content.scan("written in the style of Julia Donaldson").style
    assert content.reading_issues(["word " * 60] * 16, "3-6")[0].startswith("page 1: 60 words")
    assert content.similarity("the fox ran to the hill and back home", "the fox ran to the hill and back home") == 1.0


# ------------------------------------------------------------------------------------------ pricing & finance rules
def test_kdp_royalty_bands():
    assert kdp_ebook_royalty(Decimal("4.99"), 2.0)["option"] == "70"
    assert kdp_ebook_royalty(Decimal("4.99"), 2.0)["estimated_royalty"] == str(((Decimal("4.99") - Decimal("0.30")) * Decimal("0.7")).quantize(Decimal("0.01")))
    assert kdp_ebook_royalty(Decimal("12.99"), 1)["option"] == "70"
    assert kdp_ebook_royalty(Decimal("13.99"), 1)["option"] == "35"
    assert kdp_ebook_royalty(Decimal("1.99"), 1)["option"] == "35"


def test_category_actions_match_the_specification_table():
    table = {("Dinosaur adventures", 420, 65): "Expand", ("Bedtime animals", 650, 78): "Prioritize",
             ("Space adventures", 280, 70): "Sequel", ("Alphabet learning", 95, 42): "Investigate",
             ("Underwater", 35, 15): "Pause"}
    for (_, units, margin), action in table.items():
        assert category_action(units, margin) == action


def test_reorder_point_example():
    assert reorder_point(5, 14, 25) == 95


def test_audience_rules():
    assert audience_problem({"min_age": 13})
    assert audience_problem({"min_age": 25, "interests": ["kids games"]})
    assert audience_problem({"min_age": 25, "interests": ["parents of toddlers"]}) is None


def test_trend_and_royalty_parsers():
    sheets = read_table(b"Category: All\n\nWeek,owls: (US)\n" + b"".join(f"2026-11-0{i},{10 * i}\n".encode() for i in range(1, 9)), ".csv")
    sig = {s.metric: s.value for s in parse_trends(sheets)}
    assert sig["interest"] == 65.0 and sig["growth"] == pytest.approx((65 - 25) / 25 * 100)
    rows = parse_kdp_royalties(read_table(b"Royalty Date,ASIN/ISBN,Title,Net Units Sold,Avg. List Price without tax,Royalty,Royalty Type\n"
                                          b"2026-12-01,B0TEST0001,Book,10,4.99,32.90,70%\n", ".csv"), utcnow().date())
    assert rows[0].units == 10 and rows[0].royalty == Decimal("32.90") and rows[0].asin_or_isbn == "B0TEST0001"


def _xlsx(rows: list[list[str]], sheet="eBook Royalty") -> bytes:
    def cell(ref, v):
        return f'<c r="{ref}" t="inlineStr"><is><t>{v}</t></is></c>'

    body = "".join(f'<row r="{i}">' + "".join(cell(f"{chr(65 + j)}{i}", v) for j, v in enumerate(r)) + "</row>"
                   for i, r in enumerate(rows, start=1))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   f'<sheet name="{sheet}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   f"<sheetData>{body}</sheetData></worksheet>")
    return buf.getvalue()


def test_xlsx_royalty_report():
    data = _xlsx([["Sales Period", "December 2026", ""], ["Royalty Date", "Title", "ASIN", "Units Sold", "Royalty", "Currency"],
                  ["2026-12-03", "Book", "B0TEST0002", "4", "13.16", "USD"]])
    rows = parse_kdp_royalties(read_table(data, ".xlsx"), utcnow().date())
    assert rows[0].asin_or_isbn == "B0TEST0002" and rows[0].units == 4


# ------------------------------------------------------------------------------------------ commerce end to end
@pytest.fixture
def published(api, studio):
    T = studio["tenant"]
    sid = to_qa(api, studio)
    sign_off(api, T, sid)
    approve_all(api, T, action="shopify.publish")
    products = {p["format"]: p for p in api("GET", f"/tenants/{T}/products", PUBLISHER)}
    return {**studio, "story": sid, "products": products}


def test_kdp_package_contents_and_disclosure(api, published):
    T = published["tenant"]
    ls = next(ls for ls in published["products"]["ebook"]["listings"] if ls["channel"] == "kdp")
    assert ls["status"] == "package_ready" and ls["kdp_select"] is False
    assert ls["ai_disclosure"]["text"] == "ai_generated" and ls["ai_disclosure"]["images"] == "ai_generated"
    pkg_id = ls["metadata_"]["package_asset_id"]
    data = api("GET", f"/tenants/{T}/assets/{pkg_id}/file", PUBLISHER).content
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert set(z.namelist()) == {"ebook.epub", "ebook-cover.jpg", "interior.pdf", "cover.pdf", "metadata.json", "CHECKLIST.txt"}
        meta = json.loads(z.read("metadata.json"))
        checklist = z.read("CHECKLIST.txt").decode()
    assert len(meta["keywords"]) <= 7 and meta["ebook"]["royalty"]["option"] == "70"
    assert "never through automation" in checklist and "leave KDP Select unticked" in checklist


def test_order_delivery_downloads_and_refund(api, published):
    from ebookflow.integrations.commerce import FakeMailer

    T, p = published["tenant"], published["products"]
    body = order_body([(p["book_video_bundle"]["sku"], "10.99", False), (p["paperback"]["sku"], "14.99", True)])
    webhook(api, "orders/paid", body)
    webhook(api, "orders/paid", body)  # retry: deduplicated
    webhook(api, "orders/paid", body, secret="wrong", webhook_id="wh-2", expect=401)
    drain()
    orders = api("GET", f"/tenants/{T}/orders", PUBLISHER)
    assert len(orders) == 1 and len(FakeMailer.sent) == 1 and len(FakePrinter.jobs) == 1
    token = FakeMailer.sent[0]["body"].split("/d/")[1].split()[0]
    page = api("GET", f"/d/{token}")
    assert page.text.count("<li>") == 3  # epub, pdf, video
    assert api("GET", f"/d/{token}/epub").content[:2] == b"PK"
    api("GET", f"/d/{token}/print", expect=404)
    with session_scope() as s:
        g = s.scalar(select(DownloadGrant))
        assert g.token_hash != token and g.downloads == 1
        g.downloads = 10
    api("GET", f"/d/{token}/pdf", expect=429)
    # Refund: needs a publisher, not the producer who asked.
    oid = orders[0]["id"]
    r = api("POST", f"/tenants/{T}/orders/{oid}/refunds", PRODUCER, json={"amount": 25.98, "reason": "duplicate"})
    api("POST", f"/tenants/{T}/approvals/{r['approval_id']}/decision", PRODUCER, json={"approve": True}, expect=403)
    approve_all(api, T, action="refund.issue")
    assert any(c[0] == "refund" for c in FakeShop.calls)
    api("GET", f"/d/{token}", expect=410)
    api("POST", f"/tenants/{T}/orders/{oid}/refunds", PRODUCER, json={"amount": 1, "reason": "again"}, expect=422)


def test_expired_download_links(api, published):
    from ebookflow.integrations.commerce import FakeMailer

    p = published["products"]
    webhook(api, "orders/paid", order_body([(p["ebook"]["sku"], "4.99", False)], order_id=9100))
    drain()
    token = FakeMailer.sent[-1]["body"].split("/d/")[1].split()[0]
    with session_scope() as s:
        s.scalar(select(DownloadGrant)).expires_at = utcnow() - timedelta(minutes=1)
    api("GET", f"/d/{token}", expect=410)


def test_kdp_select_blocked_while_selling_direct_and_kdp_live(api, published):
    T = published["tenant"]
    ls = next(ls for ls in published["products"]["ebook"]["listings"] if ls["channel"] == "kdp")
    api("POST", f"/tenants/{T}/listings/{ls['id']}/kdp-select", PUBLISHER, params={"enroll": True}, expect=409)
    api("POST", f"/tenants/{T}/listings/{ls['id']}/kdp-live", PRODUCER, json={"asin": "B0ABCDEFGH"}, expect=403)
    api("POST", f"/tenants/{T}/listings/{ls['id']}/kdp-live", PUBLISHER, json={"asin": "not-an-asin"}, expect=422)
    api("POST", f"/tenants/{T}/listings/{ls['id']}/kdp-live", PUBLISHER, json={"asin": "B0ABCDEFGH"})
    assert api("GET", f"/tenants/{T}/stories/{published['story']}", EDITOR)["state"] == "MONITORING"


def test_price_change_needs_approval_and_reaches_shopify_and_kdp_task(api, published):
    T = published["tenant"]
    eb = published["products"]["ebook"]
    r = api("POST", f"/tenants/{T}/products/{eb['id']}/price", PRODUCER, json={"price": 13.99, "reason": "testing the price band"})
    pending = next(a for a in api("GET", f"/tenants/{T}/approvals", PUBLISHER) if a["id"] == r["approval_id"])
    assert "35%" in pending["summary"]  # warns that the KDP e-book leaves the 70% band
    approve_all(api, T, action="price.change")
    assert any(c[0] == "set_price" and c[3] == "13.99" for c in FakeShop.calls)
    assert any(t["kind"] == "kdp_price" for t in api("GET", f"/tenants/{T}/tasks", PUBLISHER))


def test_royalties_reconciliation_and_weekly_report(api, published):
    T = published["tenant"]
    ls = next(ls for ls in published["products"]["ebook"]["listings"] if ls["channel"] == "kdp")
    api("POST", f"/tenants/{T}/listings/{ls['id']}/kdp-live", PUBLISHER, json={"asin": "B0ROYAL001"})
    report = ("Royalty Date,ASIN/ISBN,Title,Net Units Sold,Avg. List Price without tax,Royalty\n"
              f"{utcnow():%Y-%m-%d},B0ROYAL001,Book,300,4.99,987.00\n{utcnow():%Y-%m-%d},B0UNKNOWN1,Other,1,2.99,1.00\n")
    api("POST", f"/tenants/{T}/royalties/imports", PRODUCER, data={"period": f"{utcnow():%Y-%m}"}, files=csv_file("r.csv", report))
    api("POST", f"/tenants/{T}/royalties/imports", PRODUCER, data={"period": f"{utcnow():%Y-%m}"}, files=csv_file("r.csv", report), expect=409)
    api("POST", f"/tenants/{T}/reports/weekly", PRODUCER)
    drain()
    kpi = api("GET", f"/tenants/{T}/dashboard", PUBLISHER)
    assert kpi["revenue_by_channel"]["kdp"] == "1497.00" and kpi["units"] == 300
    cat = kpi["categories"][0]
    assert cat["action"] == "Expand" and cat["monthly_units"] == 300
    assert any(t["kind"] == "royalty_unmatched" for t in api("GET", f"/tenants/{T}/tasks", PUBLISHER))
    ideas = api("GET", f"/tenants/{T}/ideas", EDITOR)
    assert any(i["origin"] == "feedback" for i in ideas)  # sequel proposals for a strong category


def test_purchase_order_flow(api, published):
    T = published["tenant"]
    pb = published["products"]["paperback"]
    sup = api("POST", f"/tenants/{T}/suppliers", PUBLISHER, json={"name": "Offset Co", "kind": "offset", "lead_time_days": 14})
    api("PUT", f"/tenants/{T}/inventory", PRODUCER, json={"product_id": pb["id"], "supplier_id": sup["id"], "on_hand": 80,
                                                          "safety_stock": 25, "unit_cost": 3})
    from ebookflow import queue as q

    with session_scope() as s:
        q.enqueue(s, tenant_id=T, type="inventory.review", bot="inventory", payload={"avg_override": {pb["sku"]: 5}})
        # A forged send job without an approval does nothing.
    drain()
    with session_scope() as s:
        po = s.scalar(select(PurchaseOrder))
        assert po.status == "draft" and po.rationale["reorder_point"] == 95 and po.lines[0]["quantity"] == 165
        q.enqueue(s, tenant_id=T, type="po.send", bot="inventory", payload={"po_id": po.id})
    drain()
    with session_scope() as s:
        assert s.scalar(select(PurchaseOrder)).status == "draft"
    approve_all(api, T, action="purchase_order.send")
    inv = api("GET", f"/tenants/{T}/inventory", PUBLISHER)
    assert inv["items"][0]["on_order"] == 165
    api("POST", f"/tenants/{T}/purchase-orders/{inv['purchase_orders'][0]['id']}/received", PRODUCER)
    assert api("GET", f"/tenants/{T}/inventory", PUBLISHER)["items"][0]["on_hand"] == 245


def test_campaign_caps_and_approval(api, published, monkeypatch):
    from ebookflow.config import get_settings

    monkeypatch.setenv("EBOOKFLOW_AD_MONTHLY_CAP_USD", "50")
    get_settings.cache_clear()
    T = published["tenant"]
    pid = published["products"]["ebook"]["id"]
    base = {"channel": "pinterest", "name": "Launch", "product_ids": [pid], "audience": {"min_age": 25, "interests": ["parents"]}}
    api("POST", f"/tenants/{T}/campaigns", PRODUCER, json={**base, "daily_budget": 51, "total_budget": 100}, expect=422)  # daily cap
    api("POST", f"/tenants/{T}/campaigns", PRODUCER, json={**base, "daily_budget": 10, "total_budget": 40})
    # 40 already committed this month; another 20+ would pass the 50 monthly cap whatever the date.
    api("POST", f"/tenants/{T}/campaigns", PRODUCER, json={**base, "daily_budget": 20, "total_budget": 9000}, expect=422)
    drain()
    approve_all(api, T, action="campaign.launch")
    c = api("GET", f"/tenants/{T}/campaigns", PUBLISHER)[0]
    assert c["status"] == "active"
    r = api("POST", f"/tenants/{T}/campaigns/{c['id']}/spend", PRODUCER, json={"day": str(utcnow().date()), "amount": 40})
    assert r["status"] == "ended"


def test_support_reply_needs_approval(api, published):
    from ebookflow.integrations.commerce import FakeMailer

    T = published["tenant"]
    api("POST", f"/tenants/{T}/support/inbound", PRODUCER, json={"email": "p@example.com", "subject": "Download link expired",
                                                                 "body": "My download link does not work"})
    drain()
    assert FakeMailer.sent == []
    approve_all(api, T, who=PUBLISHER, action="support.reply")
    assert FakeMailer.sent[-1]["to"] == "p@example.com"


def test_privacy_webhooks(api, published):
    p = published["products"]
    webhook(api, "orders/paid", order_body([(p["ebook"]["sku"], "4.99", False)], order_id=9200), webhook_id="o1")
    drain()
    webhook(api, "customers/redact", {"orders_to_redact": [9200]}, webhook_id="r1")
    T = published["tenant"]
    assert api("GET", f"/tenants/{T}/orders", PUBLISHER)[0]["buyer_email"] is None


# ------------------------------------------------------------------------------------------ adapters
def test_shopify_adapter_uses_client_credentials_and_drafts():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.url.path == "/admin/oauth/access_token":
            return httpx.Response(200, json={"access_token": "shpat_test", "expires_in": 86399})
        body = json.loads(req.content)
        if "productSet" in body["query"]:
            assert body["variables"]["input"]["status"] == "DRAFT"
            return httpx.Response(200, json={"data": {"productSet": {"product": {"id": "gid://shopify/Product/1"}, "userErrors": []}}})
        return httpx.Response(200, json={"data": {}})

    shop = ShopifyAdmin("studio.myshopify.com", "cid", "secret", "2026-10", client=httpx.Client(transport=httpx.MockTransport(handler)))
    gid = shop.upsert_draft(ShopifyProductInput("h", "T", "<p>d</p>", "V", "Book", [], [{"sku": "EB-1", "price": "4.99"}]))
    assert gid == "gid://shopify/Product/1"
    assert calls[0].url.path == "/admin/oauth/access_token" and b"grant_type=client_credentials" in calls[0].content
    assert calls[1].headers["X-Shopify-Access-Token"] == "shpat_test" and "/admin/api/2026-10/graphql.json" in str(calls[1].url)


def test_lulu_adapter_is_idempotent_per_line():
    created = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if req.method == "GET":
            results = [{"id": 7, "external_id": "line-1", "status": {"name": "CREATED"}, "costs": {"total_cost_incl_tax": "7.10"}}] if created else []
            return httpx.Response(200, json={"results": results})
        created.append(json.loads(req.content))
        return httpx.Response(201, json={"id": 7, "status": {"name": "CREATED"}, "costs": {"total_cost_incl_tax": "7.10"}})

    lulu = LuluPrinter("k", "s", "https://api.sandbox.lulu.com", client=httpx.Client(transport=httpx.MockTransport(handler)))
    req = PrintRequest("line-1", "Book", 1, "https://x/i.pdf", "https://x/c.pdf", "0850X0850FCPRESS080CW444GXX", {"city": "Austin"})
    assert lulu.create_job(req).job_id == "7"
    assert lulu.create_job(req).cost == Decimal("7.10") and len(created) == 1


def test_elevenlabs_alignment_to_words():
    words = words_from_alignment(list("Hi Milo"), [0, .1, .2, .3, .4, .5, .6], [.1, .2, .3, .4, .5, .6, .7])
    assert words == [{"word": "Hi", "start": 0, "end": 0.2}, {"word": "Milo", "start": 0.3, "end": 0.7}]
    _ = (OWNER, EDITOR, MarketplaceListing, OrderLine)
