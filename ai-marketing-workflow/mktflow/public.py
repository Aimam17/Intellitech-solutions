"""Public routes: landing pages with consent forms, demo booking, unsubscribe (one click), signed product events,
signed inbound replies and bounces, and the Stripe webhook. No staff sign-in; each route has its own credential or
needs none, and none of them reveals whether a person is in the database.
"""

from __future__ import annotations

import html
import json
import re
import secrets
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from mktflow import audit
from mktflow.apiutil import enqueue
from mktflow.auth import read_link, verify_ingest
from mktflow.config import get_settings
from mktflow.db import get_session
from mktflow.models import Campaign, Contact, ContentItem, Event, Lead, Meeting, Message, Tenant, Touch, utcnow
from mktflow.services import booking, contacts

router = APIRouter()
EVENT_TYPES = {"lead.created", "demo.requested", "trial.started", "proposal.sent", "sale.completed", "cart.abandoned",
               "subscription.started", "subscription.renewed", "subscription.cancelled", "product.launched",
               "campaign.budget_exceeded", "page.visited"}
PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><style>
body{{margin:0;font:17px/1.6 system-ui,sans-serif;color:#1f2937;background:#f8fafc}}main{{max-width:760px;margin:0 auto;padding:28px 18px}}
header{{background:{primary};color:#fff;padding:14px 18px;font-weight:600}}h1{{font-size:30px;line-height:1.2}}a{{color:{primary}}}
form{{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:18px;margin-top:20px}}label{{display:block;margin:10px 0 4px;font-size:15px}}
input,select{{font:inherit;width:100%;box-sizing:border-box;padding:9px;border:1px solid #9ca3af;border-radius:8px}}input[type=checkbox]{{width:auto}}
button{{font:inherit;background:{accent};color:#fff;border:0;border-radius:8px;padding:10px 16px;margin-top:14px;cursor:pointer}}
.note{{font-size:13px;color:#6b7280}}:focus-visible{{outline:3px solid #ffbf47;outline-offset:2px}}</style></head>
<body><header>{business}</header><main>{body}</main></body></html>"""


def _tenant_by_slug(s: Session, slug: str) -> Tenant:
    t = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if t is None or t.subscription_status not in ("active", "trialing"):
        raise HTTPException(404, "not found")
    return t


def _render(t: Tenant, title: str, body: str) -> HTMLResponse:
    brand = (t.profile or {}).get("brand") or {}
    color = lambda c, d: c if re.fullmatch(r"#[0-9a-fA-F]{6}", c or "") else d  # noqa: E731
    return HTMLResponse(PAGE.format(title=html.escape(title), business=html.escape(t.name), body=body,
                                    primary=color(brand.get("primary_color"), "#1f2937"), accent=color(brand.get("accent_color"), "#0f766e")))


def markdown(text: str) -> str:
    """A tiny, safe subset: headings, bullet lists, bold, paragraphs. Everything is escaped first."""
    out, in_list = [], False
    for raw in (text or "").splitlines():
        line = html.escape(raw.strip())
        line = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", line)
        if line.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{line[2:]}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if not line:
            continue
        m = re.match(r"^(#{1,3}) (.*)$", line)
        out.append(f"<h{len(m.group(1))}>{m.group(2)}</h{len(m.group(1))}>" if m else f"<p>{line}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def _consent_text(t: Tenant) -> str:
    return f"Email me about {t.name}'s products and offers. I can unsubscribe at any time."


# ---------------------------------------------------------------------------------------------- landing pages
def _page_item(s: Session, t: Tenant, page: str) -> ContentItem:
    for item in s.scalars(select(ContentItem).where(ContentItem.tenant_id == t.id, ContentItem.kind == "landing_page",
                                                    ContentItem.status == "published")):
        if (item.data or {}).get("slug") == page:
            return item
    raise HTTPException(404, "not found")


@router.get("/l/{slug}/{page}", response_class=HTMLResponse, include_in_schema=False)
def landing(slug: str, page: str, utm_campaign: str | None = Query(None, max_length=60), utm_source: str | None = Query(None, max_length=40),
            s: Session = Depends(get_session)) -> HTMLResponse:
    t = _tenant_by_slug(s, slug)
    item = _page_item(s, t, page)
    code = utm_campaign or (s.get(Campaign, item.campaign_id).code if item.campaign_id else "")
    s.add(Touch(tenant_id=t.id, campaign_code=code or None, channel=utm_source or "web", kind="visit"))
    offers = (t.profile or {}).get("offers") or []
    options = "".join(f'<option value="{html.escape(o["key"])}">{html.escape(o["name"])}</option>' for o in offers)
    offer_select = f'<label for="o">Interested in</label><select id="o" name="offer">{options}</select>' if offers else ""
    form = f"""<form method="post"><input type="hidden" name="campaign" value="{html.escape(code or '')}">
<input type="hidden" name="source" value="{html.escape(utm_source or 'web')}">
<label for="n">Name</label><input id="n" name="name" required maxlength="200" autocomplete="name">
<label for="e">Work email</label><input id="e" name="email" type="email" required maxlength="320" autocomplete="email">
<label for="c">Company</label><input id="c" name="company" maxlength="200" autocomplete="organization">
{offer_select}
<label><input type="checkbox" name="demo" value="1"> I would like a demo</label>
<label><input type="checkbox" name="consent" value="1"> {html.escape(_consent_text(t))}</label>
<p class="note">We use your details to answer this request. Marketing emails only if you tick the box above.</p>
<button>{html.escape((item.data or {}).get('cta') or 'Send')}</button></form>"""
    return _render(t, item.title, markdown(item.body) + form)


@router.post("/l/{slug}/{page}", response_class=HTMLResponse, include_in_schema=False)
def landing_submit(slug: str, page: str, name: str = Form(..., min_length=1, max_length=200),
                   email: str = Form(..., pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=320), company: str | None = Form(None, max_length=200),
                   offer: str | None = Form(None, max_length=120), demo: str | None = Form(None), consent: str | None = Form(None),
                   campaign: str | None = Form(None, max_length=60), source: str | None = Form(None, max_length=40),
                   s: Session = Depends(get_session)) -> HTMLResponse:
    t = _tenant_by_slug(s, slug)
    _page_item(s, t, page)
    first, _, last = name.strip().partition(" ")
    data = {"email": email, "first_name": first, "last_name": last or None, "company": company, "offer": offer,
            "marketing_consent": bool(consent)}
    if consent:
        data["consent"] = {"text": _consent_text(t), "at": utcnow().isoformat(), "via": f"/l/{slug}/{page}"}
    _record_event(s, t, "demo.requested" if demo else "lead.created", f"form:{secrets.token_hex(8)}", utcnow(), campaign, source or "web",
                  None, data)
    return _render(t, "Thank you", "<h1>Thank you</h1><p>We received your request and will reply soon.</p>"
                   + (f'<p><a href="/book/{html.escape(slug)}">Pick a time for your demo</a></p>' if demo else ""))


# ---------------------------------------------------------------------------------------------- booking
@router.get("/book/{slug}", response_class=HTMLResponse, include_in_schema=False)
def booking_page(slug: str, s: Session = Depends(get_session)) -> HTMLResponse:
    t = _tenant_by_slug(s, slug)
    open_slots = booking.slots(s, t)[:60]
    kind = booking.config(t)["kind"]
    if not open_slots:
        return _render(t, "Book", "<h1>Book a time</h1><p>No open times right now. Please reply to our email and we will find one.</p>")
    opts = "".join(f'<option value="{x["starts_at"]}">{html.escape(x["label"])}</option>' for x in open_slots)
    body = f"""<h1>Book a {html.escape(kind)}</h1><form method="post"><label for="t">Time</label><select id="t" name="starts_at">{opts}</select>
<label for="n">Name</label><input id="n" name="name" required maxlength="200" autocomplete="name">
<label for="e">Work email</label><input id="e" name="email" type="email" required maxlength="320" autocomplete="email">
<label for="c">Company</label><input id="c" name="company" maxlength="200">
<label><input type="checkbox" name="consent" value="1"> {html.escape(_consent_text(t))}</label>
<button>Book</button></form>"""
    return _render(t, f"Book a {kind}", body)


@router.post("/book/{slug}", response_class=HTMLResponse, include_in_schema=False)
def book(slug: str, starts_at: datetime = Form(...), name: str = Form(..., min_length=1, max_length=200),
         email: str = Form(..., pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=320), company: str | None = Form(None, max_length=200),
         consent: str | None = Form(None), s: Session = Depends(get_session)) -> HTMLResponse:
    t = _tenant_by_slug(s, slug)
    start = starts_at.replace(tzinfo=None)
    if not booking.is_open(s, t, start):
        raise HTTPException(409, "that time is no longer available")
    first, _, last = name.strip().partition(" ")
    data = {"email": email, "first_name": first, "last_name": last or None, "company": company, "marketing_consent": bool(consent)}
    if consent:
        data["consent"] = {"text": _consent_text(t), "at": utcnow().isoformat(), "via": f"/book/{slug}"}
    email_n = email.strip().lower()
    c = s.scalar(select(Contact).where(Contact.tenant_id == t.id, Contact.email == email_n))
    if c is None:  # a booking is the person's own request: record them (they can still opt out of marketing)
        c = contacts.upsert_contact(s, t.id, data, source="booking page", basis="consent" if consent else "request",
                                    consent=data.get("consent"))
    if c is None:
        c = s.scalar(select(Contact).where(Contact.tenant_id == t.id, Contact.email == email_n))
    lead = s.scalar(select(Lead).where(Lead.tenant_id == t.id, Lead.contact_id == c.id).order_by(Lead.created_at.desc())) if c else None
    if c is not None and (lead is None or lead.stage == "closed_lost"):
        lead = Lead(tenant_id=t.id, contact_id=c.id, account_id=c.account_id, source="inbound")
        s.add(lead)
        s.flush()
    cfg = booking.config(t)
    from datetime import timedelta

    from mktflow.agents.sales import set_stage

    m = Meeting(tenant_id=t.id, lead_id=lead.id if lead else None, contact_id=c.id if c else None, kind=cfg["kind"], starts_at=start,
                ends_at=start + timedelta(minutes=cfg["slot_minutes"]), host_email=cfg.get("owner"))
    s.add(m)
    if lead is not None:
        set_stage(lead, "demo_booked")
    s.flush()
    _record_event(s, t, "demo.requested", f"booking:{slug}:{start.isoformat()}:{email_n}", utcnow(), None, "booking", None,
                       {**data, "meeting_id": m.id}, contact_id=c.id if c else None)
    if c is not None:
        enqueue(s, t.id, "meeting.confirm", "sales_crm", key=f"confirm:{m.id}", meeting_id=m.id)
    return _render(t, "Booked", "<h1>You're booked</h1><p>We sent a confirmation to your email.</p>")


# ---------------------------------------------------------------------------------------------- proposal link
@router.get("/p", include_in_schema=False)
def proposal_pdf(t: str = Query(..., max_length=600), s: Session = Depends(get_session)):
    """The proposal PDF for the prospect it was sent to (signed, expiring link)."""
    from fastapi.responses import Response

    from mktflow import providers
    from mktflow.models import Proposal

    tenant_id, pid = read_link(t, "proposal")
    prop = s.get(Proposal, pid)
    if prop is None or prop.tenant_id != tenant_id or not prop.pdf_key or prop.status not in ("sent", "won", "lost"):
        raise HTTPException(404, "not found")
    return Response(providers.store_for(get_settings()).get(prop.pdf_key), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{prop.number}.pdf"'})


# ---------------------------------------------------------------------------------------------- unsubscribe
@router.get("/u", response_class=HTMLResponse, include_in_schema=False)
def unsubscribe_page(t: str = Query(..., max_length=600), s: Session = Depends(get_session)) -> HTMLResponse:
    tenant_id, _ = read_link(t, "unsub")
    tenant = s.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(404, "not found")
    return _render(tenant, "Unsubscribe", f"""<h1>Unsubscribe</h1><p>Stop all marketing email from {html.escape(tenant.name)}?</p>
<form method="post" action="/u?t={html.escape(t)}"><button>Unsubscribe</button></form>""")


@router.post("/u", response_class=HTMLResponse, include_in_schema=False)
def unsubscribe(t: str = Query(..., max_length=600), s: Session = Depends(get_session)) -> HTMLResponse:
    """One click (RFC 8058 POST from the mail client, or the button above). Takes effect at once."""
    tenant_id, contact_id = read_link(t, "unsub")
    tenant = s.get(Tenant, tenant_id)
    c = s.get(Contact, contact_id)
    if tenant is None:
        raise HTTPException(404, "not found")
    if c is not None and c.tenant_id == tenant_id and c.email:
        contacts.suppress(s, tenant_id, c.email, "opt_out", "unsubscribe link")
        from mktflow.models import Enrollment

        for e in s.scalars(select(Enrollment).where(Enrollment.contact_id == c.id, Enrollment.status == "active")):
            e.status, e.stop_reason, e.next_send_at = "stopped", "opted_out", None
        audit.record(s, tenant_id, "contact:self", "contact.unsubscribed", "contact", c.id)
    return _render(tenant, "Unsubscribed", f"<h1>You're unsubscribed</h1><p>You will not receive marketing email from {html.escape(tenant.name)}.</p>")


# ---------------------------------------------------------------------------------------------- product events
def _record_event(s: Session, t: Tenant, type_: str, key: str, occurred_at: datetime, campaign: str | None, channel: str | None,
                  amount: Decimal | None, data: dict, contact_id: str | None = None) -> Event | None:
    if s.scalar(select(Event.id).where(Event.tenant_id == t.id, Event.idempotency_key == key)):
        return None
    ev = Event(tenant_id=t.id, type=type_, idempotency_key=key, occurred_at=occurred_at, campaign_code=campaign or None, channel=channel,
               amount=amount, currency="USD" if amount is not None else None, data=data, contact_id=contact_id)
    s.add(ev)
    s.flush()
    enqueue(s, t.id, "event.process", "master", key=f"event:{ev.id}", event_id=ev.id)
    return ev


class EventIn(BaseModel):
    type: str
    idempotency_key: str = Field(min_length=3, max_length=200)
    occurred_at: datetime | None = None
    campaign_code: str | None = Field(default=None, max_length=60)
    channel: str | None = Field(default=None, max_length=30)
    amount: Decimal | None = Field(default=None, ge=0, le=10_000_000)
    data: dict = Field(default_factory=dict)


@router.post("/events/{tenant_id}", status_code=202)
async def ingest(tenant_id: str, request: Request, s: Session = Depends(get_session)) -> dict:
    """Product events (lead.created, sale.completed, ...), signed with the business's event secret. Each needs an
    idempotency key; repeats are acknowledged and ignored."""
    raw = await request.body()
    t = s.get(Tenant, tenant_id)
    if t is None or not verify_ingest(tenant_id, t.ingest_key_id, raw, request.headers.get("X-Signature", "")):
        raise HTTPException(401, "invalid signature")
    try:
        body = EventIn(**json.loads(raw))
    except (ValueError, TypeError) as e:
        raise HTTPException(422, f"invalid event: {str(e)[:300]}") from e
    if body.type not in EVENT_TYPES:
        raise HTTPException(422, f"type must be one of {sorted(EVENT_TYPES)}")
    data = {k: v for k, v in body.data.items() if k not in ("password", "card", "ssn", "diagnosis", "condition")}
    if any(k in body.data for k in ("diagnosis", "condition", "medical", "grades", "student_id", "patient_id")):
        raise HTTPException(422, "health, student and candidate details are not accepted by the marketing platform")
    ev = _record_event(s, t, body.type, body.idempotency_key, (body.occurred_at or utcnow()).replace(tzinfo=None), body.campaign_code,
                       body.channel, body.amount, data)
    return {"accepted": True, "duplicate": ev is None}


class InboundIn(BaseModel):
    type: str = Field(pattern="^(reply|bounce|complaint)$")
    from_email: str = Field(max_length=320)
    subject: str | None = Field(default=None, max_length=300)
    text: str = Field(default="", max_length=20000)
    message_id: str = Field(min_length=3, max_length=200)


@router.post("/hooks/{tenant_id}/email", status_code=202)
async def inbound_email(tenant_id: str, request: Request, s: Session = Depends(get_session)) -> dict:
    """Replies, bounces and complaints from the mail pipeline (for example SES receipt rules or SNS through a small
    forwarder), signed like product events. Bounces and complaints suppress at once; replies stop sequences."""
    raw = await request.body()
    t = s.get(Tenant, tenant_id)
    if t is None or not verify_ingest(tenant_id, t.ingest_key_id, raw, request.headers.get("X-Signature", "")):
        raise HTTPException(401, "invalid signature")
    try:
        body = InboundIn(**json.loads(raw))
    except (ValueError, TypeError) as e:
        raise HTTPException(422, "invalid message") from e
    email = body.from_email.strip().lower()
    if s.scalar(select(Message.id).where(Message.tenant_id == tenant_id, Message.provider_id == body.message_id, Message.direction == "in")):
        return {"duplicate": True}
    c = s.scalar(select(Contact).where(Contact.tenant_id == tenant_id, Contact.email == email))
    if body.type in ("bounce", "complaint"):
        contacts.suppress(s, tenant_id, email, body.type, f"mail:{body.type}")
        if c is not None:
            from mktflow.models import Enrollment

            for e in s.scalars(select(Enrollment).where(Enrollment.contact_id == c.id, Enrollment.status == "active")):
                e.status, e.stop_reason, e.next_send_at = "stopped", "bounced" if body.type == "bounce" else "complaint", None
        return {"suppressed": True}
    m = Message(tenant_id=tenant_id, contact_id=c.id if c else None, direction="in", subject=body.subject, body=body.text[:20000],
                status="received", provider_id=body.message_id)
    s.add(m)
    s.flush()
    enqueue(s, tenant_id, "reply.process", "email_outreach", key=f"reply:{m.id}", message_id=m.id)
    return {"accepted": True}


# ---------------------------------------------------------------------------------------------- Stripe
@router.post("/billing/webhook", include_in_schema=False)
async def stripe_webhook(request: Request, s: Session = Depends(get_session)) -> dict:
    """A prospect paid through a proposal's checkout link: becomes sale.completed (and subscription.started) for
    attribution and CRM. Agents never move money; this only records what Stripe reports."""
    from mktflow.integrations.billing import verify_webhook
    from mktflow.models import BillingEvent

    secret = get_settings().stripe_webhook_secret
    payload = await request.body()
    if not secret or not verify_webhook(payload, request.headers.get("stripe-signature", ""), secret):
        raise HTTPException(400, "invalid signature")
    event = json.loads(payload)
    if s.get(BillingEvent, event["id"]):
        return {"duplicate": True}
    obj = event.get("data", {}).get("object", {})
    meta = obj.get("metadata") or {}
    t = s.get(Tenant, meta.get("tenant_id")) if meta.get("tenant_id") else None
    s.add(BillingEvent(id=event["id"], tenant_id=t.id if t else None, type=event["type"], detail={"object": obj.get("id")}))
    if t is not None and event["type"] == "checkout.session.completed":
        lead = s.get(Lead, meta.get("lead_id")) if meta.get("lead_id") else None
        c = s.get(Contact, lead.contact_id) if lead is not None and lead.contact_id else None
        amount = Decimal(str(obj.get("amount_total") or 0)) / 100
        campaign = s.get(Campaign, lead.campaign_id) if lead is not None and lead.campaign_id else None
        data = {"email": c.email if c else (obj.get("customer_details") or {}).get("email"), "plan": meta.get("offer"),
                "subscription_id": obj.get("subscription"), "mrr": str(amount) if obj.get("mode") == "subscription" else None}
        _record_event(s, t, "subscription.started" if obj.get("mode") == "subscription" else "sale.completed", f"stripe:{event['id']}",
                      utcnow(), campaign.code if campaign else None, "checkout", amount, data)
    return {"ok": True}
