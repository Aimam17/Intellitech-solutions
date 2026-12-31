"""Opt-in interview reminders by text message.

A candidate turns them on in their portal: they enter a US or Canadian mobile number and agree to the consent text
(consent purpose ``sms_reminders``, versioned like every other consent). Nobody else can turn them on for them.
They turn them off in the portal or by replying STOP; either revokes the consent and clears the number.

What a reminder says: the agency's name, the interview's date, time and length, and a pointer to the portal. It
never names the employer, the role or the interviewers, since a text can show on a locked screen.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from recruitops import audit, compliance
from recruitops.auth import PortalSubject, candidate_portal
from recruitops.config import get_settings
from recruitops.db import get_session
from recruitops.integrations.sms import STOP_WORDS, mask, normalize_us_phone, verify_twilio_signature
from recruitops.models import Candidate, Tenant

PURPOSE = "sms_reminders"
portal = APIRouter(prefix="/portal/api/candidate", tags=["portal"])
webhooks = APIRouter()


def _agency_name(s: Session, tenant_id: str) -> str:
    t = s.get(Tenant, tenant_id)
    return ((t.branding or {}).get("display_name") or t.name) if t else "your recruiter"


def offered() -> bool:
    return get_settings().sms_provider != "off"


def opted_in(s: Session, c: Candidate) -> bool:
    return bool(c.sms_phone) and compliance.has_consent(s, c.id, PURPOSE)


def _me(p: PortalSubject) -> Candidate:
    if p.candidate is None:
        raise HTTPException(401, "this link is no longer valid")
    return p.candidate


@portal.get("/text-reminders")
def get_text_reminders(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    c = _me(p)
    _, text = compliance.consent_text(PURPOSE, agency=_agency_name(s, c.tenant_id))
    on = opted_in(s, c)
    return {"offered": offered(), "on": on, "phone": mask(c.sms_phone) if on else None, "consent_text": text}


class TextRemindersIn(BaseModel):
    phone: str = Field(min_length=10, max_length=25)
    agree: bool  # the candidate ticked the box showing the consent text


@portal.put("/text-reminders")
def turn_on(body: TextRemindersIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    if not offered():
        raise HTTPException(404, "text reminders are not offered")
    if not body.agree:
        raise HTTPException(422, [{"loc": ["body", "agree"], "msg": "tick the box to agree to text reminders"}])
    phone = normalize_us_phone(body.phone)
    if phone is None:
        raise HTTPException(422, [{"loc": ["body", "phone"], "msg": "enter a 10-digit US or Canadian mobile number"}])
    c = _me(p)
    c.sms_phone = phone
    compliance.record_consent(s, c, PURPOSE, True, "portal", p.actor, agency=_agency_name(s, c.tenant_id))
    audit.record(s, c.tenant_id, p.actor, "sms_reminders.on", "candidate", c.id)
    return {"on": True, "phone": mask(phone)}


def turn_off(s: Session, c: Candidate, actor: str, via: str) -> None:
    c.sms_phone = None
    compliance.record_consent(s, c, PURPOSE, False, via, actor, agency=_agency_name(s, c.tenant_id))
    audit.record(s, c.tenant_id, actor, "sms_reminders.off", "candidate", c.id, via=via)


@portal.delete("/text-reminders")
def delete_text_reminders(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    c = _me(p)
    if c.sms_phone or compliance.has_consent(s, c.id, PURPOSE):
        turn_off(s, c, p.actor, "portal")
    return {"on": False}


# ============================================================================================ replies (STOP)
@webhooks.post("/webhooks/sms/twilio", include_in_schema=False)
async def twilio_reply(request: Request, s: Session = Depends(get_session)) -> Response:
    """A reply to a reminder. STOP (and its synonyms) turns reminders off for that number at every agency.
    Runs unbound by agency (platform work): the number is all the request carries."""
    settings = get_settings()
    form = {k: str(v) for k, v in (await request.form()).items()}
    if settings.sms_provider == "twilio":
        url = settings.public_base_url.rstrip("/") + "/webhooks/sms/twilio"
        if not (settings.twilio_auth_token and verify_twilio_signature(
                url, form, request.headers.get("X-Twilio-Signature", ""), settings.twilio_auth_token)):
            raise HTTPException(403, "signature check failed")
    elif settings.sms_provider != "fake" or settings.is_production:
        raise HTTPException(404, "not found")
    phone = normalize_us_phone(form.get("From", ""))
    word = form.get("Body", "").strip().upper()
    if phone and word in STOP_WORDS:
        for c in s.scalars(select(Candidate).where(Candidate.sms_phone == phone)).all():
            turn_off(s, c, "sms:reply", "sms_reply")
    # An empty TwiML response: Twilio's own STOP handling sends the carrier-required confirmation.
    return Response('<?xml version="1.0" encoding="UTF-8"?><Response/>', media_type="application/xml")


def reminder_text(agency: str, when: str, minutes: int) -> str:
    return (f"{agency}: reminder of your interview {when} ({minutes} min). Details are in your candidate portal. "
            "Reply STOP to stop these texts.")
