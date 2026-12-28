"""Master orchestrator, market research, lead discovery, strategy, content, creative, SEO, social and paid ads."""

from __future__ import annotations

import csv
import io
from decimal import Decimal

from sqlalchemy import func, select

from mktflow import queue as q
from mktflow.agents.base import AgentContext, handles
from mktflow.integrations.leaddata import LeadDataUnavailable
from mktflow.models import (
    Asset,
    Campaign,
    ContentItem,
    Event,
    Keyword,
    Lead,
    ResearchNote,
    Sequence,
    Spend,
    utcnow,
)
from mktflow.services import business, claims, contacts, creative, economics, privacy


# ---------------------------------------------------------------------------------------------- master
@handles("campaign.launch", "master")
def launch(ctx: AgentContext) -> dict:
    """Runs only with an approved launch: activates the campaign and dispatches each channel's first step."""
    ctx.require_authorization("campaign.launch")
    c = ctx.campaign()
    if c is None:
        raise q.PermanentError("campaign not found")
    if ctx.paused():
        raise q.PermanentError(ctx.paused())
    if c.status not in ("approved", "paused"):
        raise q.PermanentError(f"campaign is {c.status}")
    c.status = "active"
    started = []
    for seq in ctx.session.scalars(select(Sequence).where(Sequence.campaign_id == c.id, Sequence.status == "approved")):
        ctx.enqueue("outreach.enroll", "email_outreach", {"sequence_id": seq.id}, key=f"enroll:{seq.id}", campaign_id=c.id)
        started.append(f"sequence {seq.name}")
    if any(ch.endswith("_ads") for ch in c.channels):
        ctx.enqueue("ads.prepare", "paid_ads", {"campaign_id": c.id}, key=f"ads-prepare:{c.id}", campaign_id=c.id)
        started.append("ads export")
    ctx.audit("campaign.launched", "campaign", c.id, channels=c.channels)
    return {"status": "active", "started": started}


@handles("campaign.pause", "master")
def pause_campaign(ctx: AgentContext) -> dict:
    c = ctx.campaign()
    if c is None:
        raise q.PermanentError("campaign not found")
    if c.status in ("active", "approved"):
        c.status, c.paused_reason = "paused", ctx.payload.get("reason", "paused")[:300]
        ctx.audit("campaign.paused", "campaign", c.id, reason=c.paused_reason)
        ctx.notify("campaign_paused", "team", f"Campaign {c.name} paused: {c.paused_reason}", key=f"paused:{c.id}:{utcnow():%Y%m%d%H}",
                   campaign_id=c.id)
    return {"status": c.status}


@handles("privacy.retention", "master")
def retention(ctx: AgentContext) -> dict:
    ctx.decide("privacy.retention")
    n = 0
    for c in privacy.retention_candidates(ctx.session, ctx.tenant_id, ctx.settings.contact_retention_days):
        privacy.delete_contact(ctx.session, c, f"agent:{ctx.agent}", "no activity within the retention period")
        n += 1
    m = privacy.purge_messages(ctx.session, ctx.tenant_id, ctx.settings.message_retention_days)
    return {"contacts_deleted": n, "messages_purged": m}


# ---------------------------------------------------------------------------------------------- market research
@handles("research.brief", "market_research")
def research_brief(ctx: AgentContext) -> dict:
    """Organize the team's research notes (with sources) into a positioning brief. No browsing; stays unverified."""
    ctx.decide("research.brief")
    notes = list(ctx.session.scalars(select(ResearchNote).where(ResearchNote.tenant_id == ctx.tenant_id,
                                                                ResearchNote.kind != "positioning")
                                     .order_by(ResearchNote.created_at.desc()).limit(30)))
    if not notes:
        raise q.PermanentError("add research notes with their sources first")
    out = ctx.llm.research_summary(business.facts_for_model(ctx.tenant),
                                   [{"title": n.title, "text": n.body, "source": ", ".join(n.sources or [])} for n in notes])
    body = f"{out['summary']}\n\n## Positioning\n{out['positioning']}\n\n## Open questions\n" + "\n".join(f"- {x}" for x in out["open_questions"])
    sources = sorted({s for n in notes for s in (n.sources or [])})
    note = ResearchNote(tenant_id=ctx.tenant_id, kind="positioning", title=f"Research brief {utcnow():%Y-%m-%d}", body=body,
                        sources=sources, verified=False, created_by=f"agent:{ctx.agent}")
    ctx.session.add(note)
    ctx.session.flush()
    return {"note_id": note.id, "sources": len(sources)}


# ---------------------------------------------------------------------------------------------- lead discovery
@handles("leads.import", "lead_discovery")
def leads_import(ctx: AgentContext) -> dict:
    ctx.decide("leads.import")
    data = ctx.store.get(ctx.payload["document_key"])
    try:
        rep = contacts.import_csv(ctx.session, ctx.tenant_id, data, source=ctx.payload["source"], basis=ctx.payload["basis"],
                                  consent_text=ctx.payload.get("consent_text"))
    except contacts.ImportRefused as e:
        raise q.PermanentError(str(e)) from e
    made = _leads_for(ctx, rep.contact_ids, source="import", campaign_id=ctx.payload.get("campaign_id") or ctx.job.campaign_id)
    ctx.audit("leads.imported", "import", None, created=rep.created, merged=rep.merged, suppressed=rep.suppressed,
              errors=len(rep.errors), source=ctx.payload["source"])
    return {"created": rep.created, "merged": rep.merged, "suppressed": rep.suppressed, "errors": rep.errors[:20], "leads": made}


def _leads_for(ctx: AgentContext, contact_ids: list[str], *, source: str, campaign_id: str | None) -> int:
    from mktflow.models import Contact

    made = 0
    for cid in dict.fromkeys(contact_ids):
        c = ctx.owned(Contact, cid)
        if c is None:
            continue
        lead = ctx.session.scalar(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.contact_id == cid,
                                                     Lead.stage.not_in(["closed_won", "closed_lost", "retention"])))
        if lead is None:
            lead = Lead(tenant_id=ctx.tenant_id, contact_id=cid, account_id=c.account_id, source=source, campaign_id=campaign_id,
                        stage="discovered")
            ctx.session.add(lead)
            ctx.session.flush()
            made += 1
        ctx.enqueue("lead.score", "qualification", {"lead_id": lead.id}, key=f"score:{lead.id}:{utcnow():%Y%m%d%H%M}")
    return made


@handles("leads.discover", "lead_discovery")
def leads_discover(ctx: AgentContext) -> dict:
    """Companies and contacts from a contracted lead data provider, matching the business's ICP."""
    ctx.decide("leads.enrich")
    from mktflow import providers

    provider = providers.lead_data_for(ctx.settings)
    icp = (ctx.tenant.profile or {}).get("icp") or {}
    try:
        found = provider.search(icp, int(ctx.payload.get("limit", 25)))
    except LeadDataUnavailable as e:
        raise q.PermanentError(str(e)) from e
    rep = contacts.ImportReport()
    source = f"provider:{provider.name}"
    for co in found:
        signals = [s for s in co.get("signals", []) if s.get("source")]
        for person in co.get("contacts", []):
            try:
                contacts.upsert_contact(ctx.session, ctx.tenant_id, {**person, "company": co["name"], "domain": co.get("domain"),
                                                                     "industry": co.get("industry"), "employees": str(co.get("employees") or ""),
                                                                     "locations": str(co.get("locations") or ""), "region": co.get("region"),
                                                                     "signals": signals},
                                        source=source, basis="legitimate_interest_b2b", report=rep)
            except ValueError as e:
                rep.errors.append({"company": co.get("name"), "error": str(e)[:200]})
    made = _leads_for(ctx, rep.contact_ids, source="outbound", campaign_id=ctx.payload.get("campaign_id") or ctx.job.campaign_id)
    return {"companies": len(found), "contacts": rep.created + rep.merged, "suppressed": rep.suppressed, "leads": made}


# ---------------------------------------------------------------------------------------------- strategy
@handles("strategy.plan", "strategy")
def strategy_plan(ctx: AgentContext) -> dict:
    """ICP, messages, channels and experiments from the model; the budget split is deterministic and within caps."""
    ctx.decide("strategy.plan")
    c = ctx.campaign()
    if c is None:
        raise q.PermanentError("campaign not found")
    t = ctx.tenant
    allowed = (t.profile or {}).get("channels_enabled") or []
    plan = ctx.llm.strategy_plan(business.facts_for_model(t), {"objective": c.objective, "offer": c.offer, "kind": c.kind,
                                                                "hypothesis": c.hypothesis}, allowed)
    channels = c.channels or plan["channels"]
    caps = {k: float(v) for k, v in ((t.budgets or {}).get("channels") or {}).items()}
    plan["budget_split"] = economics.split_budget(Decimal(str(c.budget_cap or 0)), caps, [ch for ch in channels if ch in caps])
    plan["generated_at"] = utcnow().isoformat()
    c.plan, c.channels = plan, channels
    if not c.hypothesis and plan["experiments"]:
        c.hypothesis = plan["experiments"][0]["hypothesis"]
    return {"channels": channels, "experiments": len(plan["experiments"])}


# ---------------------------------------------------------------------------------------------- content
def _check(ctx: AgentContext, text: str) -> dict:
    t = ctx.tenant
    return claims.check(text, claims=business.approved_claims(ctx.session, ctx.tenant_id), offer_prices=business.offer_prices(t),
                        regulated=bool((t.compliance or {}).get("regulated")))


@handles("content.draft", "content")
def content_draft(ctx: AgentContext) -> dict:
    ctx.decide("content.draft")
    t = ctx.tenant
    kind = ctx.payload["kind"]
    c = ctx.campaign()
    brief = {"topic": ctx.payload.get("topic") or (c.objective if c else None), "cta": ctx.payload.get("cta"),
             "keyword": ctx.payload.get("keyword"), "intent": ctx.payload.get("intent"),
             "offer": business.offer(t, c.offer if c else ctx.payload.get("offer")), "audience": c.audience if c else None,
             "messages": (c.plan or {}).get("messages") if c else None}
    facts = [f for f in ctx.payload.get("facts", []) if f.get("text") and f.get("source")]
    claim_list = business.approved_claims(ctx.session, ctx.tenant_id)
    out = ctx.llm.draft(kind, business.facts_for_model(t), brief, facts, claim_list)
    text = "\n".join(x for x in (out["subject"], out["title"] if kind != "email" else None, out["body"]) if x)
    item = ContentItem(tenant_id=ctx.tenant_id, campaign_id=c.id if c else None, kind=kind, channel=ctx.payload.get("channel"),
                       title=out["title"], body=out["body"], status="draft", claims_check=_check(ctx, text),
                       data={k: v for k, v in {"subject": out["subject"], "cta": out["cta"], "hashtags": out["hashtags"],
                                                "keyword": brief["keyword"], "slug": ctx.payload.get("slug")}.items() if v},
                       created_by=f"agent:{ctx.agent}")
    ctx.session.add(item)
    ctx.session.flush()
    return {"content_id": item.id, "claims_ok": item.claims_check["ok"]}


@handles("content.publish", "content")
def content_publish(ctx: AgentContext) -> dict:
    """Publishes approved content that has no channel step of its own (landing pages, articles). Needs the approval."""
    ctx.require_authorization("content.publish")
    item = ctx.owned(ContentItem, ctx.payload["content_id"])
    if item is None or item.status != "approved":
        raise q.PermanentError("only approved content is published")
    if ctx.paused():
        raise q.PermanentError(ctx.paused())
    item.status, item.published_at = "published", utcnow()
    ctx.audit("content.published", "content", item.id, kind=item.kind)
    return {"status": "published"}


# ---------------------------------------------------------------------------------------------- creative
@handles("creative.render", "creative")
def creative_render(ctx: AgentContext) -> dict:
    ctx.decide("creative.render")
    t = ctx.tenant
    brand = (t.profile or {}).get("brand") or {}
    headline, subline = ctx.payload["headline"][:120], (ctx.payload.get("subline") or "")[:200]
    check = _check(ctx, f"{headline}. {subline}")
    if not check["ok"]:
        raise q.PermanentError("headline needs approved claims: " + "; ".join(f["issue"] for f in check["findings"][:3]))
    fmt = ctx.payload.get("format", "landscape")
    label = ctx.payload.get("label")
    png = creative.card(headline=headline, subline=subline, business=t.name, primary=brand.get("primary_color", "#1f2937"),
                        accent=brand.get("accent_color", "#14b8a6"), fmt=fmt, label=label)
    c = ctx.campaign()
    version = (ctx.session.scalar(select(func.max(Asset.version)).where(Asset.tenant_id == ctx.tenant_id, Asset.title == headline)) or 0) + 1
    asset = Asset(tenant_id=ctx.tenant_id, campaign_id=c.id if c else None, kind="image", title=headline, storage_key="",
                  media_type="image/png", origin="generated", label=label, version=version, created_by=f"agent:{ctx.agent}",
                  provenance={"template": f"card/{fmt}", "inputs": {"headline": headline, "subline": subline},
                              "tool": "mktflow.services.creative", "colors": [brand.get("primary_color"), brand.get("accent_color")]})
    ctx.session.add(asset)
    ctx.session.flush()
    asset.storage_key = ctx.store.put(f"{ctx.tenant_id}/assets/{asset.id}.png", png)
    return {"asset_id": asset.id, "version": version}


# ---------------------------------------------------------------------------------------------- SEO
@handles("seo.brief", "seo")
def seo_brief(ctx: AgentContext) -> dict:
    ctx.decide("seo.brief")
    kw = ctx.owned(Keyword, ctx.payload["keyword_id"])
    if kw is None:
        raise q.PermanentError("keyword not found")
    ctx.payload.update({"kind": "seo_brief", "keyword": kw.keyword, "intent": kw.intent or "informational",
                        "topic": f"Article: {kw.keyword}"})
    return content_draft(ctx)


@handles("seo.import", "seo")
def seo_import(ctx: AgentContext) -> dict:
    """Keyword research or position exports (Semrush, Ahrefs, Search Console CSV): keyword, volume, difficulty,
    intent, url, position."""
    data = ctx.store.get(ctx.payload["document_key"]).decode("utf-8-sig", "replace")
    n = 0
    for row in csv.DictReader(io.StringIO(data)):
        row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        word = (row.get("keyword") or row.get("query") or "").lower()[:200]
        if not word:
            continue
        kw = ctx.session.scalar(select(Keyword).where(Keyword.tenant_id == ctx.tenant_id, Keyword.keyword == word))
        if kw is None:
            kw = Keyword(tenant_id=ctx.tenant_id, keyword=word, source=ctx.payload.get("source", "import"), position_history=[])
            ctx.session.add(kw)
        for f, cast in (("volume", int), ("difficulty", int)):
            if row.get(f, "").replace(",", "").isdigit():
                setattr(kw, f, cast(row[f].replace(",", "")))
        kw.intent = row.get("intent") or kw.intent
        kw.target_url = row.get("url") or row.get("page") or kw.target_url
        pos = row.get("position")
        if pos:
            try:
                kw.position = float(pos)
                kw.position_history = [*(kw.position_history or [])[-51:], {"on": utcnow().date().isoformat(), "position": kw.position}]
            except ValueError:
                pass
        n += 1
    return {"keywords": n}


# ---------------------------------------------------------------------------------------------- social
@handles("social.publish_due", "social")
def social_publish_due(ctx: AgentContext) -> dict:
    """Approved posts whose time has come. Without a connected publishing API the post is marked ready for a person to
    post (with its tracked link); with one, it is posted and the reference recorded."""
    if ctx.paused():
        return {"skipped": ctx.paused()}
    n = 0
    for item in ctx.session.scalars(select(ContentItem).where(ContentItem.tenant_id == ctx.tenant_id, ContentItem.kind == "social_post",
                                                              ContentItem.status == "scheduled", ContentItem.scheduled_at <= utcnow())):
        c = ctx.session.get(Campaign, item.campaign_id) if item.campaign_id else None
        if c is not None and c.status != "active":
            continue
        item.status, item.published_at = "published", utcnow()
        item.external_ref = item.external_ref or "manual: ready to post"
        ctx.notify("post_ready", "team", f"Post ready: {item.title[:80]}", key=f"post:{item.id}", campaign_id=item.campaign_id,
                   detail={"content_id": item.id, "channel": item.channel})
        n += 1
    return {"published": n}


# ---------------------------------------------------------------------------------------------- paid ads
@handles("ads.prepare", "paid_ads")
def ads_prepare(ctx: AgentContext) -> dict:
    """A platform-ready campaign spec (budget within the approved cap, approved ad copy, tracking parameters) for a
    person to load into Google, Meta or LinkedIn Ads. The platform never logs into ad accounts or pays."""
    c = ctx.campaign()
    if c is None or c.status != "active":
        raise q.PermanentError("campaign not active")
    ads = list(ctx.session.scalars(select(ContentItem).where(ContentItem.campaign_id == c.id, ContentItem.kind == "ad",
                                                             ContentItem.status == "approved")))
    split = (c.plan or {}).get("budget_split") or {}
    base = (ctx.tenant.profile or {}).get("website") or ctx.settings.public_base_url
    spec = {"campaign": c.name, "code": c.code, "total_cap": str(c.budget_cap), "daily_cap": str(c.daily_cap or ""),
            "channels": {ch: {"budget": split.get(ch), "ads": [{"headline": a.title, "text": a.body} for a in ads],
                              "final_url": f"{base}?utm_source={ch}&utm_medium=paid&utm_campaign={c.code}"}
                         for ch in c.channels if ch.endswith("_ads")}}
    item = ContentItem(tenant_id=ctx.tenant_id, campaign_id=c.id, kind="ad", channel="spec", title=f"Ads spec: {c.name}",
                       body="Load into the ad platforms; caps above are the approved maximums.", data={"spec": spec},
                       status="approved", claims_check={"ok": True, "findings": [], "used_claims": []},
                       created_by=f"agent:{ctx.agent}", approved_by="derived from approved ads")
    ctx.session.add(item)
    return {"channels": list(spec["channels"]), "ads": len(ads)}


@handles("spend.guard", "paid_ads")
def spend_guard(ctx: AgentContext) -> dict:
    """Pause any campaign at or over its cap (total or today's), and the business at its monthly total."""
    ctx.decide("spend.guard")
    today = utcnow().date()
    paused = []
    for c in ctx.session.scalars(select(Campaign).where(Campaign.tenant_id == ctx.tenant_id, Campaign.status == "active")):
        total = ctx.session.scalar(select(func.coalesce(func.sum(Spend.amount), 0)).where(Spend.campaign_id == c.id)) or 0
        day = ctx.session.scalar(select(func.coalesce(func.sum(Spend.amount), 0)).where(Spend.campaign_id == c.id, Spend.day == today)) or 0
        reason = None
        if c.budget_cap and Decimal(str(total)) >= c.budget_cap:
            reason = f"spend {Decimal(str(total)):.2f} reached the cap {c.budget_cap:.2f}"
        elif c.daily_cap and Decimal(str(day)) >= c.daily_cap:
            reason = f"today's spend {Decimal(str(day)):.2f} reached the daily cap {c.daily_cap:.2f}"
        if reason:
            c.status, c.paused_reason = "paused", reason
            ctx.session.add(Event(tenant_id=ctx.tenant_id, type="campaign.budget_exceeded", campaign_code=c.code,
                                  idempotency_key=f"budget-exceeded:{c.id}:{today}", occurred_at=utcnow(), data={"reason": reason}))
            ctx.notify("budget_exceeded", "team", f"{c.name} paused: {reason}", key=f"cap:{c.id}:{today}", campaign_id=c.id)
            ctx.audit("campaign.paused", "campaign", c.id, reason=reason)
            paused.append(c.id)
    month = today.replace(day=1)
    total_cap = Decimal(str((ctx.tenant.budgets or {}).get("monthly_total") or 0))
    spent = Decimal(str(ctx.session.scalar(select(func.coalesce(func.sum(Spend.amount), 0)).where(
        Spend.tenant_id == ctx.tenant_id, Spend.day >= month)) or 0))
    if total_cap and spent >= total_cap and not ctx.tenant.paused:
        ctx.tenant.paused, ctx.tenant.paused_reason = True, f"monthly marketing budget reached ({spent:.2f} of {total_cap:.2f})"
        ctx.notify("budget_exceeded", "team", ctx.tenant.paused_reason, key=f"business-cap:{month}")
        ctx.audit("business.paused", "tenant", ctx.tenant_id, reason=ctx.tenant.paused_reason)
    elif total_cap and spent >= Decimal("0.8") * total_cap:
        ctx.notify("budget_80", "team", f"Marketing spend at {spent / total_cap:.0%} of the monthly budget", key=f"budget80:{month}")
    return {"paused": paused}


@handles("ads.spend_import", "paid_ads")
def spend_import(ctx: AgentContext) -> dict:
    """Spend exports from ad platforms (CSV: date, channel, campaign_code, amount, impressions, clicks)."""
    data = ctx.store.get(ctx.payload["document_key"]).decode("utf-8-sig", "replace")
    codes = {c.code: c.id for c in ctx.session.scalars(select(Campaign).where(Campaign.tenant_id == ctx.tenant_id))}
    n, errors = 0, []
    from datetime import date

    for line, row in enumerate(csv.DictReader(io.StringIO(data)), start=2):
        row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        try:
            day = date.fromisoformat(row["date"])
            amount = Decimal(row["amount"].replace("$", "").replace(",", ""))
            if amount < 0:
                raise ValueError("negative amount")
        except (KeyError, ValueError, ArithmeticError) as e:
            errors.append({"line": line, "error": str(e)[:120]})
            continue
        cid = codes.get(row.get("campaign_code"))
        ch = row.get("channel") or "other"
        sp = ctx.session.scalar(select(Spend).where(Spend.tenant_id == ctx.tenant_id, Spend.campaign_id == cid, Spend.channel == ch,
                                                    Spend.day == day, Spend.source == "import"))
        if sp is None:
            sp = Spend(tenant_id=ctx.tenant_id, campaign_id=cid, channel=ch, day=day, source="import", amount=amount)
            ctx.session.add(sp)
        sp.amount = amount
        sp.impressions = int(row["impressions"]) if row.get("impressions", "").isdigit() else None
        sp.clicks = int(row["clicks"]) if row.get("clicks", "").isdigit() else None
        n += 1
    ctx.session.flush()
    ctx.enqueue("spend.guard", "paid_ads", {}, key=f"spend-guard:import:{ctx.job.id}")
    return {"rows": n, "errors": errors[:20]}

