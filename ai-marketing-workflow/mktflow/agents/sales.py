"""Email outreach, qualification, sales and CRM, product events, analytics and monitoring."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from mktflow import queue as q
from mktflow.agents.base import AgentContext, handles
from mktflow.models import (
    PIPELINE,
    Account,
    Approval,
    ApprovalStatus,
    Campaign,
    Contact,
    ContentItem,
    Enrollment,
    Event,
    Job,
    JobStatus,
    Lead,
    Meeting,
    Message,
    Proposal,
    Recommendation,
    Sequence,
    Subscription,
    Touch,
    utcnow,
)
from mktflow.services import analytics, business, contacts, outreach, proposals, scoring


def set_stage(lead: Lead, stage: str) -> None:
    """Move forward through the pipeline (never backwards automatically, except to closed_lost)."""
    if stage not in PIPELINE:
        return
    order = {s: i for i, s in enumerate(PIPELINE)}
    if stage == "closed_lost" or order[stage] > order.get(lead.stage, 0):
        lead.stage, lead.stage_changed_at = stage, utcnow()
        if stage in ("closed_won", "closed_lost"):
            lead.closed_at = utcnow()


# ---------------------------------------------------------------------------------------------- email outreach
def _audience(ctx: AgentContext, campaign: Campaign) -> list[Contact]:
    """Contacts the campaign's audience selector picks: active, lawful basis allowed, not suppressed, scored band."""
    a = campaign.audience or {}
    stmt = select(Contact).where(Contact.tenant_id == ctx.tenant_id, Contact.status == "active", Contact.email.is_not(None))
    bases = set(a.get("lawful_bases") or contacts.MARKETING_BASES) & contacts.MARKETING_BASES
    if ctx.tenant.mode == "b2c" or ctx.tenant.profile.get("consent_only"):
        bases &= {"consent", "existing_customer"}  # consumers: opted-in or customers only
    stmt = stmt.where(Contact.lawful_basis.in_(sorted(bases)))
    if a.get("regions"):
        stmt = stmt.where(Contact.region.in_(a["regions"]))
    if a.get("source"):
        stmt = stmt.where(Contact.source == a["source"])
    out = []
    bands = set(a.get("bands") or [])
    for c in ctx.session.scalars(stmt.limit(int(a.get("max_contacts", 500)))):
        if contacts.is_suppressed(ctx.session, ctx.tenant_id, c.email):
            continue
        lead = ctx.session.scalar(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.contact_id == c.id)
                                  .order_by(Lead.created_at.desc()))
        if bands and (lead is None or lead.band not in bands):
            continue
        if lead is not None and lead.stage in ("closed_won", "closed_lost", "retention"):
            continue
        out.append(c)
    return out


@handles("outreach.enroll", "email_outreach")
def enroll(ctx: AgentContext) -> dict:
    seq = ctx.owned(Sequence, ctx.payload["sequence_id"])
    if seq is None or seq.status not in ("approved", "active"):
        raise q.PermanentError("sequence not approved")
    campaign = ctx.owned(Campaign, seq.campaign_id)
    if campaign is None or campaign.status != "active":
        raise q.PermanentError("campaign not active")
    n = 0
    for c in _audience(ctx, campaign):
        if ctx.session.scalar(select(Enrollment.id).where(Enrollment.sequence_id == seq.id, Enrollment.contact_id == c.id)):
            continue
        lead = ctx.session.scalar(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.contact_id == c.id).order_by(Lead.created_at.desc()))
        if lead is None:
            lead = Lead(tenant_id=ctx.tenant_id, contact_id=c.id, account_id=c.account_id, source="outbound", campaign_id=campaign.id)
            ctx.session.add(lead)
            ctx.session.flush()
        lead.campaign_id = lead.campaign_id or campaign.id
        set_stage(lead, "outreach_approved")
        ctx.session.add(Enrollment(tenant_id=ctx.tenant_id, sequence_id=seq.id, contact_id=c.id, lead_id=lead.id, step=0,
                                   next_send_at=utcnow()))
        n += 1
    seq.status = "active"
    return {"enrolled": n}


@handles("outreach.approve_sequence", "email_outreach")
def approve_sequence(ctx: AgentContext) -> dict:
    """Runs with the manager's approval: the sequence becomes usable; enrollment starts now if the campaign is live,
    otherwise at launch."""
    ctx.require_authorization("outreach.sequence")
    seq = ctx.owned(Sequence, ctx.payload["sequence_id"])
    if seq is None:
        raise q.PermanentError("sequence not found")
    seq.status = "approved"
    campaign = ctx.owned(Campaign, seq.campaign_id)
    if campaign is not None and campaign.status == "active":
        ctx.enqueue("outreach.enroll", "email_outreach", {"sequence_id": seq.id}, key=f"enroll:{seq.id}:{ctx.job.id}", campaign_id=campaign.id)
    return {"status": "approved"}


@handles("outreach.send_due", "email_outreach")
def send_due(ctx: AgentContext) -> dict:
    """Send due steps of approved sequences, within limits. Stops (never skips ahead) when a rule says no."""
    t = ctx.tenant
    if ctx.paused():
        return {"skipped": ctx.paused()}
    sent, held = 0, {}
    due = list(ctx.session.scalars(select(Enrollment).where(Enrollment.tenant_id == ctx.tenant_id, Enrollment.status == "active",
                                                            Enrollment.next_send_at <= utcnow()).order_by(Enrollment.next_send_at).limit(200)))
    for e in due:
        seq = ctx.session.get(Sequence, e.sequence_id)
        campaign = ctx.session.get(Campaign, seq.campaign_id)
        contact = ctx.session.get(Contact, e.contact_id)
        try:
            outreach.check_sendable(ctx.session, t, campaign, seq, contact)
        except outreach.NotSendable as ns:
            reason = str(ns)
            if reason.startswith(("suppressed", "contact ")):
                e.status, e.stop_reason, e.next_send_at = "stopped", "suppressed", None
            held[reason] = held.get(reason, 0) + 1
            if "limit" in reason:
                break
            continue
        step = (seq.steps or [])[e.step] if e.step < len(seq.steps or []) else None
        item = ctx.owned(ContentItem, step["content_id"]) if step else None
        if item is None or item.status not in ("approved", "published") or item.kind != "email":
            e.status, e.stop_reason, e.next_send_at = "stopped", "manual", None
            held["step content not approved"] = held.get("step content not approved", 0) + 1
            continue
        account = ctx.session.get(Account, contact.account_id) if contact.account_id else None
        msg = outreach.render(t, contact, account, item.data.get("subject") or item.title, item.body, outreach.reason_for(contact, t))
        mid = ctx.mail.send(contact.email, msg["subject"], msg["body"], key=f"seq:{e.id}:{e.step}", sender=msg["sender"],
                            reply_to=msg["reply_to"], headers=msg["headers"])
        ctx.session.add(Message(tenant_id=ctx.tenant_id, contact_id=contact.id, enrollment_id=e.id, campaign_id=campaign.id,
                                content_id=item.id, direction="out", subject=msg["subject"], body=msg["body"], status="sent",
                                provider_id=mid))
        ctx.session.add(Touch(tenant_id=ctx.tenant_id, contact_id=contact.id, campaign_code=campaign.code,
                              channel="email", kind="send"))
        lead = ctx.session.get(Lead, e.lead_id) if e.lead_id else None
        if lead is not None:
            set_stage(lead, "contacted")
        e.step += 1
        if e.step >= len(seq.steps):
            e.status, e.next_send_at = "completed", None
        else:
            e.next_send_at = utcnow() + timedelta(days=max(1, int(seq.steps[e.step].get("delay_days", 3))))
        sent += 1
    ctx.session.flush()
    return {"sent": sent, "held": held}


def stop_contact(ctx: AgentContext, contact: Contact, reason: str) -> int:
    n = 0
    for e in ctx.session.scalars(select(Enrollment).where(Enrollment.contact_id == contact.id, Enrollment.status == "active")):
        e.status, e.stop_reason, e.next_send_at = "stopped", reason, None
        n += 1
    return n


@handles("reply.process", "email_outreach")
def reply_process(ctx: AgentContext) -> dict:
    """An inbound reply: classify, stop the sequence, suppress opt-outs and bounces, route interest to sales."""
    ctx.decide("reply.process")
    m = ctx.owned(Message, ctx.payload["message_id"])
    if m is None:
        raise q.PermanentError("message not found")
    contact = ctx.owned(Contact, m.contact_id)
    label = ctx.llm.classify_reply(m.body)
    m.classification = label
    if contact is None:
        return {"label": label, "matched": False}
    contact.last_activity_at = utcnow()
    if label == "out_of_office":
        for e in ctx.session.scalars(select(Enrollment).where(Enrollment.contact_id == contact.id, Enrollment.status == "active")):
            e.next_send_at = max(e.next_send_at or utcnow(), utcnow() + timedelta(days=7))
        return {"label": label}
    stopped = stop_contact(ctx, contact, {"opt_out": "opted_out", "bounce": "bounced"}.get(label, "replied"))
    if label in ("opt_out", "bounce"):
        contacts.suppress(ctx.session, ctx.tenant_id, contact.email, "opt_out" if label == "opt_out" else "bounce", "reply")
        ctx.audit("contact.suppressed", "contact", contact.id, reason=label)
        return {"label": label, "stopped": stopped}
    lead = ctx.session.scalar(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.contact_id == contact.id).order_by(Lead.created_at.desc()))
    if lead is not None:
        set_stage(lead, "responded")
        ctx.session.add(Touch(tenant_id=ctx.tenant_id, contact_id=contact.id, channel="email", kind="reply",
                              campaign_code=ctx.session.get(Campaign, lead.campaign_id).code if lead.campaign_id else None))
        if label == "interested":
            ctx.notify("lead_interested", "team", "A prospect replied with interest", key=f"interested:{m.id}",
                       campaign_id=lead.campaign_id, detail={"lead_id": lead.id})
            ctx.enqueue("lead.score", "qualification", {"lead_id": lead.id, "events": ["reply.interested"]}, key=f"score:{lead.id}:{m.id}")
    return {"label": label, "stopped": stopped}


@handles("message.send", "email_outreach")
def message_send(ctx: AgentContext) -> dict:
    """A one-off reply a person wrote or approved (approval ``message.reply``)."""
    ctx.require_authorization("message.reply")
    m = ctx.owned(Message, ctx.payload["message_id"])
    if m is None or m.status != "draft":
        raise q.PermanentError("draft not found")
    contact = ctx.owned(Contact, m.contact_id)
    t = ctx.tenant
    if contact is None or contact.status != "active" or contacts.is_suppressed(ctx.session, ctx.tenant_id, contact.email):
        raise q.PermanentError("contact cannot be emailed")
    if outreach.sender_ready(t):
        raise q.PermanentError("set up the sender first")
    msg = outreach.render(t, contact, ctx.session.get(Account, contact.account_id) if contact.account_id else None,
                          m.subject or "Re:", m.body, outreach.reason_for(contact, t))
    m.provider_id = ctx.mail.send(contact.email, msg["subject"], msg["body"], key=f"msg:{m.id}", sender=msg["sender"],
                                  reply_to=msg["reply_to"], headers=msg["headers"])
    m.status, m.body = "sent", msg["body"]
    return {"sent": True}


# ---------------------------------------------------------------------------------------------- qualification
@handles("lead.score", "qualification")
def lead_score(ctx: AgentContext) -> dict:
    ctx.decide("lead.score")
    lead = ctx.owned(Lead, ctx.payload["lead_id"])
    if lead is None:
        raise q.PermanentError("lead not found")
    contact = ctx.session.get(Contact, lead.contact_id) if lead.contact_id else None
    account = ctx.session.get(Account, lead.account_id) if lead.account_id else None
    events = sorted(set(ctx.payload.get("events", [])) | set((lead.factors or {}).get("_events", [])))
    declared = (lead.factors or {}).get("_declared") or {}
    acc = {col.name: getattr(account, col.name) for col in account.__table__.columns} if account else None
    rule_values = scoring.rules(profile=ctx.tenant.profile or {}, account=acc,
                                contact={"title": contact.title} if contact else None, events=events, declared=declared)
    values = scoring.merge(rule_values, {k: v for k, v in (lead.factors or {}).items() if not k.startswith("_")})
    s = scoring.compute(values)
    lead.score, lead.band, lead.flags = s.score, s.band, s.flags
    lead.factors = {**s.factors, "_events": events, "_declared": declared, "_potential_max": s.potential_max}
    if lead.stage in ("discovered", "researched") and s.score >= 60:
        set_stage(lead, "qualified")
    elif lead.stage == "discovered" and s.factors.get("icp_fit", {}).get("value") is not None:
        set_stage(lead, "researched")
    return {"score": s.score, "band": s.band, "unknown": [k for k, v in s.factors.items() if v["value"] is None]}


# ---------------------------------------------------------------------------------------------- sales and CRM
@handles("meeting.confirm", "sales_crm")
def meeting_confirm(ctx: AgentContext) -> dict:
    """Confirmation to the person who booked (transactional: they asked for it)."""
    m = ctx.owned(Meeting, ctx.payload["meeting_id"])
    contact = ctx.owned(Contact, m.contact_id) if m else None
    if m is None or contact is None or not contact.email:
        raise q.PermanentError("meeting or contact not found")
    t = ctx.tenant
    from zoneinfo import ZoneInfo

    from mktflow.services.booking import config

    tz = ZoneInfo(config(t)["timezone"])
    when = m.starts_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).strftime("%A %B %d at %I:%M %p %Z")
    s = t.sender or {}
    body = (f"Hi {contact.first_name or 'there'},\n\nYour {m.kind} with {t.name} is booked for {when}. "
            f"We will send the meeting link before the call.\n\nTo cancel or change it, reply to this email.\n\n{s.get('from_name') or t.name}")
    ctx.mail.send(contact.email, f"Booked: {t.name} {m.kind}", body, key=f"meeting:{m.id}",
                  sender=f"{s.get('from_name') or t.name} <{s['from_email']}>" if s.get("from_email") else None,
                  reply_to=s.get("reply_to") or s.get("from_email"))
    if m.host_email:
        ctx.notify("meeting_booked", "team", f"New {m.kind} booked for {when}", key=f"meeting:{m.id}", detail={"meeting_id": m.id})
    return {"confirmed": True}


@handles("proposal.draft", "sales_crm")
def proposal_draft(ctx: AgentContext) -> dict:
    ctx.decide("proposal.draft")
    lead = ctx.owned(Lead, ctx.payload["lead_id"])
    t = ctx.tenant
    off = business.offer(t, ctx.payload.get("offer") or (lead.offer if lead else None))
    if lead is None or off is None or off.get("price") is None:
        raise q.PermanentError("a proposal needs a lead and a priced offer from the business profile")
    price = Decimal(str(off["price"]))
    n = (ctx.session.scalar(select(func.count(Proposal.id)).where(Proposal.tenant_id == ctx.tenant_id)) or 0) + 1
    contact = ctx.session.get(Contact, lead.contact_id) if lead.contact_id else None
    account = ctx.session.get(Account, lead.account_id) if lead.account_id else None
    valid = (utcnow() + timedelta(days=30)).date()
    terms = {"valid_until": valid.isoformat(), "notes": ctx.payload.get("notes") or ""}
    checkout = ctx.billing.payment_link(off["name"], price, off.get("interval", "month"), {"tenant_id": ctx.tenant_id, "lead_id": lead.id},
                                        (t.profile or {}).get("website") or ctx.settings.public_base_url)
    prop = Proposal(tenant_id=ctx.tenant_id, lead_id=lead.id, number=f"{t.slug[:10].upper()}-{utcnow():%Y}-{n:04d}", offer=off["key"],
                    price=price, interval=off.get("interval", "month"), terms=terms, checkout_url=checkout,
                    created_by=ctx.payload.get("created_by", f"agent:{ctx.agent}"))
    ctx.session.add(prop)
    ctx.session.flush()
    pdf = proposals.render(business={"name": t.name, "primary_color": ((t.profile or {}).get("brand") or {}).get("primary_color")},
                           number=prop.number, prospect={"company": account.name if account else None,
                                                         "name": " ".join(filter(None, [contact.first_name, contact.last_name])) if contact else None},
                           offer=off, price=price, interval=prop.interval, terms=terms, checkout_url=checkout)
    prop.pdf_key = ctx.store.put(f"{ctx.tenant_id}/proposals/{prop.id}.pdf", pdf)
    lead.offer, lead.value_mrr = off["key"], price if prop.interval == "month" else (price / 12 if prop.interval == "year" else None)
    return {"proposal_id": prop.id, "number": prop.number}


@handles("proposal.send", "sales_crm")
def proposal_send(ctx: AgentContext) -> dict:
    ctx.require_authorization("proposal.send")
    prop = ctx.owned(Proposal, ctx.payload["proposal_id"])
    if prop is None or prop.status not in ("draft", "pending_approval"):
        raise q.PermanentError("proposal not sendable")
    lead = ctx.session.get(Lead, prop.lead_id)
    contact = ctx.session.get(Contact, lead.contact_id) if lead.contact_id else None
    t = ctx.tenant
    if contact is None or not contact.email or contacts.is_suppressed(ctx.session, ctx.tenant_id, contact.email):
        raise q.PermanentError("the prospect cannot be emailed")
    if outreach.sender_ready(t):
        raise q.PermanentError("set up the sender first")
    s = t.sender
    from mktflow.auth import sign_link

    pdf_url = f"{ctx.settings.public_base_url.rstrip('/')}/p?t={sign_link('proposal', ctx.tenant_id, prop.id, days=60)}"
    link = f"\n\nAccept and pay: {prop.checkout_url}" if prop.checkout_url else ""
    per = {"month": "per month", "year": "per year", "once": "one time"}.get(prop.interval, prop.interval)
    body = (f"Hi {contact.first_name or 'there'},\n\nAs discussed, here is proposal {prop.number}: "
            f"${prop.price:,.2f} {per}, valid until {prop.terms.get('valid_until')}.\n\nRead the full proposal: {pdf_url}{link}"
            f"\n\n{s['from_name']}")
    ctx.mail.send(contact.email, f"Proposal {prop.number} from {t.name}", body, key=f"proposal:{prop.id}",
                  sender=f"{s['from_name']} <{s['from_email']}>", reply_to=s.get("reply_to") or s["from_email"])
    prop.status, prop.sent_at = "sent", utcnow()
    set_stage(lead, "proposal_sent")
    ctx.session.add(Event(tenant_id=ctx.tenant_id, type="proposal.sent", idempotency_key=f"proposal.sent:{prop.id}", occurred_at=utcnow(),
                          contact_id=contact.id, lead_id=lead.id))
    return {"sent": True}


@handles("sales.followups", "sales_crm")
def followups(ctx: AgentContext) -> dict:
    cutoff = utcnow() - timedelta(hours=ctx.settings.lead_response_hours)
    n = 0
    for lead in ctx.session.scalars(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.source == "inbound",
                                                       Lead.stage.in_(["discovered", "researched", "qualified"]),
                                                       Lead.created_at < cutoff)):
        if ctx.notify("lead_waiting", "team", "An inbound lead is waiting for a reply", key=f"lead-waiting:{lead.id}",
                      campaign_id=lead.campaign_id, detail={"lead_id": lead.id}):
            n += 1
    for lead in ctx.session.scalars(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.stage == "responded",
                                                       Lead.stage_changed_at < cutoff)):
        if ctx.notify("reply_waiting", "team", "A prospect's reply has not been answered", key=f"reply-waiting:{lead.id}",
                      campaign_id=lead.campaign_id, detail={"lead_id": lead.id}):
            n += 1
    return {"reminders": n}


# ---------------------------------------------------------------------------------------------- product events
def _contact_for(ctx: AgentContext, ev: Event) -> Contact | None:
    if ev.contact_id:
        return ctx.owned(Contact, ev.contact_id)
    email = (ev.data or {}).get("email")
    if not email:
        return None
    c = ctx.session.scalar(select(Contact).where(Contact.tenant_id == ctx.tenant_id, Contact.email == email.strip().lower()))
    if c is None and ev.type in ("lead.created", "demo.requested", "trial.started", "sale.completed", "subscription.started"):
        basis = "consent" if (ev.data or {}).get("marketing_consent") else "existing_customer" \
            if ev.type in ("sale.completed", "subscription.started") else "request"
        row = {k: (ev.data or {}).get(k) for k in ("email", "first_name", "last_name", "title", "company", "domain")}
        try:
            c = contacts.upsert_contact(ctx.session, ctx.tenant_id, row, source=f"product:{ev.type}", basis=basis,
                                        consent=(ev.data or {}).get("consent") or ({"text": "product sign-up", "at": ev.occurred_at.isoformat()}
                                                                                   if basis == "consent" else None))
        except (ValueError, contacts.ImportRefused):
            c = None
    if c is not None:
        ev.contact_id = c.id
        c.last_activity_at = utcnow()
    return c


@handles("event.process", "master")
def event_process(ctx: AgentContext) -> dict:
    """lead.created / demo.requested: qualify and route; trial.started / proposal.sent: approved follow-up only;
    sale.completed: close and attribute; cart.abandoned: eligible recovery only with consent; subscription changes:
    MRR and LTV; product.launched: draft a launch campaign; campaign.budget_exceeded: pause and alert."""
    ctx.decide("event.process")
    ev = ctx.owned(Event, ctx.payload["event_id"])
    if ev is None or ev.processed:
        return {"skipped": True}
    d = ev.data or {}
    c = _contact_for(ctx, ev)
    campaign = ctx.session.scalar(select(Campaign).where(Campaign.tenant_id == ctx.tenant_id, Campaign.code == ev.campaign_code)) \
        if ev.campaign_code else None
    if c is not None and ev.campaign_code:
        ctx.session.add(Touch(tenant_id=ctx.tenant_id, contact_id=c.id, campaign_code=ev.campaign_code, channel=ev.channel or "web",
                              kind={"lead.created": "form", "demo.requested": "form"}.get(ev.type, "visit"), occurred_at=ev.occurred_at))
    lead = None
    if c is not None:
        lead = ctx.session.scalar(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.contact_id == c.id).order_by(Lead.created_at.desc()))
    out: dict = {"type": ev.type}
    if ev.type in ("lead.created", "demo.requested", "trial.started") and c is not None:
        if lead is None or lead.stage in ("closed_lost",):
            lead = Lead(tenant_id=ctx.tenant_id, contact_id=c.id, account_id=c.account_id, source="inbound",
                        campaign_id=campaign.id if campaign else None)
            ctx.session.add(lead)
            ctx.session.flush()
        declared = {k: d[k] for k in ("budget_monthly", "timeline") if d.get(k) is not None}
        lead.factors = {**(lead.factors or {}), "_declared": {**(lead.factors or {}).get("_declared", {}), **declared}}
        ctx.enqueue("lead.score", "qualification", {"lead_id": lead.id, "events": [ev.type]}, key=f"score:{lead.id}:{ev.id}")
        if ev.type == "demo.requested":
            ctx.notify("demo_requested", "team", "Demo requested: book it from the sales portal", key=f"demo:{ev.id}",
                       detail={"lead_id": lead.id})
        out["lead_id"] = lead.id
    elif ev.type in ("sale.completed", "subscription.started") and c is not None:
        if lead is not None:
            set_stage(lead, "closed_won")
            ev.lead_id = lead.id
        sub_id = d.get("subscription_id") or (f"sale:{ev.id}" if ev.type == "subscription.started" else None)
        if sub_id:
            sub = ctx.session.scalar(select(Subscription).where(Subscription.tenant_id == ctx.tenant_id, Subscription.external_id == sub_id))
            if sub is None:
                sub = Subscription(tenant_id=ctx.tenant_id, external_id=sub_id, contact_id=c.id, lead_id=lead.id if lead else None,
                                   plan=d.get("plan"), mrr=Decimal(str(d.get("mrr") or ev.amount or 0)), started_at=ev.occurred_at)
                ctx.session.add(sub)
        out["closed_won"] = lead is not None
    elif ev.type == "subscription.renewed":
        sub = ctx.session.scalar(select(Subscription).where(Subscription.tenant_id == ctx.tenant_id, Subscription.external_id == d.get("subscription_id")))
        if sub is not None:
            sub.status = "active"
            if d.get("mrr") is not None:
                sub.mrr = Decimal(str(d["mrr"]))
            if sub.lead_id:
                le = ctx.session.get(Lead, sub.lead_id)
                set_stage(le, "retention")
    elif ev.type == "subscription.cancelled":
        sub = ctx.session.scalar(select(Subscription).where(Subscription.tenant_id == ctx.tenant_id, Subscription.external_id == d.get("subscription_id")))
        if sub is not None:
            sub.status, sub.cancelled_at = "cancelled", ev.occurred_at
            ctx.notify("churn", "team", "A customer cancelled: consider an approved retention message", key=f"churn:{sub.id}")
    elif ev.type == "cart.abandoned":
        eligible = c is not None and c.lawful_basis == "consent" and c.status == "active" \
            and not contacts.is_suppressed(ctx.session, ctx.tenant_id, c.email)
        out["eligible_for_recovery"] = eligible
        if eligible:
            ctx.notify("cart_recovery", "team", "An opted-in shopper left a cart: an approved recovery sequence may run",
                       key=f"cart:{ev.id}", detail={"contact_id": c.id})
    elif ev.type == "product.launched":
        code = f"launch-{(d.get('product') or 'product')[:30].lower().replace(' ', '-')}-{utcnow():%Y%m%d}"
        camp = Campaign(tenant_id=ctx.tenant_id, name=f"Launch: {d.get('product', 'new product')}", code=code[:60], kind="launch",
                        objective=d.get("summary") or f"Announce {d.get('product')}", channels=[], created_by=f"agent:{ctx.agent}")
        ctx.session.add(camp)
        ctx.session.flush()
        ctx.enqueue("strategy.plan", "strategy", {"campaign_id": camp.id}, key=f"plan:{camp.id}", campaign_id=camp.id)
        out["campaign_id"] = camp.id
    elif ev.type == "campaign.budget_exceeded" and campaign is not None:
        if campaign.status == "active":
            campaign.status, campaign.paused_reason = "paused", d.get("reason", "budget exceeded (reported by a platform)")
        ctx.notify("budget_exceeded", "team", f"{campaign.name} paused: budget exceeded", key=f"cap-event:{ev.id}", campaign_id=campaign.id)
    ev.processed = True
    return out


# ---------------------------------------------------------------------------------------------- analytics and monitoring
@handles("analytics.daily", "analytics")
def analytics_daily(ctx: AgentContext) -> dict:
    ctx.decide("analytics.daily")
    end = utcnow()
    rep = analytics.channel_report(ctx.session, ctx.tenant_id, end - timedelta(days=30), end)
    made = 0
    for r in analytics.recommendations(rep):
        key = f"{r['kind']}:{r['title']}:{end:%Y-%W}"
        if ctx.session.scalar(select(Recommendation.id).where(Recommendation.tenant_id == ctx.tenant_id, Recommendation.dedupe_key == key)):
            continue
        ctx.session.add(Recommendation(tenant_id=ctx.tenant_id, kind=r["kind"], title=r["title"], body=r["body"],
                                       evidence=_jsonable(r["evidence"]), dedupe_key=key))
        made += 1
    return {"recommendations": made}


def _jsonable(x):
    import json

    return json.loads(json.dumps(x, default=str))


@handles("monitoring.daily", "analytics")
def monitoring_daily(ctx: AgentContext) -> dict:
    now = utcnow()
    dead = ctx.session.scalar(select(func.count(Job.id)).where(Job.tenant_id == ctx.tenant_id, Job.status == JobStatus.dead,
                                                               Job.updated_at >= now - timedelta(days=1))) or 0
    stale = list(ctx.session.scalars(select(Approval).where(Approval.tenant_id == ctx.tenant_id, Approval.status == ApprovalStatus.pending,
                                                            Approval.created_at < now - timedelta(hours=ctx.settings.approval_escalation_hours))))
    for a in stale:
        ctx.notify("approval_waiting", "team", f"Waiting since {a.created_at:%b %d}: {a.summary[:120]}", key=f"stale:{a.id}",
                   campaign_id=a.campaign_id)
    spend = ctx.month_spend()
    budget = ctx.settings.llm_monthly_budget_usd
    if budget and float(spend) >= 0.8 * budget:
        ctx.notify("ai_budget", "admin", f"AI spend at {float(spend) / budget:.0%} of the monthly budget",
                   key=f"ai-budget:{now:%Y-%m}:{int(float(spend) / budget * 10)}")
    return {"dead_jobs_24h": dead, "stale_approvals": len(stale), "ai_spend": str(spend)}

