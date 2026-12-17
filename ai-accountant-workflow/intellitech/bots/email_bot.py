"""Bot 2: email management. Ingests mail, identifies the client, classifies, drafts and (when allowed) sends."""

from __future__ import annotations

from sqlalchemy import select

from intellitech import queue as q
from intellitech.bots.base import BotContext, handles
from intellitech.models import Client, EmailMessage

BOT = "email"


def identify_client(ctx: BotContext, sender_address: str) -> Client | None:
    """Match only verified clients on an exact, verified address. Display names are never trusted."""
    if not sender_address:
        return None
    clients = ctx.session.scalars(
        select(Client).where(Client.tenant_id == ctx.tenant_id, Client.verified.is_(True))
    ).all()
    matches = [c for c in clients if sender_address in {a.lower() for a in (c.email_addresses or [])}]
    return matches[0] if len(matches) == 1 else None  # ambiguous -> nobody


@handles("email.ingest", BOT)
def ingest(ctx: BotContext) -> dict:
    new = ctx.mail.fetch_new(limit=int(ctx.payload.get("limit", 50)))
    created = 0
    for msg in new:
        exists = ctx.session.scalar(select(EmailMessage).where(
            EmailMessage.tenant_id == ctx.tenant_id, EmailMessage.provider_message_id == msg.message_id))
        if exists:
            continue  # duplicate protection
        correlation = q.new_correlation_id()
        row = EmailMessage(tenant_id=ctx.tenant_id, provider_message_id=msg.message_id, thread_id=msg.thread_id,
                           sender=msg.sender_address, subject=msg.subject[:500], received_at=msg.received_at,
                           correlation_id=correlation)
        ctx.session.add(row)
        ctx.session.flush()
        ctx.enqueue("email.triage", BOT, {"email_id": row.id}, key=f"triage:{msg.message_id}",
                    correlation_id=correlation)
        ctx.audit("email.received", "email", row.id, message_id=msg.message_id, attachments=len(msg.attachments))
        created += 1
    return {"fetched": len(new), "new": created}


@handles("email.triage", BOT)
def triage(ctx: BotContext) -> dict:
    email = ctx.session.get(EmailMessage, ctx.payload["email_id"])
    if email is None or email.tenant_id != ctx.tenant_id:
        raise q.PermanentError("email not found")
    msg = ctx.mail.get(email.provider_message_id)

    client = identify_client(ctx, msg.sender_address)
    ctx.decide("email.categorize")
    result = ctx.llm.classify_email(msg.sender, msg.subject, msg.body, [a.filename for a in msg.attachments])

    email.client_id = client.id if client else None
    email.categories = result.categories
    email.confidence = result.confidence
    email.status = "triaged"
    ctx.job.client_id = email.client_id
    ctx.audit("email.classified", "email", email.id, categories=result.categories,
              confidence=round(result.confidence, 2), client_verified=bool(client))

    if "spam_phishing" in result.categories:
        ctx.decide("email.quarantine")
        ctx.mail.quarantine(email.provider_message_id)
        email.status = "quarantined"
        ctx.audit("email.quarantined", "email", email.id)
        return {"categories": result.categories, "quarantined": True}

    attachments = [{"index": i, "filename": a.filename, "mime_type": a.mime_type, "size": len(a.data)}
                   for i, a in enumerate(msg.attachments)]
    ctx.enqueue("orchestrator.route", "master", {
        "email_id": email.id,
        "categories": result.categories,
        "confidence": result.confidence,
        "requested_items": result.requested_items,
        "attachments": attachments,
    }, key=f"route:{email.id}", client_id=email.client_id)
    return {"categories": result.categories, "client_id": email.client_id}


@handles("email.prepare_reply", BOT)
def prepare_reply(ctx: BotContext) -> dict:
    email = ctx.session.get(EmailMessage, ctx.payload["email_id"])
    client = ctx.client(email.client_id)
    if client is None:
        raise q.PermanentError("replies are only prepared for verified clients")
    if email.provider_draft_id:  # idempotent: draft already exists
        return {"draft_id": email.provider_draft_id, "reused": True}

    facts: list[str] = ctx.payload.get("facts", [])
    sensitive = bool(ctx.payload.get("sensitive"))
    body = ctx.llm.write_reply(client.name, facts)
    subject = email.subject if email.subject.lower().startswith("re:") else f"Re: {email.subject}"
    draft_id = ctx.mail.create_draft(email.sender, subject, body, email.thread_id)
    email.draft_body = body
    email.provider_draft_id = draft_id
    email.status = "drafted"
    ctx.audit("email.drafted", "email", email.id, draft_id=draft_id, fact_count=len(facts))

    decision = ctx.decide("email.send", sensitive=sensitive)
    send_spec = {"type": "email.send", "bot": BOT, "payload": {"email_id": email.id, "sensitive": sensitive}}
    if decision.bot_may_execute:
        ctx.enqueue(send_spec["type"], BOT, send_spec["payload"], key=f"send:{email.id}")
        return {"draft_id": draft_id, "auto_send": True}
    appr = ctx.request_approval(
        "email.send_sensitive" if sensitive else "email.send",
        f"Send reply to {client.name} <{email.sender}>: \"{subject}\"",
        payload={"email_id": email.id, "preview": body[:2000], "facts": facts},
        on_approve=send_spec,
        required_role=decision.required_role,
        key=f"send:{email.id}",
    )
    return {"draft_id": draft_id, "approval_id": appr.id}


@handles("email.send", BOT)
def send(ctx: BotContext) -> dict:
    email = ctx.session.get(EmailMessage, ctx.payload["email_id"])
    sensitive = bool(ctx.payload.get("sensitive"))
    if sensitive:
        ctx.require_authorization("email.send_sensitive")
    else:
        ctx.require_authorization("email.send", sensitive=False)
    if email.status == "sent":
        return {"already_sent": True}
    if not email.provider_draft_id:
        raise q.PermanentError("no draft to send")
    sent_id = ctx.mail.send_draft(email.provider_draft_id)  # completion only after the provider confirms
    email.status = "sent"
    ctx.audit("email.sent", "email", email.id, provider_sent_id=sent_id,
              approval_id=ctx.payload.get("approval_id"))
    return {"sent_message_id": sent_id}
