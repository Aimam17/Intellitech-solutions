"""Intake agent: the front door. Each request becomes one record and one notification, routed to its owner.

Notifications to the agency say what arrived and link to it; they never carry the person's details. Agency sign-up
verification is sent The platform's own mailbox sends it (the ``platform`` entry of the Google
tokens in production), since a new agency has no mailbox connected yet.
"""

from __future__ import annotations

from urllib.parse import urlencode

from recruitops import audit, providers
from recruitops.agents.base import AgentContext, handles


@handles("intake.notify", "intake")
def notify(ctx: AgentContext) -> dict:
    """One task and one email to the agency's owners for each inquiry or sign-up."""
    from sqlalchemy import select

    from recruitops.models import Membership, Task

    kind, rid = ctx.payload["kind"], ctx.payload["id"]
    title = {"inquiry": "New employer inquiry", "candidate": "New candidate sign-up"}[kind]
    path = {"inquiry": f"/#inquiries/{rid}", "candidate": f"/#candidates/{rid}"}[kind]
    ctx.session.add(Task(tenant_id=ctx.tenant_id, kind=kind, title=title, detail={"ref": rid, "path": path}))
    owners = list(ctx.session.scalars(select(Membership.email).where(Membership.tenant_id == ctx.tenant_id,
                                                                     Membership.role.in_(["owner", "lead"]))))
    base = ctx.settings.public_base_url.rstrip("/")
    mail = providers.mail_for(ctx.tenant_id, ctx.settings)
    for to in owners:
        mail.send_draft(mail.create_draft(to, title, f"{title} arrived. Open it here:\n{base}{path}\n"))
    audit.record(ctx.session, ctx.tenant_id, "agent:intake", "intake.notified", kind, rid, ctx.job.correlation_id,
                 recipients=len(owners))
    return {"notified": len(owners)}


@handles("intake.agency_verification", "intake")
def agency_verification(ctx: AgentContext) -> dict:
    from recruitops.saas import verify_token

    t = ctx.tenant
    email = (t.signup or {}).get("owner_email")
    if t.subscription_status != "pending_verification" or not email:
        return {"skipped": t.subscription_status}
    base = ctx.settings.public_base_url.rstrip("/")
    link = f"{base}/api/v1/agencies/verify?{urlencode({'agency': t.id, 'token': verify_token(t.id, email)})}"
    body = (f"Hello {t.signup.get('owner_name', '')},\n\nPlease confirm this address to finish signing up "
            f"{t.name}:\n\n{link}\n\nIf you did not sign up, ignore this email; nothing else will be sent.\n")
    mail = providers.mail_for("platform", ctx.settings)
    sent = mail.send_draft(mail.create_draft(email, "Confirm your email address", body))
    audit.record(ctx.session, t.id, "agent:intake", "agency.verification_sent", "tenant", t.id, ctx.job.correlation_id)
    return {"sent": bool(sent)}
