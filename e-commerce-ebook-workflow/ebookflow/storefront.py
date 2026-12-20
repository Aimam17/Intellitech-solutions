"""Public endpoints: customer downloads and Shopify webhooks. No staff sign-in here (the load balancer leaves these
paths open); each request proves itself with a signed token or an HMAC signature."""

from __future__ import annotations

import html
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ebookflow import audit, providers
from ebookflow import queue as q
from ebookflow.assets import find_grant
from ebookflow.config import get_settings
from ebookflow.db import get_session
from ebookflow.integrations.commerce import verify_shopify_webhook
from ebookflow.models import (
    Asset,
    DownloadGrant,
    Edition,
    MarketplaceListing,
    Order,
    OrderLine,
    Product,
    Refund,
    Story,
    Task,
    Tenant,
    utcnow,
)

public_router = APIRouter()
LABELS = {"epub": "E-book (EPUB)", "pdf": "E-book (PDF)", "video": "Story video (MP4)", "bundle": "Complete bundle (ZIP)"}


def _valid_grant(s: Session, token: str) -> tuple[DownloadGrant, OrderLine, Product]:
    g = find_grant(s, token)
    if g is None:
        raise HTTPException(404, "This download link is not valid.")
    line = s.get(OrderLine, g.order_line_id)
    order = s.get(Order, line.order_id)
    if g.revoked or order.status == "refunded":
        raise HTTPException(410, "This download is no longer available.")
    if g.expires_at < utcnow():
        raise HTTPException(410, "This link has expired. Reply to your order email and we will send a new one.")
    return g, line, s.get(Product, line.product_id)


def _edition_asset(s: Session, product: Product, fmt: str) -> Asset | None:
    story = s.get(Story, product.story_ids[0])
    version = s.scalar(select(MarketplaceListing.story_version).where(MarketplaceListing.product_id == product.id,
                                                                      MarketplaceListing.channel == "shopify"))
    ed = s.scalar(select(Edition).where(Edition.story_id == story.id, Edition.format == fmt,
                                        Edition.story_version == (version or story.version)))
    return s.get(Asset, ed.asset_ids[0]) if ed else None


@public_router.get("/d/{token}", response_class=HTMLResponse, include_in_schema=False)
def download_page(token: str, s: Session = Depends(get_session)) -> str:
    g, line, product = _valid_grant(s, token)
    tenant = s.get(Tenant, g.tenant_id)
    items = "".join(f'<li><a href="/d/{html.escape(token)}/{fmt}">{LABELS.get(fmt, fmt)}</a></li>'
                    for fmt in product.components if fmt != "print")
    left = get_settings().download_limit - g.downloads
    return (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='referrer' content='no-referrer'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'><title>Your downloads</title>"
            "<style>body{font:16px system-ui;max-width:640px;margin:40px auto;padding:0 16px;color:#222}"
            "li{margin:10px 0}</style></head><body>"
            f"<h1>{html.escape(product.title)}</h1><p>Thank you for buying from {html.escape(tenant.imprint or tenant.name)}.</p>"
            f"<ul>{items}</ul><p><small>{left} downloads left; link valid until {g.expires_at:%d %B %Y}. "
            "For your family's personal use.</small></p></body></html>")


@public_router.get("/d/{token}/{fmt}", include_in_schema=False)
def download_file(token: str, fmt: str, s: Session = Depends(get_session)):
    g, line, product = _valid_grant(s, token)
    if fmt not in product.components or fmt == "print":
        raise HTTPException(404, "Not part of this purchase.")
    if g.downloads >= get_settings().download_limit:
        raise HTTPException(429, "Download limit reached. Reply to your order email if you need more.")
    asset = _edition_asset(s, product, fmt)
    if asset is None:
        raise HTTPException(404, "File not available yet.")
    g.downloads += 1
    audit.record(s, g.tenant_id, "customer", "download", "order_line", line.id, format=fmt)
    story = s.get(Story, product.story_ids[0])
    name = f"{story.slug}.{ {'epub': 'epub', 'pdf': 'pdf', 'video': 'mp4', 'bundle': 'zip'}[fmt] }"
    store = providers.store_for(get_settings())
    url = store.presigned_url(asset.storage_key, name, 300)
    if url:
        return RedirectResponse(url, status_code=303)
    return Response(store.get(asset.storage_key), media_type=asset.mime_type,
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@public_router.post("/webhooks/shopify/{slug}", include_in_schema=False)
async def shopify_webhook(slug: str, request: Request, s: Session = Depends(get_session)) -> dict:
    raw = await request.body()
    if not verify_shopify_webhook(raw, request.headers.get("X-Shopify-Hmac-Sha256", ""),
                                  get_settings().shopify_webhook_secret or ""):
        raise HTTPException(401, "invalid signature")
    tenant = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if tenant is None:
        raise HTTPException(404, "unknown studio")
    topic = request.headers.get("X-Shopify-Topic", "")
    webhook_id = request.headers.get("X-Shopify-Webhook-Id") or request.headers.get("X-Shopify-Event-Id") or ""
    body = json.loads(raw or b"{}")
    key = f"webhook:{webhook_id or topic + ':' + str(body.get('id'))}"
    if topic in ("orders/paid", "orders/create") and body.get("financial_status", "paid") == "paid":
        job = q.enqueue(s, tenant_id=tenant.id, type="order.ingest", bot="shopify", payload={"order": body}, idempotency_key=key)
        return {"job": job.id}
    if topic == "refunds/create":
        order = s.scalar(select(Order).where(Order.tenant_id == tenant.id, Order.external_id == str(body.get("order_id"))))
        if order is not None and not s.scalar(select(Refund.id).where(Refund.external_id == str(body.get("admin_graphql_api_id")))):
            amount = sum(float(t.get("amount", 0)) for t in body.get("transactions", []) if t.get("kind") == "refund")
            from decimal import Decimal

            s.add(Refund(tenant_id=tenant.id, order_id=order.id, amount=Decimal(str(amount)).quantize(Decimal("0.01")),
                         reason=body.get("note") or "refunded in Shopify", status="recorded",
                         external_id=str(body.get("admin_graphql_api_id")), requested_by="shopify"))
            if Decimal(str(amount)) >= order.subtotal - order.discounts:
                order.status = "refunded"
            audit.record(s, tenant.id, "shopify", "refund.recorded", "order", order.id, amount=amount)
        return {"ok": True}
    if topic == "customers/redact":
        ids = {str(i) for i in body.get("orders_to_redact", [])}
        for order in s.scalars(select(Order).where(Order.tenant_id == tenant.id, Order.external_id.in_(ids))):
            order.buyer_email, order.shipping, order.erased_at = None, {}, utcnow()
        audit.record(s, tenant.id, "shopify", "customer.redacted", None, None, orders=len(ids))
        return {"ok": True}
    if topic in ("customers/data_request", "shop/redact"):
        s.add(Task(tenant_id=tenant.id, kind="privacy_request", title=f"Shopify {topic} received",
                   detail={"shopify_payload": {k: body.get(k) for k in ("shop_domain", "orders_requested", "data_request")}}))
        return {"ok": True}
    if topic == "app/uninstalled":
        providers.alerts_for(get_settings()).notify("Shopify app uninstalled", f"Studio {slug}: orders will stop syncing", "error")
        return {"ok": True}
    return {"ignored": topic}
