"""Intake agent: the front door. Each request becomes one record and one notification, routed to its owner.

Phase 1 covers agency sign-up verification. The platform's own mailbox sends it (the ``platform`` entry of the Google
tokens in production), since a new agency has no mailbox connected yet.
"""

from __future__ import annotations

from urllib.parse import urlencode

from recruitops import audit, providers
from recruitops.agents.base import AgentContext, handles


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
