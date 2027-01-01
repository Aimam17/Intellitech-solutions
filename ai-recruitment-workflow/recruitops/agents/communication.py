"""Communication agent: drafts outreach, sends approved or templated messages, reads replies.

Rules: first contact is always reviewed; suppressed addresses are never contacted; a reply asking not to be
contacted is honoured at once; the daily first-contact limit protects the agency's sending reputation and keeps
outreach personal rather than bulk.
"""

from __future__ import annotations

import hashlib

from sqlalchemy import func, select

from recruitops import pipeline, templates
from recruitops.agents.base import AgentContext, NotAuthorized, handles
from recruitops.auth import issue_portal_link
from recruitops.models import (
    Application,
    Candidate,
    Message,
    Requisition,
    Suppression,
    utcnow,
)

ENGAGED_STAGES = {"interested", "screening", "assessment", "interview", "submitted", "employer_interview", "offer", "placed"}
# Legally required notices: sent even to suppressed addresses, and without the marketing opt-out footer.
LEGALLY_REQUIRED = {"notice", "adverse_explanation", "fcra_pre_adverse", "fcra_final"}


def is_suppressed(session, tenant_id: str, email: str) -> bool:
    email = email.strip().lower()
    hashed = f"sha256:{hashlib.sha256(email.encode()).hexdigest()}"
    return session.scalar(select(Suppression.id).where(Suppression.tenant_id == tenant_id,
                                                       Suppression.email.in_([email, hashed]))) is not None


# Replies to something the person started themselves (a sign-up), sent once, to the address they gave.
SELF_INITIATED = {"signup_welcome", "career_trial_reminder", "career_trial_ended"}


def engaged(session, candidate_id: str | None, purpose: str | None = None) -> bool:
    if purpose in SELF_INITIATED:
        return True
    if not candidate_id:
        return False
    return session.scalar(select(Application.id).where(Application.candidate_id == candidate_id,
                                                       Application.stage.in_(ENGAGED_STAGES)).limit(1)) is not None


def sender_name(ctx: AgentContext) -> str:
    b = ctx.tenant.branding or {}
    return b.get("sender_name") or b.get("display_name") or ctx.tenant.name


def queue_message(ctx: AgentContext, *, to: str, subject: str, body: str, purpose: str, candidate_id: str | None = None,
                  employer_contact_id: str | None = None, lead_id: str | None = None, key: str | None = None) -> Message:
    """Create a message and either send it now (policy allows) or put it in the review queue."""
    if purpose not in LEGALLY_REQUIRED:
        body = body + templates.OPT_OUT
    msg = Message(tenant_id=ctx.tenant_id, candidate_id=candidate_id, employer_contact_id=employer_contact_id,
                  lead_id=lead_id, direction="out", purpose=purpose, to_address=to, subject=subject, body=body,
                  status="draft", drafted_by=f"agent:{ctx.agent}")
    ctx.session.add(msg)
    ctx.session.flush()
    action = action_for(ctx, msg)
    d = ctx.decide(action, engaged=engaged(ctx.session, candidate_id, purpose))
    if d.agent_may_execute:
        ctx.enqueue("communication.send", "communication", {"message_id": msg.id}, key=f"send:{msg.id}")
    else:
        msg.status = "pending_approval"
        ctx.request_approval(action, f"Send '{subject}' to {to}", payload={"message_id": msg.id},
                             on_approve={"type": "communication.send", "agent": "communication",
                                         "payload": {"message_id": msg.id}},
                             required_role=d.required_role, key=key or f"msg:{msg.id}")
    return msg


def action_for(ctx: AgentContext, msg: Message) -> str:
    if msg.purpose == "first_outreach":
        return "message.first_outreach"
    if msg.purpose == "follow_up":
        return "message.follow_up"
    if msg.purpose == "pitch":
        return "lead.pitch"
    if msg.purpose == "notice":
        return "notice.ai_use"
    if msg.purpose == "adverse_explanation":
        return "notice.adverse_explanation"
    if msg.purpose == "fcra_pre_adverse":
        return "fcra.pre_adverse"
    if msg.purpose == "fcra_final":
        return "fcra.final_adverse"
    if msg.purpose in templates.TRANSACTIONAL:
        return "message.transactional"
    return "message.free_text"


@handles("communication.send", "communication")
def send(ctx: AgentContext) -> dict:
    msg = ctx.owned(Message, ctx.payload.get("message_id"))
    if msg is None:
        raise NotAuthorized("message.send", "message not found for this agency")
    if msg.status == "sent":
        return {"already_sent": msg.provider_message_id}
    ctx.require_authorization(action_for(ctx, msg), engaged=engaged(ctx.session, msg.candidate_id, msg.purpose))
    if msg.purpose not in LEGALLY_REQUIRED:
        if is_suppressed(ctx.session, ctx.tenant_id, msg.to_address):
            msg.status = "failed"
            raise NotAuthorized("message.send", "address is on the do-not-contact list")
        cand = ctx.owned(Candidate, msg.candidate_id)
        if cand is not None and cand.do_not_contact:
            msg.status = "failed"
            raise NotAuthorized("message.send", "candidate asked not to be contacted")
    if msg.purpose == "first_outreach":
        start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        sent_today = ctx.session.scalar(select(func.count(Message.id)).where(
            Message.tenant_id == ctx.tenant_id, Message.purpose == "first_outreach", Message.status == "sent",
            Message.sent_at >= start))
        if sent_today >= ctx.settings.outreach_daily_limit:
            from recruitops.queue import Reschedule

            raise Reschedule(3600 * 3, "daily first-contact limit reached")
    draft_id = ctx.mail.create_draft(msg.to_address, msg.subject, msg.body, msg.thread_id)
    msg.provider_message_id = ctx.mail.send_draft(draft_id)
    msg.status, msg.sent_at = "sent", utcnow()
    approval_id = ctx.payload.get("approval_id")
    if approval_id:
        from recruitops.models import Approval

        msg.approved_by = ctx.session.get(Approval, approval_id).decided_by
    if msg.candidate_id:
        cand = ctx.owned(Candidate, msg.candidate_id)
        cand.last_activity_at = utcnow()
        if msg.purpose == "first_outreach":
            for app in list(ctx.session.scalars(select(Application).where(Application.candidate_id == cand.id,
                                                                          Application.stage == "sourced"))):
                pipeline.move(ctx.session, app, "contacted", "agent:communication", ctx.settings)
    ctx.audit("message.sent", "message", msg.id, purpose=msg.purpose, approved_by=msg.approved_by)
    return {"sent": msg.provider_message_id}


@handles("communication.draft_outreach", "communication")
def draft_outreach(ctx: AgentContext) -> dict:
    """First contact for a sourced candidate. Uses only the role and the candidate's own professional headline."""
    app = ctx.application()
    cand = ctx.candidate(app.candidate_id) if app else None
    if app is None or cand is None:
        return {"skipped": "not found"}
    if cand.do_not_contact or is_suppressed(ctx.session, ctx.tenant_id, cand.email):
        return {"skipped": "do not contact"}
    if cand.license_id:
        from recruitops.models import DataLicense

        lic = ctx.owned(DataLicense, cand.license_id)
        if lic is None or "recruiting_outreach" not in (lic.permitted_uses or []) or (
                lic.expires_on and lic.expires_on < utcnow().date()):
            ctx.create_task("licence", f"Licence does not permit outreach to {cand.full_name}", application_id=app.id)
            return {"skipped": "licence does not permit outreach"}
    req = ctx.session.get(Requisition, app.requisition_id)
    draft = ctx.llm.draft_outreach({"first_name": cand.first_name, "headline": cand.headline or "",
                                    "role_title": req.title, "work_mode": req.work_mode, "location": req.location or "",
                                    "sender_name": sender_name(ctx)})
    msg = queue_message(ctx, to=cand.email, subject=draft.subject, body=draft.body, purpose="first_outreach",
                        candidate_id=cand.id, key=f"outreach:{app.id}")
    return {"message_id": msg.id, "status": msg.status}


@handles("communication.template", "communication")
def send_template(ctx: AgentContext) -> dict:
    cand = ctx.candidate()
    if cand is None:
        return {"skipped": "candidate not found"}
    values = {"first_name": cand.first_name, "agency": (ctx.tenant.branding or {}).get("display_name") or ctx.tenant.name,
              "sender": sender_name(ctx), "days": ctx.settings.portal_link_days, **ctx.payload.get("values", {})}
    if ctx.payload.get("with_portal_link"):
        values["link"] = issue_portal_link(ctx.session, ctx.tenant_id, "candidate", cand.id)
    subject, body = templates.render(ctx.payload["template"], **values)
    msg = queue_message(ctx, to=cand.email, subject=subject, body=body, purpose=ctx.payload["template"],
                        candidate_id=cand.id, key=ctx.payload.get("key"))
    return {"message_id": msg.id, "status": msg.status}


@handles("communication.ingest", "communication")
def ingest(ctx: AgentContext) -> dict:
    """Read new mail, match it to candidates, honour opt-outs, and move people who said yes to 'interested'."""
    handled = 0
    for mail in ctx.mail.fetch_new(limit=50):
        if ctx.session.scalar(select(Message.id).where(Message.tenant_id == ctx.tenant_id,
                                                       Message.provider_message_id == mail.message_id)):
            continue
        cand = ctx.session.scalar(select(Candidate).where(Candidate.tenant_id == ctx.tenant_id,
                                                          Candidate.email == mail.sender_address))
        intent, summary = ctx.llm.classify_reply(mail.body)
        msg = Message(tenant_id=ctx.tenant_id, candidate_id=cand.id if cand else None, direction="in", purpose="reply",
                      to_address=mail.sender_address, subject=mail.subject[:300], body=mail.body[:20000],
                      status="received", provider_message_id=mail.message_id, thread_id=mail.thread_id, intent=intent,
                      drafted_by="external")
        ctx.session.add(msg)
        handled += 1
        if intent == "unsubscribe":
            if not is_suppressed(ctx.session, ctx.tenant_id, mail.sender_address):
                ctx.session.add(Suppression(tenant_id=ctx.tenant_id, email=mail.sender_address, reason="unsubscribe_reply"))
            if cand:
                cand.do_not_contact = True
            ctx.audit("contact.suppressed", "candidate", cand.id if cand else None, reason="unsubscribe reply")
            continue
        if cand is None:
            continue
        cand.last_activity_at = utcnow()
        apps = list(ctx.session.scalars(select(Application).where(Application.candidate_id == cand.id,
                                                                  Application.stage.in_(["sourced", "contacted"]))))
        if intent == "interested" and apps:
            # Interest is not consent: ask them to confirm how their data may be used before screening.
            ctx.enqueue("communication.template", "communication",
                        {"candidate_id": cand.id, "template": "consent_request", "with_portal_link": True,
                         "values": {"role": ctx.session.get(Requisition, apps[0].requisition_id).title},
                         "key": f"consent-request:{apps[0].id}"},
                        key=f"consent-request-job:{apps[0].id}", candidate_id=cand.id)
        elif intent in ("not_interested",):
            for app in apps:
                pipeline.move(ctx.session, app, "withdrawn", f"candidate:{cand.id}", ctx.settings,
                              note="Candidate declined by reply")
        if intent in ("question", "scheduling", "other", "interested", "not_interested"):
            ctx.create_task("reply", f"Reply from {cand.full_name}: {summary or intent}", candidate_id=cand.id,
                            detail={"message_id": msg.id, "intent": intent})
    return {"messages": handled}
