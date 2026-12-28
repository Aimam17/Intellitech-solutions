"""Data minimization, access and deletion for contacts (proposal: data minimization; consent; retention)."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mktflow import audit
from mktflow.models import Contact, Enrollment, Event, Lead, Meeting, Message, Subscription, Touch, utcnow
from mktflow.services.contacts import suppress


def _row(r) -> dict:
    return {c.name: getattr(r, c.name) for c in r.__table__.columns}


def export_contact(session: Session, c: Contact) -> dict:
    return {"contact": _row(c),
            "leads": [_row(x) for x in session.scalars(select(Lead).where(Lead.contact_id == c.id))],
            "messages": [_row(x) for x in session.scalars(select(Message).where(Message.contact_id == c.id))],
            "meetings": [_row(x) for x in session.scalars(select(Meeting).where(Meeting.contact_id == c.id))],
            "touches": [_row(x) for x in session.scalars(select(Touch).where(Touch.contact_id == c.id))]}


def delete_contact(session: Session, c: Contact, actor: str, reason: str) -> dict:
    """Erase a person: messages, touches and personal fields go; the email stays on the suppression list (so they are
    never re-imported or contacted again). Leads and revenue records keep their numbers without the person."""
    if c.email:
        suppress(session, c.tenant_id, c.email, "do_not_contact", "deletion request")
    n_msg = session.execute(delete(Message).where(Message.contact_id == c.id)).rowcount
    session.execute(delete(Touch).where(Touch.contact_id == c.id))
    session.execute(delete(Enrollment).where(Enrollment.contact_id == c.id))
    for m in session.scalars(select(Meeting).where(Meeting.contact_id == c.id)):
        m.contact_id, m.notes = None, None
    for model in (Event, Subscription):
        for r in session.scalars(select(model).where(model.contact_id == c.id)):
            r.contact_id = None
    for ld in session.scalars(select(Lead).where(Lead.contact_id == c.id)):
        ld.contact_id = None
    c.first_name = c.last_name = c.title = c.phone = c.region = None
    c.email, c.evidence, c.consent, c.status = None, [], None, "deleted"
    audit.record(session, c.tenant_id, actor, "contact.deleted", "contact", c.id, reason=reason[:200])
    return {"messages": n_msg}


def retention_candidates(session: Session, tenant_id: str, days: int) -> list[Contact]:
    cutoff = utcnow() - timedelta(days=days)
    customers = select(Subscription.contact_id).where(Subscription.tenant_id == tenant_id, Subscription.contact_id.is_not(None))
    return list(session.scalars(select(Contact).where(Contact.tenant_id == tenant_id, Contact.status != "deleted",
                                                      Contact.lawful_basis != "existing_customer", Contact.id.not_in(customers),
                                                      (Contact.last_activity_at.is_(None)) | (Contact.last_activity_at < cutoff),
                                                      Contact.created_at < cutoff)))


def purge_messages(session: Session, tenant_id: str, days: int) -> int:
    return session.execute(delete(Message).where(Message.tenant_id == tenant_id,
                                                 Message.created_at < utcnow() - timedelta(days=days))).rowcount
