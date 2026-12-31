"""Sales inbox, versioned candidate briefs, per-search client access and the client assistant (build plan phase 5).

Edits to an inquiry or a brief need ``If-Match: <version>`` (the ``ETag`` of the last read). Without it the API
answers 428; if someone else changed the record first it answers 412 with the current version, and nothing changes.

Briefs (Growth and Scale):

1. A recruiter asks the brief agent for a draft. It separates **the candidate's account** (quotes from their own
   résumé), **what a person observed** (interviewers' notes, reviewed assessment scores, the recruiter's evidence
   review) and **what is still open** (criteria with no evidence yet). It adds nothing else.
2. A recruiter may edit; every edit is a new version. Published versions never change.
3. The candidate reads the version and either confirms it or sends corrections, before any client sees it.
4. A lead approves a confirmed version. Clients see only the latest approved version, and only through a grant for
   that search, until it expires or is revoked.

The client assistant (Scale) answers a client's question only from the approved briefs that client can see, quoting
them. It declines everything else and never sees internal notes.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from recruitops import audit, plans
from recruitops import queue as q
from recruitops.auth import PortalSubject, Principal, candidate_portal, employer_portal, member
from recruitops.db import get_session
from recruitops.models import (
    Application,
    CandidateBrief,
    ClientGrant,
    Employer,
    EmployerContact,
    Inquiry,
    Job,
    Requisition,
    Tenant,
    utcnow,
)

staff = APIRouter(prefix="/tenants/{tenant_id}", tags=["briefs and inbox"])
candidate = APIRouter(prefix="/portal/api/candidate", tags=["portal"])
client = APIRouter(prefix="/portal/api/employer", tags=["portal"])
VIEWER, RECRUITER, LEAD = member("viewer"), member("recruiter"), member("lead")
STAGES = ("new", "contacted", "qualified", "proposal", "won", "lost")


# ============================================================================================ If-Match
def require_version(if_match: str | None, current: int) -> None:
    if not if_match:
        raise HTTPException(428, "send If-Match with the version you last read")
    sent = if_match.strip().strip('"').removeprefix("W/").strip('"')
    if sent != str(current):
        raise HTTPException(412, {"message": "someone else changed this first; reload and try again",
                                  "current_version": current})


def _tenant(s: Session, tenant_id: str, feature: str | None = None) -> Tenant:
    t = s.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "agency not found")
    if feature:
        plans.require_feature(t, feature)
    return t


# ============================================================================================ sales inbox
class InquiryPatch(BaseModel):
    owner: str | None = Field(default=None, max_length=254)
    stage: str | None = Field(default=None, pattern="^(" + "|".join(STAGES) + ")$")
    follow_up_at: datetime | None = None
    value: Decimal | None = Field(default=None, ge=0, le=10_000_000)
    company: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=2000)


@staff.get("/inquiries/{inquiry_id}")
def get_inquiry(tenant_id: str, inquiry_id: str, response: Response, _: Principal = Depends(VIEWER),
                s: Session = Depends(get_session)) -> dict:
    from recruitops.intake import inquiry_dict

    i = s.get(Inquiry, inquiry_id)
    if i is None or i.tenant_id != tenant_id:
        raise HTTPException(404, "inquiry not found")
    response.headers["ETag"] = f'"{i.version}"'
    return inquiry_dict(i)


@staff.patch("/inquiries/{inquiry_id}")
def patch_inquiry(tenant_id: str, inquiry_id: str, body: InquiryPatch, response: Response,
                  if_match: str | None = Header(default=None, alias="If-Match"), p: Principal = Depends(RECRUITER),
                  s: Session = Depends(get_session)) -> dict:
    from recruitops.intake import inquiry_dict
    from recruitops.models import Membership

    i = s.get(Inquiry, inquiry_id)
    if i is None or i.tenant_id != tenant_id:
        raise HTTPException(404, "inquiry not found")
    require_version(if_match, i.version)
    changed = body.model_dump(exclude_none=True)
    if body.owner is not None:
        owner = body.owner.strip().lower()
        if s.scalar(select(Membership.id).where(Membership.tenant_id == tenant_id, Membership.email == owner)) is None:
            raise HTTPException(422, [{"loc": ["body", "owner"], "msg": "the owner must be a member of the agency"}])
        i.owner = owner
    if body.stage is not None:
        i.stage = body.stage
    if body.follow_up_at is not None:
        i.follow_up_at = body.follow_up_at.replace(tzinfo=None)
    if body.value is not None:
        i.value_cents = int((body.value * 100).to_integral_value())
    if body.company is not None:
        i.company = body.company
    if body.note:
        i.notes = [*(i.notes or []), {"by": p.email, "at": utcnow().isoformat(), "text": body.note}]
    i.version += 1
    i.updated_at = utcnow()
    audit.record(s, tenant_id, p.actor, "inquiry.updated", "inquiry", i.id, fields=sorted(changed))
    response.headers["ETag"] = f'"{i.version}"'
    return inquiry_dict(i)


@staff.get("/inbox")
def inbox(tenant_id: str, owner: str | None = None, due: bool = False, _: Principal = Depends(VIEWER),
          s: Session = Depends(get_session)) -> dict:
    """Open inquiries by stage, with overdue follow-ups first."""
    from recruitops.intake import inquiry_dict

    qry = select(Inquiry).where(Inquiry.tenant_id == tenant_id, Inquiry.stage.notin_(["won", "lost"]))
    if owner:
        qry = qry.where(Inquiry.owner == owner.lower())
    rows = list(s.scalars(qry.order_by(Inquiry.created_at)))
    now = utcnow()
    overdue = [i for i in rows if i.follow_up_at and i.follow_up_at <= now]
    if due:
        rows = overdue
    return {"overdue": [inquiry_dict(i) for i in overdue],
            "by_stage": {st: [inquiry_dict(i) for i in rows if i.stage == st] for st in STAGES[:4]},
            "pipeline_value": f"{sum(i.value_cents or 0 for i in rows) / 100:.2f}"}


@staff.post("/inquiries/{inquiry_id}/convert", status_code=201)
def convert_inquiry(tenant_id: str, inquiry_id: str, if_match: str | None = Header(default=None, alias="If-Match"),
                    p: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    """Make the inquiry a client (prospect) with its sender as a contact."""
    i = s.get(Inquiry, inquiry_id)
    if i is None or i.tenant_id != tenant_id:
        raise HTTPException(404, "inquiry not found")
    require_version(if_match, i.version)
    if i.employer_id:
        raise HTTPException(409, "already a client")
    plans.require_capacity(s, _tenant(s, tenant_id), "clients")
    e = Employer(tenant_id=tenant_id, name=i.company or i.full_name, status="prospect")
    s.add(e)
    s.flush()
    s.add(EmployerContact(tenant_id=tenant_id, employer_id=e.id, name=i.full_name, email=i.email))
    i.employer_id, i.stage = e.id, "qualified" if i.stage in ("new", "contacted") else i.stage
    i.version += 1
    audit.record(s, tenant_id, p.actor, "inquiry.converted", "inquiry", i.id, employer_id=e.id)
    return {"employer_id": e.id, "version": i.version}


# ============================================================================================ briefs (staff)
def brief_dict(b: CandidateBrief, internal: bool = True) -> dict:
    out = {"id": b.id, "application_id": b.application_id, "version": b.version, "status": b.status,
           "headline": b.headline, "account": b.account or [], "observed": b.observed or [],
           "open_questions": b.open_questions or [], "approved_at": b.approved_at.isoformat() if b.approved_at else None}
    if internal:
        out |= {"corrections": b.corrections or [], "created_by": b.created_by, "approved_by": b.approved_by,
                "candidate_confirmed_at": b.candidate_confirmed_at.isoformat() if b.candidate_confirmed_at else None}
    return out


def _app(s: Session, tenant_id: str, app_id: str) -> Application:
    a = s.get(Application, app_id)
    if a is None or a.tenant_id != tenant_id:
        raise HTTPException(404, "application not found")
    return a


def _brief(s: Session, tenant_id: str, brief_id: str) -> CandidateBrief:
    b = s.get(CandidateBrief, brief_id)
    if b is None or b.tenant_id != tenant_id:
        raise HTTPException(404, "brief not found")
    return b


@staff.post("/applications/{app_id}/briefs", status_code=202)
def request_brief(tenant_id: str, app_id: str, p: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id, "briefs")
    a = _app(s, tenant_id, app_id)
    n = len(list(s.scalars(select(CandidateBrief.id).where(CandidateBrief.application_id == a.id))))
    job = q.enqueue(s, tenant_id=tenant_id, type="brief.draft", bot="brief", idempotency_key=f"brief:{a.id}:{n + 1}",
                    payload={"application_id": a.id, "requested_by": p.email})
    return {"job_id": job.id}


@staff.get("/applications/{app_id}/briefs")
def list_briefs(tenant_id: str, app_id: str, _: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> list[dict]:
    _tenant(s, tenant_id, "briefs")
    a = _app(s, tenant_id, app_id)
    return [brief_dict(b) for b in s.scalars(select(CandidateBrief).where(CandidateBrief.application_id == a.id)
                                             .order_by(CandidateBrief.version))]


class Line(BaseModel):
    text: str = Field(min_length=1, max_length=600)
    source: str | None = Field(default=None, max_length=200)


class BriefEdit(BaseModel):
    headline: str | None = Field(default=None, max_length=300)
    account: list[Line] | None = Field(default=None, max_length=20)
    observed: list[Line] | None = Field(default=None, max_length=20)
    open_questions: list[Line] | None = Field(default=None, max_length=20)


@staff.patch("/briefs/{brief_id}")
def edit_brief(tenant_id: str, brief_id: str, body: BriefEdit, response: Response,
               if_match: str | None = Header(default=None, alias="If-Match"), p: Principal = Depends(RECRUITER),
               s: Session = Depends(get_session)) -> dict:
    """An edit makes a new version (draft); the one edited is superseded unless it is the approved one."""
    _tenant(s, tenant_id, "briefs")
    b = _brief(s, tenant_id, brief_id)
    latest = s.scalar(select(CandidateBrief).where(CandidateBrief.application_id == b.application_id)
                      .order_by(CandidateBrief.version.desc()).limit(1))
    assert latest is not None
    require_version(if_match, latest.version)
    if b.id != latest.id:
        raise HTTPException(412, {"message": "edit the latest version", "current_version": latest.version})
    new = CandidateBrief(tenant_id=tenant_id, application_id=b.application_id, version=b.version + 1, status="draft",
                         headline=body.headline if body.headline is not None else b.headline,
                         account=[x.model_dump() for x in body.account] if body.account is not None else b.account,
                         observed=[x.model_dump() | {"by": p.email} for x in body.observed] if body.observed is not None else b.observed,
                         open_questions=[x.model_dump() for x in body.open_questions] if body.open_questions is not None
                         else b.open_questions, corrections=[], created_by=p.email)
    if b.status != "approved":
        b.status = "superseded"
    s.add(new)
    s.flush()
    audit.record(s, tenant_id, p.actor, "brief.edited", "candidate_brief", new.id, version=new.version)
    response.headers["ETag"] = f'"{new.version}"'
    return brief_dict(new)


@staff.post("/briefs/{brief_id}/send-to-candidate")
def send_to_candidate(tenant_id: str, brief_id: str, p: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id, "briefs")
    b = _brief(s, tenant_id, brief_id)
    if b.status != "draft":
        raise HTTPException(409, f"this version is {b.status}")
    b.status = "with_candidate"
    a = s.get(Application, b.application_id)
    assert a is not None
    q.enqueue(s, tenant_id=tenant_id, type="communication.template", bot="communication", candidate_id=a.candidate_id,
              idempotency_key=f"brief-review:{b.id}",
              payload={"candidate_id": a.candidate_id, "template": "brief_review", "with_portal_link": True,
                       "values": {}, "key": f"brief-review:{b.id}"})
    audit.record(s, tenant_id, p.actor, "brief.sent_to_candidate", "candidate_brief", b.id)
    return brief_dict(b)


@staff.post("/briefs/{brief_id}/approve")
def approve_brief(tenant_id: str, brief_id: str, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id, "briefs")
    b = _brief(s, tenant_id, brief_id)
    if b.status != "confirmed":
        raise HTTPException(409, "the candidate must confirm this version first" if b.status in ("draft", "with_candidate")
                            else f"this version is {b.status}")
    if b.created_by == p.email:
        raise HTTPException(403, "a different person approves a brief than the one who wrote it")
    for old in s.scalars(select(CandidateBrief).where(CandidateBrief.application_id == b.application_id,
                                                      CandidateBrief.status == "approved")):
        old.status = "superseded"
    b.status, b.approved_by, b.approved_at = "approved", p.email, utcnow()
    audit.record(s, tenant_id, p.actor, "brief.approved", "candidate_brief", b.id, version=b.version)
    return brief_dict(b)


# ============================================================================================ briefs (candidate)
@candidate.get("/briefs")
def candidate_briefs(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> list[dict]:
    c = p.candidate
    if c is None:
        raise HTTPException(404, "not found")
    apps = [a.id for a in s.scalars(select(Application).where(Application.candidate_id == c.id))]
    rows = s.scalars(select(CandidateBrief).where(CandidateBrief.application_id.in_(apps),
                                                  CandidateBrief.status.in_(["with_candidate", "corrected", "confirmed", "approved"]))
                     .order_by(CandidateBrief.created_at))
    return [brief_dict(b, internal=False) | {"corrections": b.corrections or []} for b in rows]


class CorrectionIn(BaseModel):
    section: str = Field(pattern="^(headline|account|observed|open_questions|other)$")
    text: str = Field(min_length=3, max_length=1000)


class CandidateReviewIn(BaseModel):
    confirm: bool = False
    corrections: list[CorrectionIn] = Field(default_factory=list, max_length=20)


@candidate.post("/briefs/{brief_id}/review")
def candidate_review(brief_id: str, body: CandidateReviewIn, p: PortalSubject = Depends(candidate_portal),
                     s: Session = Depends(get_session)) -> dict:
    c = p.candidate
    b = s.get(CandidateBrief, brief_id)
    a = s.get(Application, b.application_id) if b else None
    if c is None or b is None or a is None or a.candidate_id != c.id:
        raise HTTPException(404, "not found")
    if b.status != "with_candidate":
        raise HTTPException(409, f"this version is {b.status}")
    if body.corrections:
        b.corrections = [*(b.corrections or []), *[x.model_dump() | {"at": utcnow().isoformat()} for x in body.corrections]]
        b.status = "corrected"  # the recruiter makes a new version that addresses them
        audit.record(s, a.tenant_id, p.actor, "brief.corrected_by_candidate", "candidate_brief", b.id, items=len(body.corrections))
    elif body.confirm:
        b.status, b.candidate_confirmed_at = "confirmed", utcnow()
        audit.record(s, a.tenant_id, p.actor, "brief.confirmed_by_candidate", "candidate_brief", b.id)
    else:
        raise HTTPException(422, "confirm the brief or send at least one correction")
    return brief_dict(b, internal=False) | {"corrections": b.corrections or []}


# ============================================================================================ client grants
class GrantIn(BaseModel):
    contact_id: str = Field(min_length=8, max_length=32)
    days: int = Field(default=30, ge=1, le=90)


@staff.post("/requisitions/{req_id}/grants", status_code=201)
def create_grant(tenant_id: str, req_id: str, body: GrantIn, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id, "briefs")
    r = s.get(Requisition, req_id)
    ctc = s.get(EmployerContact, body.contact_id)
    if r is None or r.tenant_id != tenant_id or ctc is None or ctc.tenant_id != tenant_id:
        raise HTTPException(404, "not found")
    if ctc.employer_id != r.employer_id:
        raise HTTPException(422, [{"loc": ["body", "contact_id"], "msg": "the contact must work for this search's client"}])
    g = ClientGrant(tenant_id=tenant_id, requisition_id=r.id, contact_id=ctc.id, created_by=p.email,
                    expires_at=utcnow() + timedelta(days=body.days))
    s.add(g)
    s.flush()
    audit.record(s, tenant_id, p.actor, "client_grant.created", "client_grant", g.id, days=body.days)
    return grant_dict(g)


def grant_dict(g: ClientGrant) -> dict:
    return {"id": g.id, "requisition_id": g.requisition_id, "contact_id": g.contact_id,
            "expires_at": g.expires_at.isoformat(), "revoked": g.revoked_at is not None}


@staff.get("/requisitions/{req_id}/grants")
def list_grants(tenant_id: str, req_id: str, _: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> list[dict]:
    _tenant(s, tenant_id, "briefs")
    return [grant_dict(g) for g in s.scalars(select(ClientGrant).where(ClientGrant.tenant_id == tenant_id,
                                                                     ClientGrant.requisition_id == req_id))]


@staff.delete("/grants/{grant_id}")
def revoke_grant(tenant_id: str, grant_id: str, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    g = s.get(ClientGrant, grant_id)
    if g is None or g.tenant_id != tenant_id:
        raise HTTPException(404, "grant not found")
    g.revoked_at = g.revoked_at or utcnow()
    audit.record(s, tenant_id, p.actor, "client_grant.revoked", "client_grant", g.id)
    return grant_dict(g)


def visible_briefs(s: Session, contact: EmployerContact, requisition_id: str | None = None) -> list[CandidateBrief]:
    """The latest approved brief per application, for searches this contact holds a live grant for."""
    now = utcnow()
    grants = s.scalars(select(ClientGrant.requisition_id).where(ClientGrant.contact_id == contact.id,
                                                                ClientGrant.revoked_at.is_(None), ClientGrant.expires_at > now))
    reqs = set(grants)
    if requisition_id is not None:
        reqs &= {requisition_id}
    if not reqs:
        return []
    rows = s.execute(select(CandidateBrief).join(Application, Application.id == CandidateBrief.application_id)
                     .where(Application.requisition_id.in_(reqs), CandidateBrief.status == "approved")).scalars()
    return list(rows)


def _contact(p: PortalSubject) -> EmployerContact:
    if p.contact is None:
        raise HTTPException(404, "not found")
    return p.contact


@client.get("/briefs")
def client_briefs(p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> list[dict]:
    return [brief_dict(b, internal=False) for b in visible_briefs(s, _contact(p))]


@client.get("/briefs/{brief_id}")
def client_brief(brief_id: str, p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> dict:
    b = next((x for x in visible_briefs(s, _contact(p)) if x.id == brief_id), None)
    if b is None:  # another client's brief, an old version, or an expired or revoked grant: all look the same
        raise HTTPException(404, "not found")
    audit.record(s, b.tenant_id, p.actor, "brief.viewed_by_client", "candidate_brief", b.id)
    return brief_dict(b, internal=False)


# ============================================================================================ client assistant
class AskIn(BaseModel):
    requisition_id: str = Field(min_length=8, max_length=32)
    question: str = Field(min_length=3, max_length=500)


@client.post("/assistant", status_code=202)
def ask_assistant(body: AskIn, p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> dict:
    ctc = _contact(p)
    t = s.get(Tenant, p.tenant_id)
    if t is None or not plans.has_feature(t.plan, "client_assistant", t.addons):
        raise HTTPException(404, "not available")
    n = len(list(s.scalars(select(Job.id).where(Job.tenant_id == p.tenant_id, Job.type == "assistant.answer"))))
    job = q.enqueue(s, tenant_id=p.tenant_id, type="assistant.answer", bot="client_assistant",
                    idempotency_key=f"ask:{ctc.id}:{n + 1}",
                    payload={"contact_id": ctc.id, "requisition_id": body.requisition_id, "question": body.question})
    return {"job_id": job.id}


@client.get("/assistant/{job_id}")
def assistant_answer(job_id: str, p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> dict:
    ctc = _contact(p)
    j = s.get(Job, job_id)
    if j is None or j.type != "assistant.answer" or (j.payload or {}).get("contact_id") != ctc.id:
        raise HTTPException(404, "not found")
    status = getattr(j.status, "value", str(j.status))
    return {"status": status, "answer": (j.result or {}).get("answer") if status == "succeeded" else None,
            "quotes": (j.result or {}).get("quotes", []) if status == "succeeded" else []}


WORD = re.compile(r"[a-z0-9+#.]{3,}")
STOP = {"the", "and", "for", "with", "does", "did", "has", "have", "what", "which", "who", "how", "any", "can", "about",
        "their", "they", "this", "that", "candidate", "candidates", "from", "there", "was", "were", "are"}


def answer(s: Session, contact: EmployerContact, requisition_id: str, question: str) -> dict:
    """Quote approved brief lines that share words with the question. Nothing else is used or invented."""
    briefs = visible_briefs(s, contact, requisition_id)
    if not briefs:
        return {"answer": "I can only answer from approved briefs for a search you have access to, and there are none "
                          "for this search yet.", "quotes": []}
    terms = {w for w in WORD.findall(question.lower()) if w not in STOP}
    quotes = []
    for b in briefs:
        for section in ("account", "observed", "open_questions"):
            for line in getattr(b, section) or []:
                text = line.get("text", "")
                if terms & set(WORD.findall(text.lower())):
                    quotes.append({"brief_id": b.id, "headline": b.headline, "section": section, "text": text})
    if not quotes:
        return {"answer": "The approved briefs for this search do not cover that. Ask your recruiter.", "quotes": []}
    label = {"account": "the candidate's account", "observed": "observed", "open_questions": "still open"}
    lines = [f"- {q_['headline']} ({label[q_['section']]}): {q_['text']}" for q_ in quotes[:10]]
    return {"answer": "From the approved briefs:\n" + "\n".join(lines), "quotes": quotes[:10]}
