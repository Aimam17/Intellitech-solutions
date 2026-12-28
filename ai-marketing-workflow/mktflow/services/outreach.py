"""Outreach rendering and sending rules (proposal: approved, relevant messages via authorized channels; stop on reply
or opt-out; honoured opt-outs; follow channel terms and applicable rules such as CAN-SPAM).

Every outreach email:
* comes from the business's verified sender, with an accurate From and Reply-To;
* uses approved content only, with {{first_name}} / {{company}} / {{personal_note}} filled from the contact record
  (never invented: missing names fall back to neutral words, and a missing note drops its sentence);
* ends with the business's postal address, why the person is receiving it, and an unsubscribe link; carries
  List-Unsubscribe and one-click headers (RFC 8058);
* is sent only if the contact is active and not suppressed, the business is not paused, the campaign is active and
  the sequence approved, and the daily and hourly limits allow it.
"""

from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mktflow.auth import sign_link
from mktflow.config import get_settings
from mktflow.models import Account, Campaign, Contact, Enrollment, Message, Sequence, Tenant, utcnow
from mktflow.services.contacts import is_suppressed

_PH = re.compile(r"\{\{\s*(first_name|company|personal_note)\s*\}\}")
_NOTE_LINE = re.compile(r"[^\n.!?]*\{\{\s*personal_note\s*\}\}[^\n.!?]*[.!?]?[ \t]*")


class NotSendable(Exception):
    pass


def sender_ready(t: Tenant) -> list[str]:
    s = t.sender or {}
    missing = [k for k in ("from_name", "from_email", "postal_address") if not str(s.get(k) or "").strip()]
    return [f"sender {m.replace('_', ' ')}" for m in missing]


def unsubscribe_url(tenant_id: str, contact_id: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/u?t={sign_link('unsub', tenant_id, contact_id, days=730)}"


def fill(text: str, contact: Contact, account: Account | None) -> str:
    """Placeholders come only from this contact's record. {{personal_note}} is the contact's first recorded fact (which
    has a source); without one, the sentence that holds it is dropped, never guessed."""
    note = next((e["text"] for e in (contact.evidence or []) if e.get("text") and e.get("source")), None)
    text = text or ""
    if note is None:
        text = _NOTE_LINE.sub("", text)

    def rep(m):
        if m.group(1) == "first_name":
            return (contact.first_name or "there").strip()
        if m.group(1) == "personal_note":
            return note or ""
        return ((account.name if account else None) or "your team").strip()

    return re.sub(r"\n{3,}", "\n\n", _PH.sub(rep, text))


def render(t: Tenant, contact: Contact, account: Account | None, subject: str, body: str, reason: str) -> dict:
    s = t.sender or {}
    url = unsubscribe_url(t.id, contact.id)
    footer = (f"\n\n--\n{t.name}\n{s.get('postal_address')}\n"
              f"You are receiving this because {reason}. Unsubscribe with one click: {url}")
    return {"subject": fill(subject, contact, account), "body": fill(body, contact, account).rstrip() + footer,
            "sender": f"{s.get('from_name')} <{s.get('from_email')}>", "reply_to": s.get("reply_to") or s.get("from_email"),
            "headers": {"List-Unsubscribe": f"<{url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}}


def reason_for(contact: Contact, t: Tenant) -> str:
    if contact.lawful_basis == "consent":
        return f"you asked to hear from {t.name}"
    if contact.lawful_basis == "existing_customer":
        return f"you are a {t.name} customer"
    return f"your role at your company matches what {t.name} offers businesses like yours"


def sent_since(session: Session, tenant_id: str, since) -> int:
    return session.scalar(select(func.count(Message.id)).where(Message.tenant_id == tenant_id, Message.direction == "out",
                                                               Message.status == "sent", Message.created_at >= since)) or 0


def check_sendable(session: Session, t: Tenant, campaign: Campaign | None, sequence: Sequence | None, contact: Contact) -> None:
    settings = get_settings()
    if t.paused:
        raise NotSendable("business paused")
    missing = sender_ready(t)
    if missing:
        raise NotSendable("set up " + ", ".join(missing))
    if campaign is None or campaign.status != "active":
        raise NotSendable("campaign not active")
    if sequence is not None and sequence.status not in ("approved", "active"):
        raise NotSendable("sequence not approved")
    if contact.status != "active":
        raise NotSendable(f"contact {contact.status}")
    from mktflow.services.contacts import MARKETING_BASES

    if contact.lawful_basis not in MARKETING_BASES:
        raise NotSendable("contact only asked about a request, not marketing")
    reason = is_suppressed(session, t.id, contact.email)
    if reason:
        raise NotSendable(f"suppressed ({reason})")
    now = utcnow()
    day_limit = min(settings.email_daily_limit, int((t.settings or {}).get("email_daily_limit") or settings.email_daily_limit))
    if sent_since(session, t.id, now - timedelta(days=1)) >= day_limit:
        raise NotSendable("daily sending limit reached")
    if sent_since(session, t.id, now - timedelta(hours=1)) >= settings.email_hourly_limit:
        raise NotSendable("hourly sending limit reached")
    if sequence is not None:
        mine = select(Enrollment.id).where(Enrollment.sequence_id == sequence.id)
        today = session.scalar(select(func.count(Message.id)).where(
            Message.tenant_id == t.id, Message.enrollment_id.in_(mine), Message.direction == "out",
            Message.status == "sent", Message.created_at >= now - timedelta(days=1))) or 0
        if today >= sequence.daily_limit:
            raise NotSendable("sequence daily limit reached")
