"""Intake and onboarding forms (build plan phase 2).

Public, under ``/api/v1/agencies/{slug}`` and with an ``Idempotency-Key`` on every create:

* ``POST .../inquiries``  employer inquiry: full name, email, phone, "How can we help?" (all required).
* ``POST .../candidates`` candidate sign-up: full name, email, consent; phone, LinkedIn, message, talent-pool consent
  and a résumé are optional. No job needed, no account to create: the candidate gets a private portal link.

Candidate portal: profile, résumé upload / replace / remove, and the résumé builder (preview, then save).
Staff: client onboarding (billing contact, terms through the owner-approved agreement, hiring contacts) and role
requests (also from the employer portal).

Field limits follow the founders' specification: name up to 120 characters, email up to 254, message up to 4,000,
phone 7 to 15 digits. Errors: 422 with the field named, 409 for a reused key with different content, 413 for an
oversize file, 429 when throttled. Notifications never carry the person's details, only a link to the record.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from recruitops import audit, candidates, compliance, plans
from recruitops import queue as q
from recruitops.auth import PortalSubject, Principal, candidate_portal, employer_portal, member
from recruitops.config import get_settings
from recruitops.db import bind_tenant, get_session
from recruitops.models import (
    Candidate,
    Document,
    Employer,
    EmployerContact,
    Inquiry,
    Requisition,
    Tenant,
    utcnow,
)
from recruitops.resumes import BuilderIn, builder_lines, make_pdf
from recruitops.saas import EMAIL, idempotent, require_test_data

public = APIRouter(prefix="/api/v1/agencies/{slug}", tags=["v1"])
portal = APIRouter(prefix="/portal/api", tags=["portal"])
staff = APIRouter(prefix="/tenants/{tenant_id}", tags=["intake"])
VIEWER, RECRUITER, LEAD = member("viewer"), member("recruiter"), member("lead")
LINKEDIN = re.compile(r"^https://([a-z]{2,3}\.)?linkedin\.com/[A-Za-z0-9_\-/%.]+$")


def _agency(s: Session, slug: str) -> Tenant:
    t = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if t is None or t.subscription_status not in ("active", "trialing"):
        raise HTTPException(404, "agency not found")
    bind_tenant(s, t.id)
    return t


def _cand(p: PortalSubject) -> Candidate:
    if p.candidate is None:
        raise HTTPException(404, "not found")
    return p.candidate


def _tenant(s: Session, tenant_id: str) -> Tenant:
    t = s.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "agency not found")
    return t


def _phone(v: str | None, required: bool = False) -> str | None:
    if v is None or not v.strip():
        if required:
            raise ValueError("phone is required")
        return None
    digits = re.sub(r"\D", "", v)
    if not 7 <= len(digits) <= 15:
        raise ValueError("phone needs 7 to 15 digits")
    return v.strip()


def _split_name(full: str) -> tuple[str, str]:
    parts = full.strip().split()
    return (" ".join(parts[:-1]), parts[-1]) if len(parts) > 1 else (parts[0], "")


# ============================================================================================ employer inquiry
class InquiryIn(BaseModel):
    full_name: str = Field(min_length=1, max_length=120)
    email: str = Field(pattern=EMAIL, max_length=254)
    phone: str = Field(min_length=1, max_length=40)
    message: str = Field(min_length=1, max_length=4000)
    company: str | None = Field(default=None, max_length=200)

    @field_validator("full_name", "email", "message", "company", mode="before")
    @classmethod
    def _trim(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("phone")
    @classmethod
    def _ph(cls, v):
        return _phone(v, required=True)


@public.post("/inquiries", status_code=201)
def employer_inquiry(slug: str, body: InquiryIn, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                     s: Session = Depends(get_session)) -> JSONResponse:
    t = _agency(s, slug)
    require_test_data(t, body.email)

    def create() -> tuple[int, dict]:
        inq = Inquiry(tenant_id=t.id, kind="employer", full_name=body.full_name, email=body.email.lower(),
                      phone=body.phone, company=body.company, message=body.message)
        s.add(inq)
        s.flush()
        audit.record(s, t.id, "public", "inquiry.received", "inquiry", inq.id)
        q.enqueue(s, tenant_id=t.id, type="intake.notify", bot="intake", idempotency_key=f"inquiry:{inq.id}",
                  payload={"kind": "inquiry", "id": inq.id})
        return 201, {"receipt_id": inq.id, "message": "Thanks. Someone from the agency will reply within one business day."}

    return idempotent(s, t.id, "inquiries", idempotency_key, body.model_dump(), create)


# ============================================================================================ candidate sign-up
@public.post("/candidates", status_code=201)
async def candidate_signup(
        slug: str, full_name: str = Form(min_length=1, max_length=120), email: str = Form(max_length=254),
        consent_processing: bool = Form(default=False), consent_talent_pool: bool = Form(default=False),
        phone: str | None = Form(default=None, max_length=40), linkedin_url: str | None = Form(default=None, max_length=300),
        message: str | None = Form(default=None, max_length=4000), resume: UploadFile | None = File(default=None),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        s: Session = Depends(get_session)) -> JSONResponse:
    from recruitops.api import store_upload

    t = _agency(s, slug)
    email = email.strip().lower()
    if not re.match(EMAIL, email):
        raise HTTPException(422, [{"loc": ["body", "email"], "msg": "enter a valid email address"}])
    if not consent_processing:
        raise HTTPException(422, [{"loc": ["body", "consent_processing"], "msg": "we need your agreement to process your details"}])
    try:
        phone = _phone(phone)
    except ValueError as e:
        raise HTTPException(422, [{"loc": ["body", "phone"], "msg": str(e)}]) from e
    if linkedin_url and not LINKEDIN.match(linkedin_url.strip()):
        raise HTTPException(422, [{"loc": ["body", "linkedin_url"], "msg": "use a https://linkedin.com/... address"}])
    require_test_data(t, email)
    data = b""
    if resume is not None and resume.filename:
        from recruitops.resumes import ResumeRejected, check_resume

        data = await resume.read(6 * 1024 * 1024)
        await resume.seek(0)
        try:
            check_resume(resume.filename, len(data))
        except ResumeRejected as e:
            raise HTTPException(e.status, [{"loc": ["body", "resume"], "msg": str(e)}]) from e
    fields = {"full_name": full_name.strip(), "email": email, "consent_processing": consent_processing,
              "consent_talent_pool": consent_talent_pool, "phone": phone, "linkedin_url": linkedin_url,
              "message": message, "resume_sha256": hashlib.sha256(data).hexdigest() if data else None}
    outcome: dict = {}

    def create() -> tuple[int, dict]:
        c = s.scalar(select(Candidate).where(Candidate.tenant_id == t.id, Candidate.email == email))
        if c is None:
            first, last = _split_name(full_name)
            c = Candidate(tenant_id=t.id, first_name=first, last_name=last, email=email, phone=phone, source="signup",
                          source_detail="public sign-up form", preferences={})
            s.add(c)
            s.flush()
            candidates.flag_duplicates(s, c, f"candidate:{c.id}")
        elif c.anonymized_at:
            raise HTTPException(409, "please contact the agency")
        if linkedin_url:
            c.preferences = {**(c.preferences or {}), "linkedin_url": linkedin_url.strip()}
        if message:
            c.preferences = {**(c.preferences or {}), "notes": message[:1000]}
        compliance.record_consent(s, c, "processing", True, "signup form", f"candidate:{c.id}")
        if consent_talent_pool:
            compliance.record_consent(s, c, "talent_pool", True, "signup form", f"candidate:{c.id}")
        outcome["candidate"] = c
        audit.record(s, t.id, f"candidate:{c.id}", "candidate.signed_up", "candidate", c.id)
        q.enqueue(s, tenant_id=t.id, type="communication.template", bot="communication", candidate_id=c.id,
                  idempotency_key=f"signup-welcome:{c.id}",
                  payload={"candidate_id": c.id, "template": "signup_welcome", "with_portal_link": True,
                           "values": {}, "key": f"signup-welcome:{c.id}"})
        q.enqueue(s, tenant_id=t.id, type="intake.notify", bot="intake", idempotency_key=f"signup:{c.id}",
                  payload={"kind": "candidate", "id": c.id})
        return 201, {"receipt_id": secrets.token_hex(12),
                     "message": "Thanks. Check your email for a private link to your profile."}

    response = idempotent(s, t.id, "candidates", idempotency_key, fields, create)
    c = outcome.get("candidate")
    if c is not None and data and resume is not None:  # first time only; a scan outage keeps sign-up working
        try:
            await store_upload(s, t.id, c, "resume", resume, f"candidate:{c.id}")
        except HTTPException as e:
            if e.status_code != 503:
                raise
    return response


# ============================================================================================ candidate portal
class ProfileIn(BaseModel):
    city: str | None = Field(default=None, max_length=120)
    region: str | None = Field(default=None, max_length=80)
    headline: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=40)
    roles: list[str] = Field(min_length=1, max_length=10)
    work_modes: list[str] = Field(min_length=1)
    skills: list[str] = Field(default_factory=list, max_length=40)
    available_from: date | None = None
    min_base_salary: Decimal | None = Field(default=None, ge=0)
    relocate: bool | None = None
    contact_channel: str | None = Field(default=None, pattern="^(email|phone)$")
    linkedin_url: str | None = Field(default=None, max_length=300)

    @field_validator("phone")
    @classmethod
    def _ph(cls, v):
        return _phone(v)

    @field_validator("linkedin_url")
    @classmethod
    def _li(cls, v):
        if v and not LINKEDIN.match(v.strip()):
            raise ValueError("use a https://linkedin.com/... address")
        return v.strip() if v else v


@portal.put("/candidate/profile")
def put_profile(body: ProfileIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    c = _cand(p)
    for k in ("city", "region", "headline", "phone"):
        if getattr(body, k) is not None:
            setattr(c, k, getattr(body, k))
    if body.skills:
        c.skills_text = ", ".join(x.strip()[:60] for x in body.skills if x.strip())
    prefs: dict = {"roles": [r.strip()[:120] for r in body.roles], "work_modes": body.work_modes}
    for k in ("relocate", "contact_channel"):
        if getattr(body, k) is not None:
            prefs[k] = getattr(body, k)
    if body.min_base_salary is not None:
        prefs["min_base_salary"] = str(body.min_base_salary)
    try:
        cleaned = candidates.clean_preferences(prefs)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    extra = {"available_from": body.available_from.isoformat() if body.available_from else None,
             "linkedin_url": body.linkedin_url}
    c.preferences = {**(c.preferences or {}), **cleaned, **{k: v for k, v in extra.items() if v}}
    c.last_activity_at = utcnow()
    audit.record(s, c.tenant_id, p.actor, "candidate.profile_set", "candidate", c.id)
    return {"profile": {"city": c.city, "region": c.region, "headline": c.headline, "skills": c.skills_text},
            "preferences": c.preferences}


def _resumes(s: Session, c: Candidate) -> list[Document]:
    return list(s.scalars(select(Document).where(Document.candidate_id == c.id, Document.kind == "resume")
                          .order_by(Document.created_at.desc())))


@portal.get("/candidate/resume")
def get_resume(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    docs = _resumes(s, _cand(p))
    return {"resume": {"filename": docs[0].filename, "uploaded_at": docs[0].created_at,
                       "status": docs[0].scan_status} if docs else None}


@portal.post("/candidate/resume", status_code=201)
async def upload_resume(resume: UploadFile = File(...), p: PortalSubject = Depends(candidate_portal),
                        s: Session = Depends(get_session)) -> dict:
    """Choose or replace. An invalid file is refused and the résumé on file stays as it was."""
    from recruitops.api import store_upload

    c = _cand(p)
    before = [d.id for d in _resumes(s, c)]
    out = await store_upload(s, c.tenant_id, c, "resume", resume, p.actor)
    if not out.get("duplicate"):
        _remove(s, c, keep={out["document_id"]}, ids=before)
    return {"resume": "received", "replaced": bool(before) and not out.get("duplicate")}


def _remove(s: Session, c: Candidate, keep: set[str], ids: list[str] | None = None) -> int:
    from recruitops import providers
    from recruitops.models import AssessmentAssignment

    store = providers.store_for(get_settings())
    n = 0
    for d in _resumes(s, c):
        if d.id in keep or (ids is not None and d.id not in ids):
            continue
        if s.scalar(select(AssessmentAssignment.id).where(AssessmentAssignment.submission_document_id == d.id)):
            continue
        for key in (d.storage_key, d.text_key):
            if key:
                try:
                    store.delete(key)
                except Exception:  # noqa: BLE001, S110 - a missing file must not block removal
                    pass
        s.delete(d)
        n += 1
    return n


@portal.delete("/candidate/resume")
def delete_resume(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    c = _cand(p)
    n = _remove(s, c, keep=set())
    audit.record(s, c.tenant_id, p.actor, "candidate.resume_removed", "candidate", c.id, files=n)
    return {"removed": n}


@portal.post("/candidate/resume/builder/preview")
def builder_preview(body: BuilderIn, p: PortalSubject = Depends(candidate_portal)) -> Response:
    """The PDF the builder would save, for the candidate to read first. Nothing is stored."""
    pdf = make_pdf(builder_lines(body), title=f"{body.full_name} - resume")
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": "inline; filename=resume.pdf",
                                                               "Cache-Control": "no-store"})


@portal.post("/candidate/resume/builder/save", status_code=201)
async def builder_save(body: BuilderIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    import io

    from starlette.datastructures import Headers

    from recruitops.api import store_upload

    pdf = make_pdf(builder_lines(body), title=f"{body.full_name} - resume")
    c = _cand(p)
    before = [d.id for d in _resumes(s, c)]
    upload = UploadFile(io.BytesIO(pdf), filename="resume.pdf", headers=Headers({"content-type": "application/pdf"}))
    out = await store_upload(s, c.tenant_id, c, "resume", upload, p.actor)
    if not out.get("duplicate"):
        _remove(s, c, keep={out["document_id"]}, ids=before)
    audit.record(s, c.tenant_id, p.actor, "candidate.resume_built", "candidate", c.id)
    return {"resume": "saved", "bytes": len(pdf)}


# ============================================================================================ client onboarding
class ContactIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(pattern=EMAIL, max_length=254)
    title: str | None = Field(default=None, max_length=120)
    can_decide: bool = False


class TermsIn(BaseModel):
    fee_percent: Decimal
    guarantee_days: int = Field(ge=0, le=365)
    payment_terms_days: int = Field(ge=0, le=120)
    agreement_ref: str = Field(min_length=2, max_length=120)
    agreement_signed_on: date | None = None


class ClientOnboardingIn(BaseModel):
    billing_contact_name: str = Field(min_length=1, max_length=120)
    billing_email: str = Field(pattern=EMAIL, max_length=254)
    engagement_types: list[str] = Field(min_length=1)
    hiring_contacts: list[ContactIn] = Field(min_length=1, max_length=20)
    terms: TermsIn | None = None  # direct-hire terms; they apply only after the owner approves them
    contract_payment_terms_days: int | None = Field(default=None, ge=0, le=120)
    po_number: str | None = Field(default=None, max_length=80)
    staffing_partner: str | None = Field(default=None, max_length=200)

    @field_validator("engagement_types")
    @classmethod
    def _types(cls, v):
        if set(v) - {"direct_hire", "contract"}:
            raise ValueError("engagement_types are direct_hire and/or contract")
        return sorted(set(v))


@staff.put("/employers/{employer_id}/onboarding")
def client_onboarding(tenant_id: str, employer_id: str, body: ClientOnboardingIn, p: Principal = Depends(LEAD),
                      s: Session = Depends(get_session)) -> dict:
    from recruitops.api_ext import AgreementIn, propose_agreement

    e = s.get(Employer, employer_id)
    if e is None or e.tenant_id != tenant_id:
        raise HTTPException(404, "employer not found")
    t = _tenant(s, tenant_id)
    if "contract" in body.engagement_types and not plans.has_feature(t.plan, "contracts"):
        raise HTTPException(402, "contract recruiting is included from the Growth package")
    require_test_data(t, body.billing_email, *[c.email for c in body.hiring_contacts])
    e.billing_email = body.billing_email.lower()
    e.profile = {"billing_contact_name": body.billing_contact_name, "engagement_types": body.engagement_types,
                 "contract_payment_terms_days": body.contract_payment_terms_days, "po_number": body.po_number,
                 "staffing_partner": body.staffing_partner}
    added = 0
    for ct in body.hiring_contacts:
        if s.scalar(select(EmployerContact).where(EmployerContact.employer_id == e.id,
                                                  EmployerContact.email == ct.email.lower())) is None:
            s.add(EmployerContact(tenant_id=tenant_id, employer_id=e.id, name=ct.name, email=ct.email.lower(),
                                  title=ct.title, can_decide=ct.can_decide))
            added += 1
    approval = None
    if body.terms is not None and "direct_hire" in body.engagement_types:
        approval = propose_agreement(tenant_id, employer_id, AgreementIn(**body.terms.model_dump()), p, s)["approval_id"]
    e.onboarded_at = e.onboarded_at or utcnow()
    audit.record(s, tenant_id, p.actor, "employer.onboarded", "employer", e.id, contacts_added=added,
                 types=body.engagement_types)
    return {"onboarded": True, "contacts_added": added, "terms_approval_id": approval}


# ============================================================================================ role requests
class RoleRequestIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    business_outcome: str = Field(min_length=10, max_length=2000)
    essential_skills: list[str] = Field(min_length=1, max_length=15)
    teachable_skills: list[str] = Field(default_factory=list, max_length=15)
    location: str = Field(min_length=2, max_length=200)
    work_mode: str = Field(pattern="^(remote|hybrid|onsite)$")
    engagement_type: str = Field(pattern="^(direct_hire|contract)$")
    salary_min: Decimal | None = Field(default=None, ge=0)
    salary_max: Decimal | None = Field(default=None, ge=0)
    bill_rate: Decimal | None = Field(default=None, gt=0, le=2000)  # contract: hourly
    start_date: date | None = None
    interview_steps: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("essential_skills", "teachable_skills", "interview_steps")
    @classmethod
    def _clean(cls, v):
        return [x.strip()[:120] for x in v if x and x.strip()]


def _description(b: RoleRequestIn) -> str:
    lines = [b.title, "", f"Outcome: {b.business_outcome}", ""]
    lines += [f"Required: {x}." for x in b.essential_skills]
    lines += [f"Preferred (we can teach): {x}." for x in b.teachable_skills]
    lines += ["", f"Location: {b.location} ({b.work_mode})."]
    if b.interview_steps:
        lines += ["Interview steps: " + "; ".join(b.interview_steps) + "."]
    return "\n".join(lines)


def create_role(s: Session, t: Tenant, employer_id: str, b: RoleRequestIn, actor: str, source: str,
                contact_id: str | None = None) -> Requisition:
    if b.engagement_type == "contract":
        if not plans.has_feature(t.plan, "contracts"):
            raise HTTPException(402, "contract recruiting is included from the Growth package")
        if b.bill_rate is None:
            raise HTTPException(422, [{"loc": ["body", "bill_rate"], "msg": "contract roles need an hourly bill rate"}])
    elif b.salary_min is None or b.salary_max is None:
        raise HTTPException(422, [{"loc": ["body", "salary_min"], "msg": "direct-hire roles need a salary range"}])
    if b.salary_min and b.salary_max and b.salary_min > b.salary_max:
        raise HTTPException(422, [{"loc": ["body", "salary_min"], "msg": "salary_min is above salary_max"}])
    r = Requisition(tenant_id=t.id, employer_id=employer_id, title=b.title, description=_description(b),
                    location=b.location, work_mode=b.work_mode, salary_min=b.salary_min, salary_max=b.salary_max,
                    engagement_type=b.engagement_type,
                    bill_rate_cents=int(b.bill_rate * 100) if b.bill_rate is not None else None,
                    role_details={"business_outcome": b.business_outcome, "essential_skills": b.essential_skills,
                                  "teachable_skills": b.teachable_skills,
                                  "start_date": b.start_date.isoformat() if b.start_date else None,
                                  "interview_steps": b.interview_steps},
                    source=source, submitted_by_contact_id=contact_id)
    s.add(r)
    s.flush()
    q.enqueue(s, tenant_id=t.id, type="requisition.draft_criteria", bot="qualification",
              idempotency_key=f"criteria:{r.id}:1", payload={"requisition_id": r.id})
    audit.record(s, t.id, actor, "requisition.requested", "requisition", r.id, source=source, type=b.engagement_type)
    return r


class StaffRoleRequestIn(RoleRequestIn):
    employer_id: str = Field(min_length=8, max_length=32)


@staff.post("/role-requests", status_code=201)
def staff_role_request(tenant_id: str, body: StaffRoleRequestIn, p: Principal = Depends(RECRUITER),
                       s: Session = Depends(get_session)) -> dict:
    e = s.get(Employer, body.employer_id)
    if e is None or e.tenant_id != tenant_id:
        raise HTTPException(404, "employer not found")
    r = create_role(s, _tenant(s, tenant_id), e.id, body, p.actor, "role_request")
    return {"requisition_id": r.id, "status": r.status}


@portal.post("/employer/role-requests", status_code=201)
def employer_role_request(body: RoleRequestIn, p: PortalSubject = Depends(employer_portal),
                          s: Session = Depends(get_session)) -> dict:
    contact = p.contact
    emp = s.get(Employer, contact.employer_id) if contact is not None else None
    if contact is None or emp is None:
        raise HTTPException(404, "not found")
    if emp.agreement_status != "approved" and body.engagement_type == "direct_hire":
        raise HTTPException(409, "your recruitment agreement is not in place yet; please contact the agency")
    r = create_role(s, _tenant(s, p.tenant_id), emp.id, body, p.actor, "employer_portal", contact.id)
    return {"requisition_id": r.id, "status": r.status}


# ============================================================================================ inquiries (read)
@staff.get("/inquiries")
def list_inquiries(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    rows = s.scalars(select(Inquiry).where(Inquiry.tenant_id == tenant_id).order_by(Inquiry.created_at.desc()))
    return [inquiry_dict(i) for i in rows]


def inquiry_dict(i: Inquiry) -> dict:
    return {"id": i.id, "kind": i.kind, "full_name": i.full_name, "email": i.email, "phone": i.phone,
            "company": i.company, "message": i.message, "source": i.source, "stage": i.stage, "owner": i.owner,
            "follow_up_at": i.follow_up_at.isoformat() if i.follow_up_at else None,
            "value_usd": f"{i.value_cents / 100:.2f}" if i.value_cents is not None else None,
            "employer_id": i.employer_id, "notes": i.notes or [], "version": i.version,
            "created_at": i.created_at.isoformat(), "updated_at": i.updated_at.isoformat()}
