"""CRM routes: contacts and imports, suppression, leads and scoring, sequences, replies, meetings, proposals, spend."""

from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from mktflow import audit, providers
from mktflow.apiutil import MANAGER, MARKETER, OWNER, VIEWER, enqueue, owned, row_dict, tenant
from mktflow.auth import Principal, current_principal
from mktflow.config import get_settings
from mktflow.db import get_session
from mktflow.models import (
    PIPELINE,
    Account,
    Campaign,
    Contact,
    ContentItem,
    Lead,
    Meeting,
    Message,
    Proposal,
    Sequence,
    Spend,
    Suppression,
    utcnow,
)
from mktflow.services import booking, contacts, privacy, scoring

router = APIRouter(prefix="/tenants/{tenant_id}", dependencies=[Depends(current_principal)])


# ---------------------------------------------------------------------------------------------- contacts
@router.post("/contacts/import", status_code=202)
async def import_contacts(tenant_id: str, source: str = Form(..., min_length=3, max_length=80),
                          basis: str = Form(..., pattern="^(consent|legitimate_interest_b2b|existing_customer)$"),
                          consent_text: str | None = Form(None, max_length=2000), campaign_id: str | None = Form(None),
                          file: UploadFile = File(...), p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    """Import contacts from an authorized source with its lawful basis. Suppressed contacts are skipped."""
    from mktflow.api import _store_csv

    try:
        contacts.check_source(source)
    except contacts.ImportRefused as e:
        raise HTTPException(422, str(e)) from e
    if basis == "consent" and not consent_text:
        raise HTTPException(422, "describe what people consented to (the text they saw, where and when)")
    if campaign_id:
        owned(s.get(Campaign, campaign_id), tenant_id, "campaign")
    key = await _store_csv(tenant_id, file, "imports")
    audit.record(s, tenant_id, p.actor, "contacts.import_requested", "import", None, source=source, basis=basis)
    return {"job_id": enqueue(s, tenant_id, "leads.import", "lead_discovery", key=f"import:{key}", document_key=key, source=source,
                              basis=basis, consent_text=consent_text, campaign_id=campaign_id).id}


class DiscoverIn(BaseModel):
    limit: int = Field(default=25, ge=1, le=200)
    campaign_id: str | None = None


@router.post("/leads/discover", status_code=202)
def discover(tenant_id: str, body: DiscoverIn, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    if get_settings().lead_data_provider == "none":
        raise HTTPException(409, "no lead data provider is configured: import a CSV from an authorized source")
    return {"job_id": enqueue(s, tenant_id, "leads.discover", "lead_discovery", key=f"discover:{secrets.token_hex(6)}",
                              **body.model_dump(exclude_none=True)).id}


@router.get("/contacts/{contact_id}/export")
def export_contact(tenant_id: str, contact_id: str, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Contact, contact_id), tenant_id, "contact")
    audit.record(s, tenant_id, p.actor, "contact.exported", "contact", c.id)
    return privacy.export_contact(s, c)


class EraseIn(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


@router.delete("/contacts/{contact_id}")
def erase_contact(tenant_id: str, contact_id: str, body: EraseIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Contact, contact_id), tenant_id, "contact")
    return privacy.delete_contact(s, c, p.actor, body.reason)


# ---------------------------------------------------------------------------------------------- suppression
class SuppressIn(BaseModel):
    value: str = Field(min_length=3, max_length=320)
    reason: str = Field(default="do_not_contact", pattern="^(opt_out|bounce|complaint|do_not_contact|manual)$")


@router.get("/suppressions")
def list_suppressions(tenant_id: str, q: str | None = None, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Suppression).where(Suppression.tenant_id == tenant_id)
    if q:
        stmt = stmt.where(Suppression.value.contains(q.lower()))
    return [row_dict(x) for x in s.scalars(stmt.order_by(Suppression.created_at.desc()).limit(500))]


@router.post("/suppressions", status_code=201)
def add_suppression(tenant_id: str, body: SuppressIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    row = contacts.suppress(s, tenant_id, body.value, body.reason, f"staff:{p.email}")
    from mktflow.models import Enrollment

    c = s.scalar(select(Contact).where(Contact.tenant_id == tenant_id, Contact.email == body.value.strip().lower()))
    if c is not None:
        for e in s.scalars(select(Enrollment).where(Enrollment.contact_id == c.id, Enrollment.status == "active")):
            e.status, e.stop_reason, e.next_send_at = "stopped", "suppressed", None
    audit.record(s, tenant_id, p.actor, "suppression.added", "suppression", row.id, reason=body.reason)
    return row_dict(row)


@router.delete("/suppressions/{suppression_id}")
def remove_suppression(tenant_id: str, suppression_id: str, body: EraseIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    """Only an owner, with the person's documented request (for example they re-subscribed in writing)."""
    row = owned(s.get(Suppression, suppression_id), tenant_id, "suppression")
    if row.reason in ("bounce", "complaint"):
        raise HTTPException(409, "bounces and complaints stay suppressed")
    s.delete(row)
    audit.record(s, tenant_id, p.actor, "suppression.removed", "suppression", suppression_id, reason=body.reason)
    return {"removed": True}


# ---------------------------------------------------------------------------------------------- leads
def _lead_view(s: Session, lead: Lead) -> dict:
    c = s.get(Contact, lead.contact_id) if lead.contact_id else None
    a = s.get(Account, lead.account_id) if lead.account_id else None
    return {**row_dict(lead), "contact": row_dict(c, "consent") if c else None, "account": row_dict(a) if a else None}


@router.get("/leads")
def list_leads(tenant_id: str, stage: str | None = None, band: str | None = None, q: str | None = None, limit: int = Query(200, le=1000),
               _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Lead).where(Lead.tenant_id == tenant_id)
    if stage:
        stmt = stmt.where(Lead.stage == stage)
    if band:
        stmt = stmt.where(Lead.band == band)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.outerjoin(Contact, Contact.id == Lead.contact_id).outerjoin(Account, Account.id == Lead.account_id).where(
            or_(func.lower(Contact.email).like(like), func.lower(Account.name).like(like), func.lower(Contact.last_name).like(like)))
    return [_lead_view(s, ld) for ld in s.scalars(stmt.order_by(Lead.score.desc().nullslast(), Lead.created_at.desc()).limit(limit))]


@router.get("/leads/{lead_id}")
def get_lead(tenant_id: str, lead_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    lead = owned(s.get(Lead, lead_id), tenant_id, "lead")
    out = _lead_view(s, lead)
    if lead.contact_id:
        out["messages"] = [row_dict(m) for m in s.scalars(select(Message).where(Message.contact_id == lead.contact_id).order_by(Message.created_at))]
    out["meetings"] = [row_dict(m) for m in s.scalars(select(Meeting).where(Meeting.lead_id == lead.id))]
    out["proposals"] = [row_dict(x, "pdf_key") for x in s.scalars(select(Proposal).where(Proposal.lead_id == lead.id))]
    out["weights"] = scoring.WEIGHTS
    return out


class LeadPatch(BaseModel):
    stage: str | None = Field(default=None, pattern="^(" + "|".join(PIPELINE) + ")$")
    owner_email: str | None = Field(default=None, max_length=320)
    lost_reason: str | None = Field(default=None, max_length=300)
    offer: str | None = Field(default=None, max_length=120)


@router.patch("/leads/{lead_id}")
def update_lead(tenant_id: str, lead_id: str, body: LeadPatch, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    lead = owned(s.get(Lead, lead_id), tenant_id, "lead")
    if body.stage and body.stage != lead.stage:
        lead.stage, lead.stage_changed_at = body.stage, utcnow()
        if body.stage in ("closed_won", "closed_lost"):
            lead.closed_at = utcnow()
        audit.record(s, tenant_id, p.actor, "lead.stage", "lead", lead.id, stage=body.stage)
    for k in ("owner_email", "lost_reason", "offer"):
        if getattr(body, k) is not None:
            setattr(lead, k, getattr(body, k))
    return _lead_view(s, lead)


class FactorIn(BaseModel):
    factor: str = Field(pattern="^(icp_fit|intent|budget|access|timing)$")
    value: float | None = Field(default=None, ge=0, le=100)  # None: back to unknown
    evidence: str = Field(min_length=3, max_length=500)


@router.put("/leads/{lead_id}/factors")
def set_factor(tenant_id: str, lead_id: str, body: FactorIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    """A person's assessment of one factor, with the evidence; rules no longer override it."""
    lead = owned(s.get(Lead, lead_id), tenant_id, "lead")
    lead.factors = {**(lead.factors or {}), body.factor: {"value": body.value, "evidence": body.evidence, "by": p.actor}}
    job = enqueue(s, tenant_id, "lead.score", "qualification", key=f"score:{lead.id}:{secrets.token_hex(4)}", lead_id=lead.id)
    return {"job_id": job.id}


class DeclaredIn(BaseModel):
    budget_monthly: float | None = Field(default=None, ge=0)
    timeline: str | None = Field(default=None, pattern="^(now|asap|this_month|this_quarter|1-3_months|later|unknown)$")


@router.put("/leads/{lead_id}/declared")
def set_declared(tenant_id: str, lead_id: str, body: DeclaredIn, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    """What the prospect told us (budget, timeline): feeds the budget and timing factors."""
    lead = owned(s.get(Lead, lead_id), tenant_id, "lead")
    lead.factors = {**(lead.factors or {}), "_declared": {**(lead.factors or {}).get("_declared", {}), **body.model_dump(exclude_none=True)}}
    return {"job_id": enqueue(s, tenant_id, "lead.score", "qualification", key=f"score:{lead.id}:{secrets.token_hex(4)}", lead_id=lead.id).id}


class ReplyIn(BaseModel):
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=10000)


@router.post("/leads/{lead_id}/reply")
def reply(tenant_id: str, lead_id: str, body: ReplyIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    """A one-to-one reply a person wrote. Their sending it is the approval (policy ``message.reply``)."""
    from mktflow.api import run_job_or_approval

    lead = owned(s.get(Lead, lead_id), tenant_id, "lead")
    if not lead.contact_id:
        raise HTTPException(409, "this lead has no contact")
    m = Message(tenant_id=tenant_id, contact_id=lead.contact_id, campaign_id=lead.campaign_id, direction="out", subject=body.subject,
                body=body.body, status="draft")
    s.add(m)
    s.flush()
    return run_job_or_approval(s, tenant_id, p, "message.reply", f"Reply to lead {lead.id}", ("message.send", "email_outreach", {"message_id": m.id}),
                               campaign_id=lead.campaign_id)


# ---------------------------------------------------------------------------------------------- sequences
class SequenceIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    steps: list[dict] = Field(min_length=1)  # [{"content_id", "delay_days"}]
    daily_limit: int = Field(default=50, ge=1, le=500)


@router.post("/campaigns/{campaign_id}/sequences", status_code=201)
def create_sequence(tenant_id: str, campaign_id: str, body: SequenceIn, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Campaign, campaign_id), tenant_id, "campaign")
    if len(body.steps) > get_settings().sequence_max_steps:
        raise HTTPException(422, f"at most {get_settings().sequence_max_steps} steps")
    steps = []
    for i, st in enumerate(body.steps):
        item = owned(s.get(ContentItem, st.get("content_id")), tenant_id, "content")
        if item.kind != "email":
            raise HTTPException(422, "sequence steps are emails")
        steps.append({"content_id": item.id, "delay_days": 0 if i == 0 else max(1, min(30, int(st.get("delay_days", 3))))})
    seq = Sequence(tenant_id=tenant_id, campaign_id=c.id, name=body.name, steps=steps,
                   daily_limit=min(body.daily_limit, get_settings().email_daily_limit))
    s.add(seq)
    s.flush()
    return row_dict(seq)


@router.post("/sequences/{sequence_id}/submit")
def submit_sequence(tenant_id: str, sequence_id: str, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    """Every step must be approved email content; then a manager approves the sequence itself (who, how often, how many)."""
    from mktflow.api import run_job_or_approval

    seq = owned(s.get(Sequence, sequence_id), tenant_id, "sequence")
    if seq.status not in ("draft",):
        raise HTTPException(409, f"sequence is {seq.status}")
    for st in seq.steps:
        item = s.get(ContentItem, st["content_id"])
        if item is None or item.status != "approved":
            raise HTTPException(409, "approve every step's email first")
    c = s.get(Campaign, seq.campaign_id)
    summary = f"Sequence '{seq.name}' for '{c.name}': {len(seq.steps)} emails, up to {seq.daily_limit}/day, audience {c.audience or 'all eligible'}"
    seq.status = "pending_approval"
    return run_job_or_approval(s, tenant_id, p, "outreach.sequence", summary,
                               ("outreach.approve_sequence", "email_outreach", {"sequence_id": seq.id}), campaign_id=c.id,
                               dedupe=f"sequence:{seq.id}")


@router.get("/sequences")
def list_sequences(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    from mktflow.models import Enrollment

    out = []
    for seq in s.scalars(select(Sequence).where(Sequence.tenant_id == tenant_id)):
        counts = dict(s.execute(select(Enrollment.status, func.count()).where(Enrollment.sequence_id == seq.id).group_by(Enrollment.status)).all())
        out.append({**row_dict(seq), "enrollments": counts})
    return out


# ---------------------------------------------------------------------------------------------- meetings
class MeetingIn(BaseModel):
    starts_at: datetime
    minutes: int = Field(default=30, ge=10, le=240)
    kind: str = Field(default="demo", pattern="^(demo|assessment|consultation|pilot_call)$")
    notes: str | None = Field(default=None, max_length=2000)


@router.post("/leads/{lead_id}/meetings", status_code=201)
def book(tenant_id: str, lead_id: str, body: MeetingIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    from mktflow.agents.sales import set_stage

    lead = owned(s.get(Lead, lead_id), tenant_id, "lead")
    start = body.starts_at.replace(tzinfo=None)
    end = start + timedelta(minutes=body.minutes)
    clash = s.scalar(select(Meeting.id).where(Meeting.tenant_id == tenant_id, Meeting.status == "booked", Meeting.starts_at < end,
                                              Meeting.ends_at > start))
    if clash:
        raise HTTPException(409, "that time is taken")
    m = Meeting(tenant_id=tenant_id, lead_id=lead.id, contact_id=lead.contact_id, kind=body.kind, starts_at=start, ends_at=end,
                host_email=p.email, notes=body.notes)
    s.add(m)
    set_stage(lead, "demo_booked")
    s.flush()
    if lead.contact_id:
        enqueue(s, tenant_id, "meeting.confirm", "sales_crm", key=f"confirm:{m.id}", meeting_id=m.id)
    return row_dict(m)


@router.get("/meetings")
def meetings(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(m) for m in s.scalars(select(Meeting).where(Meeting.tenant_id == tenant_id, Meeting.starts_at >= utcnow() - timedelta(days=30))
                                           .order_by(Meeting.starts_at))]


class MeetingPatch(BaseModel):
    status: str = Field(pattern="^(held|no_show|cancelled)$")
    notes: str | None = Field(default=None, max_length=2000)


@router.patch("/meetings/{meeting_id}")
def update_meeting(tenant_id: str, meeting_id: str, body: MeetingPatch, _: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    m = owned(s.get(Meeting, meeting_id), tenant_id, "meeting")
    m.status = body.status
    m.notes = body.notes or m.notes
    return row_dict(m)


@router.get("/booking/slots")
def staff_slots(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return booking.slots(s, tenant(s, tenant_id))


# ---------------------------------------------------------------------------------------------- proposals
class ProposalIn(BaseModel):
    offer: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=4000)


@router.post("/leads/{lead_id}/proposals", status_code=202)
def draft_proposal(tenant_id: str, lead_id: str, body: ProposalIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    lead = owned(s.get(Lead, lead_id), tenant_id, "lead")
    return {"job_id": enqueue(s, tenant_id, "proposal.draft", "sales_crm", key=f"proposal:{lead.id}:{secrets.token_hex(4)}", lead_id=lead.id,
                              created_by=p.email, **body.model_dump(exclude_none=True)).id}


@router.get("/proposals/{proposal_id}/pdf")
def proposal_pdf(tenant_id: str, proposal_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> Response:
    prop = owned(s.get(Proposal, proposal_id), tenant_id, "proposal")
    if not prop.pdf_key:
        raise HTTPException(404, "not rendered")
    return Response(providers.store_for(get_settings()).get(prop.pdf_key), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{prop.number}.pdf"'})


@router.post("/proposals/{proposal_id}/send")
def send_proposal(tenant_id: str, proposal_id: str, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    from mktflow.api import run_job_or_approval

    prop = owned(s.get(Proposal, proposal_id), tenant_id, "proposal")
    if prop.status not in ("draft",):
        raise HTTPException(409, f"proposal is {prop.status}")
    out = run_job_or_approval(s, tenant_id, p, "proposal.send", f"Send proposal {prop.number}: {prop.offer} at ${prop.price:,.2f}/{prop.interval}",
                              ("proposal.send", "sales_crm", {"proposal_id": prop.id}), dedupe=f"proposal:{prop.id}")
    prop.status = "pending_approval" if out["status"] == "pending_approval" else prop.status
    return out


class OutcomeIn(BaseModel):
    won: bool
    reason: str | None = Field(default=None, max_length=300)


@router.post("/proposals/{proposal_id}/outcome")
def proposal_outcome(tenant_id: str, proposal_id: str, body: OutcomeIn, p: Principal = Depends(MARKETER), s: Session = Depends(get_session)) -> dict:
    from mktflow.agents.sales import set_stage

    prop = owned(s.get(Proposal, proposal_id), tenant_id, "proposal")
    prop.status, prop.decided_at = ("won" if body.won else "lost"), utcnow()
    lead = s.get(Lead, prop.lead_id)
    set_stage(lead, "closed_won" if body.won else "closed_lost")
    if not body.won:
        lead.lost_reason = body.reason
    audit.record(s, tenant_id, p.actor, "proposal.outcome", "proposal", prop.id, won=body.won)
    return row_dict(prop, "pdf_key")


# ---------------------------------------------------------------------------------------------- spend
@router.post("/spend/import", status_code=202)
async def import_spend(tenant_id: str, file: UploadFile = File(...), _: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    from mktflow.api import _store_csv

    key = await _store_csv(tenant_id, file, "spend")
    return {"job_id": enqueue(s, tenant_id, "ads.spend_import", "paid_ads", key=f"spend:{key}", document_key=key).id}


class SpendIn(BaseModel):
    campaign_id: str | None = None
    channel: str = Field(min_length=2, max_length=30)
    day: date
    amount: Decimal = Field(ge=0, le=1_000_000)


@router.post("/spend", status_code=201)
def add_spend(tenant_id: str, body: SpendIn, p: Principal = Depends(MANAGER), s: Session = Depends(get_session)) -> dict:
    """Manual spend (tools, sponsorships, fees) so CAC counts everything."""
    if body.campaign_id:
        owned(s.get(Campaign, body.campaign_id), tenant_id, "campaign")
    row = s.scalar(select(Spend).where(Spend.tenant_id == tenant_id, Spend.campaign_id == body.campaign_id, Spend.channel == body.channel,
                                       Spend.day == body.day, Spend.source == "manual"))
    if row is None:
        row = Spend(tenant_id=tenant_id, source="manual", **body.model_dump())
        s.add(row)
    row.amount = body.amount
    s.flush()
    enqueue(s, tenant_id, "spend.guard", "paid_ads", key=f"spend-guard:manual:{row.id}:{secrets.token_hex(3)}")
    audit.record(s, tenant_id, p.actor, "spend.recorded", "spend", row.id, amount=str(body.amount))
    return row_dict(row)
