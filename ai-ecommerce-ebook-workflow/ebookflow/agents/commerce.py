"""Agents 07 (Amazon KDP) and 08 (Shopify): catalog, listings, orders, fulfillment, refunds and support.

KDP has no general publishing API, so the Amazon agent prepares a complete upload package (files, metadata,
keywords, pricing, royalty option and the AI-content disclosure answers) and a person uploads it, then records the
ASIN. KDP Select is never enabled for an e-book the studio also sells directly (Select requires digital
exclusivity). Shopify products are created as drafts and published only after a person approves.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from PIL import Image
from sqlalchemy import select

from ebookflow import pipeline
from ebookflow.agents.base import AgentContext, NotAuthorized, handles
from ebookflow.agents.production import ai_statement, latest_asset
from ebookflow.assets import issue_download, save_asset
from ebookflow.integrations.commerce import PrintRequest, ShopifyProductInput
from ebookflow.models import (
    Approval,
    Asset,
    CustomerMessage,
    DownloadGrant,
    Edition,
    MarketplaceListing,
    Order,
    OrderLine,
    Product,
    Refund,
    Story,
)

# Proposal price list. The studio changes prices through approvals (price.change).
DEFAULT_PRICES = {"ebook": "4.99", "video": "7.99", "book_video_bundle": "10.99", "paperback": "14.99",
                  "complete_bundle": "17.99"}
FORMATS = {  # format: (SKU prefix, components delivered, digital?)
    "ebook": ("EB", ["epub", "pdf"], True),
    "video": ("VID", ["video"], True),
    "book_video_bundle": ("BV", ["epub", "pdf", "video"], True),
    "paperback": ("PB", ["print"], False),
    "complete_bundle": ("CB", ["bundle", "print"], False),
}
KDP_EBOOK_70 = (Decimal("2.99"), Decimal("12.99"))  # Amazon.com 70% band since 7 July 2026
KDP_DELIVERY_PER_MB = Decimal("0.15")  # US delivery cost for the 70% option


def kdp_ebook_royalty(price: Decimal, file_mb: float) -> dict:
    lo, hi = KDP_EBOOK_70
    if lo <= price <= hi:
        delivery = (KDP_DELIVERY_PER_MB * Decimal(str(file_mb))).quantize(Decimal("0.01"), ROUND_HALF_UP)
        return {"option": "70", "delivery_cost": str(delivery),
                "estimated_royalty": str(((price - delivery) * Decimal("0.70")).quantize(Decimal("0.01")))}
    return {"option": "35", "delivery_cost": "0.00",
            "estimated_royalty": str((price * Decimal("0.35")).quantize(Decimal("0.01")))}


def _product(ctx: AgentContext, story: Story, fmt: str) -> Product:
    prefix, components, digital = FORMATS[fmt]
    sku = f"{prefix}-{story.slug.upper()}"[:80]
    p = ctx.session.scalar(select(Product).where(Product.tenant_id == ctx.tenant_id, Product.sku == sku))
    prices = {**DEFAULT_PRICES, **(ctx.tenant.settings or {}).get("prices", {})}
    if p is None:
        p = Product(tenant_id=ctx.tenant_id, sku=sku, format=fmt, story_ids=[story.id], price=Decimal(prices[fmt]),
                    digital=digital, components=components, status="draft",
                    title=f"{story.title} — {fmt.replace('_', ' ').title()}")
        ctx.session.add(p)
        ctx.session.flush()
    p.description = story.synopsis
    return p


def _listing(ctx: AgentContext, product: Product, channel: str) -> MarketplaceListing:
    ls = ctx.session.scalar(select(MarketplaceListing).where(MarketplaceListing.product_id == product.id,
                                                             MarketplaceListing.channel == channel))
    if ls is None:
        ls = MarketplaceListing(tenant_id=ctx.tenant_id, product_id=product.id, channel=channel)
        ctx.session.add(ls)
        ctx.session.flush()
    return ls


def disclosure(story: Story) -> dict:
    """Answers for KDP's AI questions: AI-generated (created by an AI tool, even if edited afterwards) must be
    disclosed; AI-assisted (the studio's own work refined with AI) need not be."""
    return {"text": "ai_generated" if story.ai_generated_text else "none",
            "images": "ai_generated" if story.ai_generated_images else "none", "translations": "none",
            "statement": ai_statement(story)}


@handles("listings.prepare", "amazon")
def prepare_listings(ctx: AgentContext) -> dict:
    """After final editorial approval: catalog products, the KDP package, and draft Shopify products."""
    story = ctx.story()
    if story is None or story.state != "HUMAN_APPROVED":
        return {"skipped": f"story is {story.state if story else 'missing'}"}
    copy = ctx.llm.listing_copy({"title": story.title, "synopsis": story.synopsis, "age_band": story.age_band,
                                 "objectives": story.objectives, "category": story.category})
    lo, hi = story.age_band.split("-")
    meta = {"title": copy.title, "subtitle": copy.subtitle, "description": copy.description,
            "keywords": copy.keywords, "categories_hint": copy.bisac_hint, "reading_age": {"min": int(lo), "max": int(hi)},
            "language": "English", "publisher": ctx.tenant.imprint or ctx.tenant.name, "story_version": story.version}
    products = {fmt: _product(ctx, story, fmt) for fmt in FORMATS}
    # ---- KDP package (e-book and paperback)
    epub = ctx.session.scalar(select(Edition).where(Edition.story_id == story.id, Edition.format == "epub",
                                                    Edition.story_version == story.version))
    printed = ctx.session.scalar(select(Edition).where(Edition.story_id == story.id, Edition.format == "print",
                                                       Edition.story_version == story.version))
    epub_asset = ctx.owned(Asset, epub.asset_ids[0])
    interior, cover_pdf = ctx.owned(Asset, printed.asset_ids[0]), ctx.owned(Asset, printed.asset_ids[1])
    ebook_price = products["ebook"].price
    royalty = kdp_ebook_royalty(ebook_price, epub_asset.size_bytes / 1_000_000)
    package_meta = {**meta, "ebook": {"price_usd": str(ebook_price), "royalty": royalty, "kdp_select": False,
                                      "kdp_select_note": "Off: the e-book is also sold on the studio's Shopify store; "
                                                         "KDP Select requires digital exclusivity."},
                    "paperback": {"price_usd": str(products["paperback"].price), "trim": "8.5 x 8.5 in",
                                  "bleed": True, "ink_paper": "Premium color", "page_count": printed.validation.get("page_count"),
                                  "printing_cost": "confirm in KDP's royalty calculator before setting the price"},
                    "ai_disclosure": disclosure(story)}
    cover_png = ctx.store.get(latest_asset(ctx, story, "cover").storage_key)
    img = Image.open(io.BytesIO(cover_png)).convert("RGB").resize((2560, 2560), Image.LANCZOS)
    cover_jpg = io.BytesIO()
    img.save(cover_jpg, "JPEG", quality=92)
    checklist = [
        "Sign in to kdp.amazon.com with the studio's account yourself (never through automation).",
        "Create the Kindle eBook: paste title, subtitle, description and the 7 keywords from metadata.json.",
        "Answer the AI-generated content questions exactly as in metadata.json → ai_disclosure.",
        "Validate ebook.epub with EPUBCheck (pip install epubcheck; epubcheck ebook.epub) unless QA shows it already ran.",
        "Upload ebook.epub and ebook-cover.jpg; preview in Kindle Previewer; leave KDP Select unticked.",
        f"Set the price to ${ebook_price} with the {royalty['option']}% royalty option.",
        "Create the paperback: 8.5 x 8.5 in, premium colour, bleed; upload interior.pdf and cover.pdf.",
        "Check the printing cost in KDP's calculator; order a printed proof before release.",
        "After publishing, record each ASIN in the dashboard (Listings → mark live).",
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("ebook.epub", ctx.store.get(epub_asset.storage_key))
        z.writestr("ebook-cover.jpg", cover_jpg.getvalue())
        z.writestr("interior.pdf", ctx.store.get(interior.storage_key))
        z.writestr("cover.pdf", ctx.store.get(cover_pdf.storage_key))
        z.writestr("metadata.json", json.dumps(package_meta, indent=2))
        z.writestr("CHECKLIST.txt", "\n".join(f"{i}. {s}" for i, s in enumerate(checklist, 1)))
    package = save_asset(ctx.session, ctx.store, tenant_id=ctx.tenant_id, story_id=story.id, kind="kdp_package",
                         data=buf.getvalue(), ext=".zip", mime="application/zip", actor=f"agent:{ctx.agent}",
                         story_version=story.version, rights={"origin": "derived", "provider": "studio",
                                                              "license_ref": "studio package", "commercial_use": True})
    for fmt in ("ebook", "paperback"):
        ls = _listing(ctx, products[fmt], "kdp")
        ls.metadata_ = {**package_meta, "package_asset_id": package.id}
        ls.ai_disclosure, ls.kdp_select = disclosure(story), False
        ls.royalty_option = royalty["option"] if fmt == "ebook" else None
        ls.story_version, ls.status = story.version, "package_ready"
    ctx.create_task("kdp_upload", f"Upload '{story.title}' to KDP (e-book and paperback)",
                    detail={"package_asset_id": package.id, "checklist": checklist}, due=ctx.now().date() + timedelta(days=5))
    # ---- Shopify draft product with one variant per format
    gid = ctx.shopify.upsert_draft(ShopifyProductInput(
        handle=story.slug, title=copy.title, description_html=f"<p>{copy.description}</p><p><small>{ai_statement(story)}</small></p>",
        vendor=ctx.tenant.imprint or ctx.tenant.name, product_type="Children's book", tags=["picture book", f"ages {story.age_band}"],
        variants=[{"sku": p.sku, "price": p.price, "requires_shipping": not p.digital} for p in products.values()],
        metafields=[{"namespace": "custom", "key": "ai_statement", "type": "multi_line_text_field", "value": ai_statement(story)},
                    {"namespace": "custom", "key": "age_band", "type": "single_line_text_field", "value": story.age_band}]))
    for p in products.values():
        ls = _listing(ctx, p, "shopify")
        ls.external_id, ls.metadata_, ls.story_version, ls.status = gid, meta, story.version, "draft"
        ls.ai_disclosure = disclosure(story)
    summary = ", ".join(f"{p.format.replace('_', ' ')} ${p.price}" for p in products.values())
    ctx.request_approval("shopify.publish", f"Publish '{story.title}' v{story.version} on Shopify: {summary}",
                         payload={"story_id": story.id, "product_gid": gid},
                         on_approve={"type": "shopify.publish", "agent": "shopify",
                                     "payload": {"story_id": story.id, "product_gid": gid, "version": story.version}},
                         key=f"publish:{story.id}:v{story.version}")
    return {"products": len(products), "kdp_package": package.id, "shopify": gid}


@handles("shopify.publish", "shopify")
def publish_shopify(ctx: AgentContext) -> dict:
    ctx.require_authorization("shopify.publish")
    story = ctx.story()
    if story.version != ctx.payload["version"]:
        raise NotAuthorized("shopify.publish", "the story changed after approval; approve the new version")
    ctx.shopify.publish(ctx.payload["product_gid"])
    for ls in ctx.session.scalars(select(MarketplaceListing).where(MarketplaceListing.tenant_id == ctx.tenant_id,
                                                                   MarketplaceListing.channel == "shopify",
                                                                   MarketplaceListing.external_id == ctx.payload["product_gid"])):
        ls.status, ls.published_at = "live", ctx.now()
        ls.published_by = ctx.session.get(Approval, ctx.payload["approval_id"]).decided_by
        ctx.session.get(Product, ls.product_id).status = "active"
    ctx.session.flush()
    pipeline.try_advance(ctx.session, story, "PUBLISHED", f"agent:{ctx.agent}")
    pipeline.try_advance(ctx.session, story, "MONITORING", f"agent:{ctx.agent}")
    return {"published": ctx.payload["product_gid"]}


@handles("price.apply", "shopify")
def apply_price(ctx: AgentContext) -> dict:
    ctx.require_authorization("price.change")
    product = ctx.owned(Product, ctx.payload["product_id"])
    price = Decimal(ctx.payload["price"])
    product.price = price
    for ls in ctx.session.scalars(select(MarketplaceListing).where(MarketplaceListing.product_id == product.id)):
        if ls.channel == "shopify" and ls.external_id:
            ctx.shopify.set_price(ls.external_id, product.sku, price)
        if ls.channel == "kdp":
            ctx.create_task("kdp_price", f"Set {product.sku} to ${price} in KDP (approved price change)",
                            detail={"listing_id": ls.id})
    return {"price": str(price)}


# ---------------------------------------------------------------------------------------------- orders
def _money(v) -> Decimal:
    return Decimal(str(v or "0")).quantize(Decimal("0.01"))


@handles("order.ingest", "shopify")
def ingest_order(ctx: AgentContext) -> dict:
    """From the orders/paid webhook (verified and deduplicated at the API)."""
    o = ctx.payload["order"]
    ext = str(o["id"])
    order = ctx.session.scalar(select(Order).where(Order.tenant_id == ctx.tenant_id, Order.channel == "shopify",
                                                   Order.external_id == ext))
    if order is not None:
        return {"duplicate": order.id}
    landing = o.get("landing_site") or ""
    utm = dict(re.findall(r"utm_(source|medium|campaign)=([^&]+)", landing))
    needs_shipping = any(li.get("requires_shipping") for li in o.get("line_items", []))
    order = Order(tenant_id=ctx.tenant_id, channel="shopify", external_id=ext, name=o.get("name", ""),
                  buyer_email=(o.get("email") or o.get("contact_email") or "").lower() or None,
                  shipping=(o.get("shipping_address") or {}) if needs_shipping else {},
                  currency=o.get("currency", "USD"), subtotal=_money(o.get("subtotal_price")),
                  discounts=_money(o.get("total_discounts")),
                  acquisition={**utm, "discount_codes": [d.get("code") for d in o.get("discount_codes", [])]},
                  status="paid")
    ctx.session.add(order)
    ctx.session.flush()
    for li in o.get("line_items", []):
        product = ctx.session.scalar(select(Product).where(Product.tenant_id == ctx.tenant_id, Product.sku == li.get("sku")))
        ctx.session.add(OrderLine(tenant_id=ctx.tenant_id, order_id=order.id, external_id=str(li["id"]),
                                  product_id=product.id if product else None, sku=li.get("sku") or "",
                                  quantity=int(li.get("quantity", 1)), unit_price=_money(li.get("price"))))
    ctx.session.flush()
    ctx.enqueue("order.fulfill", "shopify", {"order_id": order.id, "order_gid": o.get("admin_graphql_api_id")},
                key=f"fulfill:{order.id}")
    return {"order": order.id}


@handles("order.fulfill", "shopify")
def fulfill_order(ctx: AgentContext) -> dict:
    order = ctx.owned(Order, ctx.payload["order_id"])
    lines = list(ctx.session.scalars(select(OrderLine).where(OrderLine.order_id == order.id)))
    links, printed = [], 0
    for line in lines:
        product = ctx.owned(Product, line.product_id)
        if product is None:
            ctx.create_task("unknown_sku", f"Order {order.name}: SKU {line.sku} is not in the catalog")
            continue
        digital = [c for c in product.components if c != "print"]
        if digital and line.fulfillment == "pending":
            existing = ctx.session.scalar(select(DownloadGrant.id).where(DownloadGrant.order_line_id == line.id))
            if existing is None:
                links.append((product.title, issue_download(ctx.session, line)))
            line.fulfillment = "delivered"
        if "print" in product.components and not line.print_job_id:
            ctx.enqueue("print.order", "inventory", {"order_line_id": line.id}, key=f"print:{line.id}")
            printed += 1
    if links and order.buyer_email:
        body = "Thank you for your order!\n\nYour downloads:\n" + "\n".join(f"- {t}: {u}" for t, u in links) + (
            f"\n\nLinks work for {ctx.settings.download_link_days} days and up to {ctx.settings.download_limit} downloads. "
            "Reply to this email if you need a new link.")
        ctx.mailer.send(order.buyer_email, f"Your books from {ctx.tenant.imprint or ctx.tenant.name} ({order.name})", body)
        if ctx.payload.get("order_gid"):
            ctx.shopify.fulfill_digital(ctx.payload["order_gid"])
    ctx.audit("order.fulfilled", "order", order.id, downloads=len(links), print_jobs=printed)
    return {"downloads": len(links), "print_jobs": printed}


@handles("print.order", "inventory")
def print_order(ctx: AgentContext) -> dict:
    """Print-on-demand for a paid line: the supplier prints and ships; no stock is held."""
    line = ctx.owned(OrderLine, ctx.payload["order_line_id"])
    if line.print_job_id:
        return {"existing": line.print_job_id}
    order = ctx.owned(Order, line.order_id)
    product = ctx.owned(Product, line.product_id)
    story = ctx.owned(Story, product.story_ids[0])
    ed = ctx.session.scalar(select(Edition).where(Edition.story_id == story.id, Edition.format == "print")
                            .order_by(Edition.story_version.desc()).limit(1))
    interior, cover = ctx.owned(Asset, ed.asset_ids[0]), ctx.owned(Asset, ed.asset_ids[1])
    # The printer fetches the files itself: short-lived signed S3 links (local storage only works with the fake).
    url = lambda a: ctx.store.presigned_url(a.storage_key, f"{story.slug}-{a.kind}.pdf", 7 * 86400) or f"local://{a.storage_key}"  # noqa: E731
    addr = order.shipping or {}
    result = ctx.printer.create_job(PrintRequest(
        external_id=line.id, title=story.title, quantity=line.quantity, interior_url=url(interior), cover_url=url(cover),
        pod_package_id=ctx.settings.lulu_pod_package_id, contact_email=ctx.settings.mail_from.split("<")[-1].rstrip(">"),
        shipping_address={"name": addr.get("name"), "street1": addr.get("address1"), "street2": addr.get("address2"),
                          "city": addr.get("city"), "state_code": addr.get("province_code"),
                          "postcode": addr.get("zip"), "country_code": addr.get("country_code"),
                          "phone_number": addr.get("phone") or "0000000000"}))
    line.print_job_id, line.print_cost, line.fulfillment = result.job_id, result.cost, "printing"
    ctx.spend("print", "print_on_demand", result.cost, line.quantity, story_id=story.id)
    return {"job": result.job_id, "cost": str(result.cost)}


# ---------------------------------------------------------------------------------------------- refunds & support
@handles("refund.issue", "shopify")
def issue_refund(ctx: AgentContext) -> dict:
    refund = ctx.owned(Refund, ctx.payload["refund_id"])
    ctx.require_authorization("refund.issue", amount_usd=refund.amount)
    if refund.status == "issued":
        return {"already": refund.external_id}
    order = ctx.owned(Order, refund.order_id)
    gid = f"gid://shopify/Order/{order.external_id}"
    refund.external_id = ctx.shopify.refund(gid, refund.amount, refund.reason, f"refund:{refund.id}")
    refund.status = "issued"
    refunded = sum((r.amount for r in ctx.session.scalars(select(Refund).where(Refund.order_id == order.id,
                                                                               Refund.status == "issued"))), Decimal(0))
    order.status = "refunded" if refunded >= order.subtotal - order.discounts else "partially_refunded"
    if order.status == "refunded":
        for g in ctx.session.scalars(select(DownloadGrant).join(OrderLine, OrderLine.id == DownloadGrant.order_line_id)
                                     .where(OrderLine.order_id == order.id)):
            g.revoked = True
    return {"refund": refund.external_id, "order_status": order.status}


@handles("support.ingest", "shopify")
def support_ingest(ctx: AgentContext) -> dict:
    msg = ctx.owned(CustomerMessage, ctx.payload["message_id"])
    result = ctx.llm.classify_support(msg.subject, msg.body)
    msg.intent = result["intent"]
    reply = CustomerMessage(tenant_id=ctx.tenant_id, order_id=msg.order_id, direction="out", email=msg.email,
                            subject=f"Re: {msg.subject}"[:300], body=result["reply"], intent=msg.intent,
                            status="pending_approval")
    ctx.session.add(reply)
    ctx.session.flush()
    ctx.request_approval("support.reply", f"Reply to {msg.email} ({msg.intent})",
                         payload={"message_id": reply.id, "preview": result["reply"][:500]},
                         on_approve={"type": "support.send", "agent": "shopify", "payload": {"message_id": reply.id}},
                         key=f"reply:{msg.id}")
    if msg.intent == "refund_request":
        ctx.create_task("refund_review", f"Refund request from {msg.email}", detail={"message_id": msg.id})
    return {"intent": msg.intent}


@handles("support.send", "shopify")
def support_send(ctx: AgentContext) -> dict:
    ctx.require_authorization("support.reply")
    msg = ctx.owned(CustomerMessage, ctx.payload["message_id"])
    if msg.status == "sent":
        return {"already": True}
    ctx.mailer.send(msg.email, msg.subject, msg.body)
    msg.status = "sent"
    return {"sent": msg.id}
