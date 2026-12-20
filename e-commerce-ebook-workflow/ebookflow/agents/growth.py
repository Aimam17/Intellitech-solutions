"""Agents 09 (inventory) and 10 (marketing and analytics).

Reorder point = average daily sales × supplier lead time + safety stock. When available stock (on hand + on order)
falls to the reorder point, the agent drafts a purchase order and a person approves it. Print-on-demand and digital
products hold no stock.

Contribution = what the studio receives (Shopify revenue less fees, or KDP royalties) − direct costs (printing) −
story production cost − attributed ad spend. Categories get an action from units and margin:
    Prioritize  ≥ 500 units/month and ≥ 70% margin      Expand  ≥ 300 and ≥ 60%      Sequel  ≥ 200 and ≥ 60%
    Pause       < 50 units or < 25% margin            Investigate  everything else
Sequel/Expand/Prioritize feed new, original story ideas back to the editors; Investigate opens a task covering
demand, marketing, quality and ad cost; Pause stops ad spend on that category (spending less needs no approval).
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from ebookflow import pipeline
from ebookflow.agents.base import AgentContext, handles, story_spend
from ebookflow.importers import parse_kdp_royalties, read_table
from ebookflow.models import (
    InventoryItem,
    MarketingCampaign,
    MarketplaceListing,
    Order,
    OrderLine,
    Product,
    PurchaseOrder,
    Report,
    RoyaltyImport,
    SalesMetric,
    Story,
    StoryIdea,
    Supplier,
    utcnow,
)

SHOPIFY_FEE_RATE = Decimal("0.029")  # card processing estimate; replace with payout data when reconciling payouts
SHOPIFY_FEE_FIXED = Decimal("0.30")


# ---------------------------------------------------------------------------------------------- inventory
def reorder_point(avg_daily: float, lead_days: int, safety: int) -> int:
    return math.ceil(avg_daily * lead_days + safety)


def avg_daily_units(ctx: AgentContext, sku: str, days: int = 30) -> float:
    since = date.today() - timedelta(days=days)
    units = ctx.session.scalar(select(func.coalesce(func.sum(SalesMetric.units), 0)).where(
        SalesMetric.tenant_id == ctx.tenant_id, SalesMetric.sku == sku, SalesMetric.day >= since)) or 0
    return units / days


@handles("inventory.review", "inventory")
def review_inventory(ctx: AgentContext) -> dict:
    drafted = 0
    for item in ctx.session.scalars(select(InventoryItem).where(InventoryItem.tenant_id == ctx.tenant_id)):
        product = ctx.owned(Product, item.product_id)
        supplier = ctx.owned(Supplier, item.supplier_id)
        avg = ctx.payload.get("avg_override", {}).get(product.sku) or avg_daily_units(ctx, product.sku)
        lead = item.lead_time_days or supplier.lead_time_days
        rop = reorder_point(avg, lead, item.safety_stock)
        available = item.on_hand + item.on_order
        if available > rop:
            continue
        qty = max(item.min_order_qty, math.ceil(avg * (lead + 30) + item.safety_stock - available))
        key = f"po:{item.id}:{date.today():%Y-%m-%d}"
        if ctx.session.scalar(select(PurchaseOrder.id).where(PurchaseOrder.idempotency_key == key)):
            continue
        total = (item.unit_cost * qty).quantize(Decimal("0.01"))
        po = PurchaseOrder(tenant_id=ctx.tenant_id, supplier_id=supplier.id, idempotency_key=key, total=total,
                           lines=[{"product_id": product.id, "sku": product.sku, "quantity": qty,
                                   "unit_cost": str(item.unit_cost)}],
                           rationale={"avg_daily_sales": round(avg, 2), "lead_time_days": lead,
                                      "safety_stock": item.safety_stock, "reorder_point": rop, "available": available,
                                      "formula": "reorder point = avg daily sales × lead time + safety stock"})
        ctx.session.add(po)
        ctx.session.flush()
        ctx.request_approval("purchase_order.send", f"Order {qty} × {product.sku} from {supplier.name} (${total}); "
                             f"available {available} ≤ reorder point {rop}", payload={"po_id": po.id},
                             amount_usd=total, key=f"po:{po.id}",
                             on_approve={"type": "po.send", "agent": "inventory", "payload": {"po_id": po.id}})
        drafted += 1
    return {"purchase_orders": drafted}


@handles("po.send", "inventory")
def send_po(ctx: AgentContext) -> dict:
    ctx.require_authorization("purchase_order.send")
    po = ctx.owned(PurchaseOrder, ctx.payload["po_id"])
    if po.status != "draft":
        return {"already": po.status}
    supplier = ctx.owned(Supplier, po.supplier_id)
    if supplier.contact_email:
        lines = "\n".join(f"- {ln['sku']}: {ln['quantity']} @ ${ln['unit_cost']}" for ln in po.lines)
        ctx.mailer.send(supplier.contact_email, f"Purchase order {po.id[:8].upper()}",
                        f"Please supply:\n{lines}\nTotal ${po.total}\n\n{ctx.tenant.imprint or ctx.tenant.name}")
    po.status = "sent"
    for ln in po.lines:
        item = ctx.session.scalar(select(InventoryItem).where(InventoryItem.tenant_id == ctx.tenant_id,
                                                              InventoryItem.product_id == ln["product_id"]))
        item.on_order += int(ln["quantity"])
    return {"sent": po.id}


# ---------------------------------------------------------------------------------------------- sales
@handles("sales.reconcile", "analytics")
def reconcile_shopify(ctx: AgentContext) -> dict:
    """Turn Shopify order lines into daily sales metrics (idempotent per order line)."""
    rows = 0
    for order in ctx.session.scalars(select(Order).where(Order.tenant_id == ctx.tenant_id, Order.channel == "shopify")):
        lines = list(ctx.session.scalars(select(OrderLine).where(OrderLine.order_id == order.id)))
        gross_order = sum((ln.unit_price * ln.quantity for ln in lines), Decimal(0)) or Decimal(1)
        fees = order.fees or (order.subtotal - order.discounts) * SHOPIFY_FEE_RATE + SHOPIFY_FEE_FIXED
        for ln in lines:
            ref = f"line:{ln.id}"
            m = ctx.session.scalar(select(SalesMetric).where(SalesMetric.tenant_id == ctx.tenant_id,
                                                             SalesMetric.source_ref == ref))
            product = ctx.owned(Product, ln.product_id)
            gross = ln.unit_price * ln.quantity
            share = gross / gross_order
            net = (gross - order.discounts * share - fees * share).quantize(Decimal("0.01"))
            refunds = (gross if ln.fulfillment == "refunded" or order.status == "refunded" else Decimal(0))
            if m is None:
                m = SalesMetric(tenant_id=ctx.tenant_id, day=order.placed_at.date(), channel="shopify", sku=ln.sku,
                                product_id=ln.product_id, story_ids=product.story_ids if product else [], source_ref=ref)
                ctx.session.add(m)
                rows += 1
            m.units, m.gross, m.net, m.refunds = ln.quantity, gross, net - refunds, refunds
            m.direct_cost = ln.print_cost or Decimal(0)
    return {"new_rows": rows}


@handles("royalty.import", "analytics")
def import_royalties(ctx: AgentContext) -> dict:
    imp = ctx.owned(RoyaltyImport, ctx.payload["import_id"])
    start = ctx.payload.get("period_start") or (f"{imp.period}-01" if len(imp.period) == 7 else imp.period)
    rows = parse_kdp_royalties(read_table(ctx.store.get(ctx.payload["storage_key"]), ctx.payload["ext"]),
                               date.fromisoformat(start))
    by_asin = {}
    for ls in ctx.session.scalars(select(MarketplaceListing).where(MarketplaceListing.tenant_id == ctx.tenant_id,
                                                                   MarketplaceListing.channel == "kdp",
                                                                   MarketplaceListing.external_id.is_not(None))):
        by_asin[ls.external_id.strip().upper()] = ctx.session.get(Product, ls.product_id)
    unmatched, n = [], 0
    for i, r in enumerate(rows):
        product = by_asin.get(r.asin_or_isbn.upper())
        if product is None:
            unmatched.append({"asin": r.asin_or_isbn, "title": r.title, "royalty": str(r.royalty)})
            continue
        ctx.session.add(SalesMetric(tenant_id=ctx.tenant_id, day=r.day, channel="kdp", sku=product.sku,
                                    product_id=product.id, story_ids=product.story_ids, units=r.units,
                                    gross=(r.list_price * r.units).quantize(Decimal("0.01")), net=r.royalty,
                                    direct_cost=Decimal(0),  # KDP deducts printing before paying the royalty
                                    source_ref=f"kdp:{imp.id}:{i}"))
        n += 1
    imp.rows, imp.unmatched = n, unmatched[:200]
    ctx.store.delete(ctx.payload["storage_key"])
    if unmatched:
        ctx.create_task("royalty_unmatched", f"{len(unmatched)} KDP royalty rows have no matching listing",
                        detail={"import_id": imp.id})
    return {"rows": n, "unmatched": len(unmatched)}


# ---------------------------------------------------------------------------------------------- performance
def category_action(units: float, margin_pct: float) -> str:
    if units < 50 or margin_pct < 25:
        return "Pause"
    if units >= 500 and margin_pct >= 70:
        return "Prioritize"
    if units >= 300 and margin_pct >= 60:
        return "Expand"
    if units >= 200 and margin_pct >= 60:
        return "Sequel"
    return "Investigate"


def performance(ctx: AgentContext, days: int = 30) -> dict:
    since = date.today() - timedelta(days=days)
    per_story: dict[str, dict] = defaultdict(lambda: {"units": 0, "gross": Decimal(0), "net": Decimal(0),
                                                      "direct": Decimal(0), "refunds": Decimal(0)})
    per_sku: dict[str, dict] = defaultdict(lambda: {"units": 0, "net": Decimal(0), "direct": Decimal(0)})
    for m in ctx.session.scalars(select(SalesMetric).where(SalesMetric.tenant_id == ctx.tenant_id, SalesMetric.day >= since)):
        per_sku[m.sku]["units"] += m.units
        per_sku[m.sku]["net"] += m.net
        per_sku[m.sku]["direct"] += m.direct_cost
        for sid in m.story_ids or []:
            k = len(m.story_ids)
            s = per_story[sid]
            s["units"] += m.units / k
            s["gross"] += m.gross / k
            s["net"] += m.net / k
            s["direct"] += m.direct_cost / k
            s["refunds"] += m.refunds / k
    ads: dict[str, Decimal] = defaultdict(Decimal)
    for c in ctx.session.scalars(select(MarketingCampaign).where(MarketingCampaign.tenant_id == ctx.tenant_id)):
        stories = {sid for pid in c.product_ids for sid in (ctx.session.get(Product, pid).story_ids or [])}
        for sid in stories:
            ads[sid] += c.spend_to_date / len(stories)
    stories, categories = [], defaultdict(lambda: {"units": 0.0, "net": Decimal(0), "direct": Decimal(0),
                                                   "contribution": Decimal(0), "stories": []})
    for sid, s in per_story.items():
        story = ctx.session.get(Story, sid)
        production = story_spend(ctx.session, sid)
        contribution = s["net"] - s["direct"] - production - ads[sid]
        margin = float((s["net"] - s["direct"]) / s["net"] * 100) if s["net"] else 0.0
        row = {"story_id": sid, "title": story.title, "category": story.category or "uncategorised",
               "units": round(s["units"], 1), "net": str(s["net"].quantize(Decimal("0.01"))),
               "direct_cost": str(s["direct"].quantize(Decimal("0.01"))), "production_cost": str(production.quantize(Decimal("0.01"))),
               "ad_spend": str(ads[sid].quantize(Decimal("0.01"))), "contribution": str(contribution.quantize(Decimal("0.01"))),
               "margin_pct": round(margin, 1)}
        stories.append(row)
        cat = categories[row["category"]]
        cat["units"] += s["units"]
        cat["net"] += s["net"]
        cat["direct"] += s["direct"]
        cat["contribution"] += contribution
        cat["stories"].append(sid)
    cats = []
    for name, c in categories.items():
        margin = float((c["net"] - c["direct"]) / c["net"] * 100) if c["net"] else 0.0
        monthly = c["units"] * 30 / days
        cats.append({"category": name, "monthly_units": round(monthly), "margin_pct": round(margin, 1),
                     "contribution": str(c["contribution"].quantize(Decimal("0.01"))),
                     "action": category_action(monthly, margin), "stories": c["stories"]})
    skus = [{"sku": k, "units": v["units"], "contribution_before_production": str((v["net"] - v["direct"]).quantize(Decimal("0.01")))}
            for k, v in per_sku.items()]
    return {"days": days, "stories": sorted(stories, key=lambda r: Decimal(r["contribution"]), reverse=True),
            "categories": sorted(cats, key=lambda r: r["monthly_units"], reverse=True), "skus": skus}


@handles("report.weekly", "analytics")
def weekly_report(ctx: AgentContext) -> dict:
    perf = performance(ctx)
    period = f"{utcnow():%G-W%V}"
    ideas, tasks, paused = 0, 0, 0
    for cat in perf["categories"]:
        if cat["action"] in ("Prioritize", "Expand", "Sequel"):
            for sid in cat["stories"][:2]:
                story = ctx.session.get(Story, sid)
                for title in story.sequel_ideas[:1]:
                    exists = ctx.session.scalar(select(StoryIdea.id).where(StoryIdea.tenant_id == ctx.tenant_id,
                                                                           StoryIdea.title == title))
                    if exists:
                        continue
                    ctx.session.add(StoryIdea(tenant_id=ctx.tenant_id, title=title, topic=cat["category"],
                                              premise=f"A new, original story continuing '{story.title}'.",
                                              age_band=story.age_band, franchise_id=story.franchise_id,
                                              sequel_of=story.id, origin="feedback",
                                              factors={}, score=0, band="feedback",
                                              evidence=[{"source": "sales", "metric": "monthly_units",
                                                         "value": cat["monthly_units"], "period": period},
                                                        {"source": "sales", "metric": "margin_pct",
                                                         "value": cat["margin_pct"], "period": period}],
                                              checks={"rights": [], "safety": []}))
                    ideas += 1
        elif cat["action"] == "Investigate":
            ctx.create_task("investigate_category", f"Investigate weak sales in '{cat['category']}'",
                            detail={"check": ["demand (trend data)", "marketing reach and creative",
                                              "product quality (reviews, refunds, returns)", "advertising cost per sale"],
                                    "monthly_units": cat["monthly_units"], "margin_pct": cat["margin_pct"]})
            tasks += 1
        elif cat["action"] == "Pause":
            for c in ctx.session.scalars(select(MarketingCampaign).where(MarketingCampaign.tenant_id == ctx.tenant_id,
                                                                         MarketingCampaign.status == "active")):
                stories = {sid for pid in c.product_ids for sid in (ctx.session.get(Product, pid).story_ids or [])}
                if stories & set(cat["stories"]):
                    c.status = "paused"
                    paused += 1
                    ctx.create_task("pause_campaign", f"Pause '{c.name}' in {c.channel} (category '{cat['category']}' "
                                    "paused by the weekly report)")
    for row in perf["stories"]:
        story = ctx.session.get(Story, row["story_id"])
        if story.state == "MONITORING":
            pipeline.try_advance(ctx.session, story, "OPTIMIZATION", f"agent:{ctx.agent}")
    existing = ctx.session.scalar(select(Report).where(Report.tenant_id == ctx.tenant_id,
                                                       Report.kind == "weekly_performance", Report.period == period))
    if existing:
        existing.body = perf
    else:
        ctx.session.add(Report(tenant_id=ctx.tenant_id, kind="weekly_performance", period=period, body=perf))
    return {"categories": len(perf["categories"]), "feedback_ideas": ideas, "investigations": tasks,
            "campaigns_paused": paused}


# ---------------------------------------------------------------------------------------------- campaigns
CHILD_AUDIENCE = ("child", "children", "kids", "kid ", "toddler", "preschooler", "under 13", "teen")


def audience_problem(audience: dict) -> str | None:
    if int(audience.get("min_age", 18)) < 18:
        return "ads may target adults only (minimum age 18)"
    text = " ".join(str(v).lower() for v in audience.get("interests", []) + [audience.get("description", "")])
    for word in CHILD_AUDIENCE:
        if word in text and "parent" not in text and "educator" not in text and "teacher" not in text:
            return f"audience '{word.strip()}' targets children; describe the adults (parents, educators, gift buyers)"
    return None


@handles("campaign.draft", "marketing")
def draft_campaign(ctx: AgentContext) -> dict:
    c = ctx.owned(MarketingCampaign, ctx.payload["campaign_id"])
    product = ctx.owned(Product, c.product_ids[0])
    story = ctx.owned(Story, product.story_ids[0]) if product.story_ids else None
    c.creative = {**ctx.llm.campaign_copy({"title": product.title, "age_band": story.age_band if story else "3-6"},
                                          c.channel), **(c.creative or {})}
    c.utm_campaign = c.utm_campaign or f"{c.channel}-{product.sku}".lower()[:80]
    c.status = "pending_approval"
    ctx.request_approval("campaign.launch", f"Launch '{c.name}' on {c.channel}: ${c.daily_budget}/day, total "
                         f"${c.total_budget}, audience {c.audience}", payload={"campaign_id": c.id},
                         amount_usd=c.total_budget, key=f"campaign:{c.id}",
                         on_approve={"type": "campaign.launch", "agent": "marketing", "payload": {"campaign_id": c.id}})
    return {"campaign": c.id}


@handles("campaign.launch", "marketing")
def launch_campaign(ctx: AgentContext) -> dict:
    """Records the approved campaign. Ad platforms are configured by a person with the exact settings below (no
    ad-platform write access in the MVP); spend is imported daily and stops at the total budget."""
    ctx.require_authorization("campaign.launch")
    c = ctx.owned(MarketingCampaign, ctx.payload["campaign_id"])
    c.status = "active"
    c.starts_on = c.starts_on or date.today()
    ctx.create_task("campaign_setup", f"Create '{c.name}' in {c.channel} with the approved settings",
                    detail={"daily_budget": str(c.daily_budget), "total_budget": str(c.total_budget),
                            "audience": c.audience, "creative": c.creative, "utm_campaign": c.utm_campaign,
                            "never": "do not target children or use child-directed placements"})
    return {"active": c.id}


@handles("retention.sweep", "analytics")
def retention_sweep(ctx: AgentContext) -> dict:
    """Erase buyer emails and shipping addresses once orders are old enough (refund and chargeback windows past)."""
    cutoff = utcnow() - timedelta(days=int((ctx.tenant.settings or {}).get("order_pii_days", 400)))
    n = 0
    for o in ctx.session.scalars(select(Order).where(Order.tenant_id == ctx.tenant_id, Order.erased_at.is_(None),
                                                     Order.placed_at < cutoff)):
        o.buyer_email, o.shipping, o.erased_at = None, {}, utcnow()
        n += 1
    return {"erased": n}
