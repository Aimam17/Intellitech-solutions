"""HTTP API for agency staff. Every route is scoped to an agency (tenant) and checks the caller's role in it.

List endpoints order candidates by time (applied, last activity), never by anything an AI produced.
"""

from __future__ import annotations

import csv
import io
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from recruitops import approvals as approvals_mod
from recruitops import audit, checks, compliance, govcon, pipeline, plans, policy, web
from recruitops import queue as q
from recruitops.agents.delivery import fee_for
from recruitops.auth import (
    ROLES,
    Principal,
    check_role,
    compliance_officer,
    current_principal,
    issue_portal_link,
    member,
    platform_admin,
    rank,
    role_in,
)
from recruitops.config import get_settings
from recruitops.db import get_session, init_db
from recruitops.models import (
    Application,
    Approval,
    ApprovalStatus,
    Assessment,
    AssessmentAssignment,
    AuditEvent,
    Candidate,
    CandidateFact,
    DataLicense,
    DataRequest,
    Document,
    Employer,
    EmployerContact,
    EvidenceReport,
    Interview,
    Job,
    JobStatus,
    Lcat,
    Lead,
    Membership,
    Message,
    NoticeRecord,
    Placement,
    Requisition,
    StaffingPlanEntry,
    StageEvent,
    Submission,
    Task,
    Tenant,
    Verification,
    utcnow,
)
from recruitops.redact import criterion_problem
from recruitops.storage import IntakeRejected, safe_name, sha256, validate_upload

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    from recruitops.logs import setup_logging

    setup_logging()
    settings = get_settings()
    checks.enforce(settings)
    from recruitops import telemetry

    telemetry.setup_tracing(settings)
    if settings.is_production:
        checks.require_migrated()
    else:
        init_db()
    yield


_settings = get_settings()
app = FastAPI(title="RecruitOps", version="0.1.0", lifespan=lifespan,
              docs_url=None if _settings.is_production else "/docs", redoc_url=None,
              openapi_url=None if _settings.is_production else "/openapi.json")
web.install(app)
router = APIRouter(prefix="/tenants/{tenant_id}", dependencies=[Depends(current_principal)])
VIEWER, COORD, RECRUITER, LEAD, OWNER = (member(r) for r in ("viewer", "coordinator", "recruiter", "lead", "owner"))


# ============================================================================================ helpers
def tenant(s: Session, tenant_id: str) -> Tenant:
    t = s.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "agency not found")
    return t


def owned(row, tenant_id: str, what: str):
    if row is None or getattr(row, "tenant_id", None) != tenant_id:
        raise HTTPException(404, f"{what} not found")
    return row


def row_dict(row, *exclude: str) -> dict:
    return {c.name: getattr(row, c.name) for c in row.__table__.columns if c.name not in exclude}


def enqueue(s: Session, tenant_id: str, type_: str, agent: str, key: str | None = None, candidate_id: str | None = None,
            **payload) -> Job:
    return q.enqueue(s, tenant_id=tenant_id, type=type_, bot=agent, payload=payload, idempotency_key=key,
                     candidate_id=candidate_id)


def human_approval(s: Session, tenant_id: str, action: str, summary: str, p: Principal, payload: dict) -> Approval:
    """A staff action that is itself the approval (e.g. a lead sending an FCRA notice): recorded as an approved
    request so the agent's authorization guard sees a human decision, attributed to that person."""
    a = Approval(tenant_id=tenant_id, action=action, summary=summary, payload=payload, status=ApprovalStatus.approved,
                 requested_by="staff", required_role=policy.decide(action, get_settings()).required_role,
                 decided_by=p.email, decided_at=utcnow())
    s.add(a)
    s.flush()
    audit.record(s, tenant_id, p.actor, "approval.approved", "approval", a.id, None, approval_action=action)
    return a


# ============================================================================================ public
@app.get("/health", include_in_schema=False)
def health() -> dict:
    return {"ok": True}


@app.get("/ready", include_in_schema=False)
def ready() -> dict:
    problems = checks.readiness(get_settings())
    if problems:
        raise HTTPException(503, {"ready": False, "problems": problems})
    return {"ready": True}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> str:
    return (STATIC / "dashboard.html").read_text()


@app.get("/me")
def me(p: Principal = Depends(current_principal), s: Session = Depends(get_session)) -> dict:
    rows = s.scalars(select(Membership).where(Membership.email == p.email))
    return {"email": p.email, "platform_admin": p.platform_admin, "auth": p.via,
            "memberships": [{"tenant_id": m.tenant_id, "role": m.role, "compliance_officer": m.compliance_officer} for m in rows]}


# ============================================================================================ agencies & members
class TenantIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str = Field(pattern=r"^[a-z0-9-]{3,80}$")
    plan: str = Field(default="internal", pattern="^(" + "|".join(plans.PLAN_NAMES) + ")$")
    owner_email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/tenants", status_code=201)
def create_tenant(body: TenantIn, p: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> dict:
    if s.scalar(select(Tenant).where(Tenant.slug == body.slug)):
        raise HTTPException(409, "slug taken")
    t = Tenant(name=body.name, slug=body.slug, plan=plans.canonical(body.plan), branding={"display_name": body.name})
    s.add(t)
    s.flush()
    s.add(Membership(tenant_id=t.id, email=body.owner_email.lower(), role="owner", compliance_officer=True,
                     created_by=p.email))
    audit.record(s, t.id, p.actor, "tenant.created", "tenant", t.id)
    return {"id": t.id, "slug": t.slug}


class MemberIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=320)
    role: str = Field(pattern="^(" + "|".join(ROLES) + ")$")
    compliance_officer: bool = False
    commission_percent: Decimal = Field(default=Decimal(0), ge=0, le=100)


@router.get("/members")
def list_members(tenant_id: str, _: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(m) for m in s.scalars(select(Membership).where(Membership.tenant_id == tenant_id).order_by(Membership.email))]


@router.put("/members")
def put_member(tenant_id: str, body: MemberIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    email = body.email.lower()
    if email == p.email and not p.platform_admin:
        raise HTTPException(400, "you cannot change your own role")
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == email))
    if m is None:
        plans.require_capacity(s, tenant(s, tenant_id), "seats")
        m = Membership(tenant_id=tenant_id, email=email, role=body.role, created_by=p.email)
        s.add(m)
    m.role, m.compliance_officer, m.commission_percent = body.role, body.compliance_officer, body.commission_percent
    s.flush()
    audit.record(s, tenant_id, p.actor, "membership.set", "membership", m.id, member=email, role=body.role,
                 compliance_officer=body.compliance_officer)
    return {"email": m.email, "role": m.role}


@router.delete("/members/{email}", status_code=204)
def remove_member(tenant_id: str, email: str, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> None:
    email = email.lower()
    if email == p.email and not p.platform_admin:
        raise HTTPException(400, "you cannot remove yourself")
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == email))
    if m is None:
        raise HTTPException(404, "member not found")
    s.delete(m)
    audit.record(s, tenant_id, p.actor, "membership.removed", "membership", m.id, member=email)


class SettingsIn(BaseModel):
    branding: dict | None = None
    watchlist: list[dict] | None = None  # [{"company", "ats": "greenhouse|lever|ashby", "token"}]
    focus_areas: list[str] | None = None
    target_locations: list[str] | None = None  # business discovery: locations the agency recruits for
    careerai_enabled: bool | None = None


@router.get("/settings")
def get_tenant_settings(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    return {"name": t.name, "plan": t.plan, "subscription_status": t.subscription_status, "branding": t.branding,
            "settings": t.settings, "addons": t.addons, "unit_prices": t.unit_prices,
            "package": plans.describe(t.plan, t.addons)}


@router.patch("/settings")
def patch_settings(tenant_id: str, body: SettingsIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    if body.branding is not None:
        allowed = {"display_name", "sender_name", "primary_color", "logo_url", "support_email", "portal_footer"}
        custom = {k: str(v)[:300] for k, v in body.branding.items() if k in allowed}
        if set(custom) - {"display_name", "sender_name"}:
            plans.require_feature(t, "white_label")
        t.branding = {**(t.branding or {}), **custom}
    st = dict(t.settings or {})
    if body.watchlist is not None:
        for w in body.watchlist:
            if w.get("ats") not in ("greenhouse", "lever", "ashby") or not w.get("token") or not w.get("company"):
                raise HTTPException(422, "watchlist entries need company, ats (greenhouse|lever|ashby) and token")
        st["watchlist"] = body.watchlist[:200]
    if body.focus_areas is not None:
        st["focus_areas"] = [f for f in body.focus_areas if f in ("cloud_devops", "security", "data_ml", "software", "govcon")]
    if body.target_locations is not None:
        st["target_locations"] = [str(x)[:80] for x in body.target_locations[:50]]
    if body.careerai_enabled is not None:
        st["careerai_enabled"] = body.careerai_enabled  # also needs the platform switch RECRUITOPS_CAREERAI_ENABLED
    t.settings = st
    audit.record(s, tenant_id, p.actor, "settings.updated", "tenant", tenant_id)
    return {"ok": True}


# ============================================================================================ employers & leads
class EmployerIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    domain: str | None = None
    status: str = Field(default="prospect", pattern="^(prospect|active|paused)$")
    agreement_ref: str | None = None
    agreement_signed_on: date | None = None
    fee_percent: Decimal = Field(default=Decimal("15"), ge=0, le=50)
    guarantee_days: int = Field(default=90, ge=0, le=365)
    payment_terms_days: int = Field(default=30, ge=0, le=120)
    ats: str = Field(default="portal", pattern="^(portal|greenhouse|lever|bullhorn)$")
    ats_config: dict = Field(default_factory=dict)
    billing_email: str | None = None


AGREEMENT_FIELDS = {"fee_percent", "guarantee_days", "payment_terms_days", "agreement_ref", "agreement_signed_on"}


@router.post("/employers", status_code=201)
def create_employer(tenant_id: str, body: EmployerIn, p: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    plans.require_capacity(s, t, "clients")
    if body.ats != "portal":
        plans.require_feature(t, "ats")
    e = Employer(tenant_id=tenant_id, **body.model_dump())
    s.add(e)
    s.flush()
    audit.record(s, tenant_id, p.actor, "employer.created", "employer", e.id)
    return {"id": e.id}


@router.patch("/employers/{employer_id}")
def update_employer(tenant_id: str, employer_id: str, body: dict, p: Principal = Depends(LEAD),
                    s: Session = Depends(get_session)) -> dict:
    e = owned(s.get(Employer, employer_id), tenant_id, "employer")
    blocked = set(body) & AGREEMENT_FIELDS
    if blocked:
        raise HTTPException(422, f"fees and terms change through POST /employers/{{id}}/agreement (owner approval): {sorted(blocked)}")
    allowed = set(EmployerIn.model_fields) - AGREEMENT_FIELDS
    clean = EmployerIn(**{**row_dict(e), **{k: v for k, v in body.items() if k in allowed}})
    for k, v in clean.model_dump().items():
        setattr(e, k, v)
    audit.record(s, tenant_id, p.actor, "employer.updated", "employer", e.id, fields=sorted(set(body) & allowed))
    return row_dict(e)


@router.get("/employers")
def list_employers(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(e) for e in s.scalars(select(Employer).where(Employer.tenant_id == tenant_id).order_by(Employer.name))]


class ContactIn(BaseModel):
    name: str
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    title: str | None = None
    can_decide: bool = True


@router.post("/employers/{employer_id}/contacts", status_code=201)
def add_contact(tenant_id: str, employer_id: str, body: ContactIn, p: Principal = Depends(RECRUITER),
                s: Session = Depends(get_session)) -> dict:
    owned(s.get(Employer, employer_id), tenant_id, "employer")
    from recruitops.saas import require_test_data

    require_test_data(tenant(s, tenant_id), body.email)
    c = EmployerContact(tenant_id=tenant_id, employer_id=employer_id, name=body.name, email=body.email.lower(),
                        title=body.title, can_decide=body.can_decide)
    s.add(c)
    s.flush()
    return {"id": c.id}


@router.get("/employers/{employer_id}/contacts")
def list_contacts(tenant_id: str, employer_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(c) for c in s.scalars(select(EmployerContact).where(EmployerContact.tenant_id == tenant_id,
                                                                         EmployerContact.employer_id == employer_id))]


@router.post("/discovery/scan", status_code=202)
def run_discovery(tenant_id: str, _: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    return {"job_id": enqueue(s, tenant_id, "discovery.scan", "discovery").id}


@router.get("/leads")
def list_leads(tenant_id: str, status: str | None = None, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    # Prospects (companies) in priority order from documented hiring signals; see agents/discovery.py SIGNALS.
    stmt = select(Lead).where(Lead.tenant_id == tenant_id).order_by(Lead.priority_score.desc(), Lead.created_at.desc()).limit(500)
    if status:
        stmt = stmt.where(Lead.status == status)
    return [row_dict(lead) for lead in s.scalars(stmt)]


@router.post("/leads/{lead_id}/pitch", status_code=202)
def pitch_lead(tenant_id: str, lead_id: str, contact_id: str, _: Principal = Depends(RECRUITER),
               s: Session = Depends(get_session)) -> dict:
    owned(s.get(Lead, lead_id), tenant_id, "lead")
    owned(s.get(EmployerContact, contact_id), tenant_id, "contact")
    return {"job_id": enqueue(s, tenant_id, "discovery.pitch", "discovery", f"pitch:{lead_id}", lead_id=lead_id,
                              contact_id=contact_id).id}


@router.patch("/leads/{lead_id}")
def update_lead(tenant_id: str, lead_id: str, status: str = Query(pattern="^(new|researching|contacted|qualified|dropped)$"),
                employer_id: str | None = None, _: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    lead = owned(s.get(Lead, lead_id), tenant_id, "lead")
    lead.status = status
    if employer_id:
        lead.employer_id = owned(s.get(Employer, employer_id), tenant_id, "employer").id
    return row_dict(lead)


# ============================================================================================ requisitions
class RequisitionIn(BaseModel):
    employer_id: str
    title: str = Field(min_length=2, max_length=300)
    description: str = Field(default="", max_length=20000)
    location: str | None = Field(default=None, max_length=200)
    work_mode: str = Field(default="hybrid", pattern="^(remote|hybrid|onsite)$")
    salary_min: Decimal | None = Field(default=None, ge=0)
    salary_max: Decimal | None = Field(default=None, ge=0)
    jurisdictions: list[str] = Field(default_factory=list)
    clearance_required: str | None = None
    lcat_id: str | None = None
    fee_percent: Decimal | None = Field(default=None, ge=0, le=50)
    owner: str | None = None


@router.post("/requisitions", status_code=201)
def create_requisition(tenant_id: str, body: RequisitionIn, p: Principal = Depends(RECRUITER),
                       s: Session = Depends(get_session)) -> dict:
    owned(s.get(Employer, body.employer_id), tenant_id, "employer")
    if body.location and any(ch.isdigit() for ch in body.location):
        raise HTTPException(422, "give a city/region or 'Remote', not a ZIP code")
    bad = set(body.jurisdictions) - {"NYC", "CO", "IL", "CA"}
    if bad:
        raise HTTPException(422, f"unknown jurisdictions {sorted(bad)} (NYC, CO, IL, CA)")
    if body.lcat_id:
        owned(s.get(Lcat, body.lcat_id), tenant_id, "LCAT")
    r = Requisition(tenant_id=tenant_id, **body.model_dump(exclude={"owner"}), owner=(body.owner or p.email).lower())
    s.add(r)
    s.flush()
    audit.record(s, tenant_id, p.actor, "requisition.created", "requisition", r.id)
    if r.description:
        enqueue(s, tenant_id, "requisition.draft_criteria", "intake", f"criteria:{r.id}:1", requisition_id=r.id)
    return {"id": r.id}


@router.get("/requisitions")
def list_requisitions(tenant_id: str, status: str | None = None, _: Principal = Depends(VIEWER),
                      s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Requisition).where(Requisition.tenant_id == tenant_id).order_by(Requisition.created_at.desc())
    if status:
        stmt = stmt.where(Requisition.status == status)
    return [row_dict(r, "description") for r in s.scalars(stmt)]


@router.get("/requisitions/{req_id}")
def get_requisition(tenant_id: str, req_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    r = owned(s.get(Requisition, req_id), tenant_id, "requisition")
    counts = dict(s.execute(select(Application.stage, func.count()).where(Application.requisition_id == r.id)
                            .group_by(Application.stage)).all())
    return {**row_dict(r), "pipeline": counts}


class CriteriaIn(BaseModel):
    criteria: list[dict]


@router.put("/requisitions/{req_id}/criteria")
def set_criteria(tenant_id: str, req_id: str, body: CriteriaIn, p: Principal = Depends(RECRUITER),
                 s: Session = Depends(get_session)) -> dict:
    r = owned(s.get(Requisition, req_id), tenant_id, "requisition")
    clean, problems = [], []
    for i, c in enumerate(body.criteria[:20], start=1):
        text = str(c.get("text", "")).strip()[:300]
        problem = criterion_problem(text)
        if problem:
            problems.append(f"{text}: {problem}")
        clean.append({"id": c.get("id") or f"c{i}", "text": text,
                      "kind": "required" if c.get("kind") == "required" else "preferred",
                      "category": c.get("category") if c.get("category") in
                      ("skill", "certification", "experience", "education", "clearance", "other") else "other"})
    if problems:
        raise HTTPException(422, {"criteria_not_job_related": problems})
    r.criteria, r.criteria_version = clean, r.criteria_version + 1
    r.criteria_approved_by = r.criteria_approved_at = None
    audit.record(s, tenant_id, p.actor, "requisition.criteria_set", "requisition", r.id, version=r.criteria_version)
    return {"criteria_version": r.criteria_version}


class OpenIn(BaseModel):
    assessment_ids: list[str] = Field(default_factory=list)


@router.post("/requisitions/{req_id}/approve-criteria")
def approve_criteria(tenant_id: str, req_id: str, body: OpenIn, p: Principal = Depends(RECRUITER),
                     s: Session = Depends(get_session)) -> dict:
    """A person approves the job-related criteria (and freezes the standardized exercises) before anyone is
    evaluated against them. Changing criteria later resets this."""
    r = owned(s.get(Requisition, req_id), tenant_id, "requisition")
    if not r.criteria:
        raise HTTPException(409, "no criteria to approve")
    if not any(c["kind"] == "required" for c in r.criteria):
        raise HTTPException(409, "mark at least one criterion as required")
    for aid in body.assessment_ids:
        owned(s.get(Assessment, aid), tenant_id, "assessment")
    if body.assessment_ids:
        plans.require_feature(tenant(s, tenant_id), "assessments")
    r.assessment_ids = body.assessment_ids
    r.criteria_approved_by, r.criteria_approved_at = p.email, utcnow()
    if r.status == "draft":
        plans.require_capacity(s, tenant(s, tenant_id), "open_roles")
        r.status, r.opened_at = "open", utcnow()
    audit.record(s, tenant_id, p.actor, "requisition.criteria_approved", "requisition", r.id, version=r.criteria_version)
    enqueue(s, tenant_id, "interview.guide", "interview", f"guide:{r.id}:v{r.criteria_version}", requisition_id=r.id)
    return {"status": r.status, "criteria_version": r.criteria_version}


@router.post("/requisitions/{req_id}/status")
def set_requisition_status(tenant_id: str, req_id: str, status: str = Query(pattern="^(open|on_hold|closed)$"),
                           p: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    r = owned(s.get(Requisition, req_id), tenant_id, "requisition")
    if status == "open" and not r.criteria_approved_at:
        raise HTTPException(409, "approve the criteria first")
    if status == "open" and r.status != "open":
        plans.require_capacity(s, tenant(s, tenant_id), "open_roles")
    r.status = status
    audit.record(s, tenant_id, p.actor, "requisition.status", "requisition", r.id, status=status)
    return {"status": status}


@router.post("/requisitions/{req_id}/source", status_code=202)
def source(tenant_id: str, req_id: str, _: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    plans.require_feature(tenant(s, tenant_id), "sourcing")
    owned(s.get(Requisition, req_id), tenant_id, "requisition")
    return {"job_id": enqueue(s, tenant_id, "sourcing.search", "sourcing", requisition_id=req_id).id}


# ============================================================================================ candidates
class CandidateIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=120)
    last_name: str = Field(min_length=1, max_length=120)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    phone: str | None = None
    city: str | None = None
    region: str | None = None
    country: str | None = Field(default=None, max_length=2)
    headline: str | None = None
    skills_text: str = ""
    source: str = Field(pattern="^(applied|referral|agency_network|event|candidate_portal)$")
    source_detail: str | None = None
    work_authorization_stated: str | None = None
    clearance_stated: str | None = None


@router.post("/candidates", status_code=201)
def create_candidate(tenant_id: str, body: CandidateIn, p: Principal = Depends(RECRUITER),
                     s: Session = Depends(get_session)) -> dict:
    from recruitops.agents.communication import is_suppressed

    email = body.email.lower()
    from recruitops.saas import require_test_data

    require_test_data(tenant(s, tenant_id), email)
    if is_suppressed(s, tenant_id, email):
        raise HTTPException(409, "this person asked not to be contacted")
    if s.scalar(select(Candidate.id).where(Candidate.tenant_id == tenant_id, Candidate.email == email)):
        raise HTTPException(409, "a candidate with this email exists")
    c = Candidate(tenant_id=tenant_id, **{**body.model_dump(), "email": email})
    s.add(c)
    s.flush()
    from recruitops import candidates

    dups = candidates.flag_duplicates(s, c, p.actor)
    enqueue(s, tenant_id, "sourcing.embed", "sourcing", f"embed:{c.id}:created", candidate_id=c.id)
    audit.record(s, tenant_id, p.actor, "candidate.created", "candidate", c.id, source=body.source)
    return {"id": c.id, "possible_duplicates": dups}


@router.get("/candidates")
def search_candidates(tenant_id: str, q_: str | None = Query(default=None, alias="q"), _: Principal = Depends(VIEWER),
                      s: Session = Depends(get_session)) -> list[dict]:
    stmt = (select(Candidate).where(Candidate.tenant_id == tenant_id, Candidate.anonymized_at.is_(None))
            .order_by(Candidate.last_activity_at.desc()).limit(200))
    if q_:
        like = f"%{q_}%"
        stmt = stmt.where((Candidate.skills_text.ilike(like)) | (Candidate.headline.ilike(like)) |
                          (Candidate.last_name.ilike(like)) | (Candidate.email.ilike(like)))
    return [{"id": c.id, "name": c.full_name, "headline": c.headline, "city": c.city, "region": c.region,
             "source": c.source, "do_not_contact": c.do_not_contact, "last_activity_at": c.last_activity_at}
            for c in s.scalars(stmt)]


@router.get("/candidates/{cand_id}")
def get_candidate(tenant_id: str, cand_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    consents = {}
    for k in ("processing", "talent_pool", "ai_assisted_review", "verification", "background_check"):
        consents[k] = compliance.has_consent(s, c.id, k)
    return {**row_dict(c), "consents": consents,
            "documents": [{k: getattr(d, k) for k in ("id", "kind", "filename", "scan_status", "created_at")}
                          for d in s.scalars(select(Document).where(Document.candidate_id == c.id))],
            "applications": [row_dict(a) for a in s.scalars(select(Application).where(Application.candidate_id == c.id))],
            "facts": [row_dict(f) for f in s.scalars(select(CandidateFact).where(CandidateFact.candidate_id == c.id))]}


@router.post("/candidates/{cand_id}/documents", status_code=202)
async def upload_document(tenant_id: str, cand_id: str, kind: str = Form(pattern="^(resume|cover_letter|work_sample|certificate)$"),
                          file: UploadFile = File(...), p: Principal = Depends(RECRUITER),
                          s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    return await store_upload(s, tenant_id, c, kind, file, p.actor)


async def store_upload(s: Session, tenant_id: str, c: Candidate, kind: str, file: UploadFile, actor: str) -> dict:
    from recruitops import providers
    from recruitops.resumes import RESUME_MAX_BYTES, ResumeRejected, check_resume
    from recruitops.storage import ScannerUnavailable

    limit = get_settings().max_upload_mb * 1024 * 1024
    data = await file.read(max(limit, RESUME_MAX_BYTES) + 1)
    if kind == "resume":  # résumés: PDF or Word, at most 5 MB
        try:
            check_resume(file.filename or "", len(data))
        except ResumeRejected as e:
            raise HTTPException(e.status, str(e)) from e
    try:
        ext = validate_upload(file.filename or "file", file.content_type or "", data)
    except IntakeRejected as e:
        raise HTTPException(400, str(e)) from e
    except ScannerUnavailable as e:
        raise HTTPException(503, "malware scanning is temporarily unavailable; the file was not accepted") from e
    digest = sha256(data)
    existing = s.scalar(select(Document).where(Document.tenant_id == tenant_id, Document.candidate_id == c.id,
                                               Document.sha256 == digest))
    if existing:
        return {"document_id": existing.id, "duplicate": True}
    key = f"{tenant_id}/candidates/{c.id}/{digest[:16]}-{safe_name(file.filename or 'file' + ext)}"
    providers.store_for(get_settings()).put(key, data)
    scanned_sync = get_settings().malware_scanner != "guardduty"
    d = Document(tenant_id=tenant_id, candidate_id=c.id, kind=kind, filename=safe_name(file.filename or "file" + ext),
                 mime_type=file.content_type or "application/octet-stream", sha256=digest, storage_key=key,
                 size_bytes=len(data), scan_status="clean" if scanned_sync else "pending")
    s.add(d)
    s.flush()
    c.last_activity_at = utcnow()
    audit.record(s, tenant_id, actor, "document.uploaded", "document", d.id, kind=kind)
    job = enqueue(s, tenant_id, "document.process", "documents", f"doc:{d.id}", candidate_id=c.id, document_id=d.id)
    return {"document_id": d.id, "job_id": job.id}


class ConsentIn(BaseModel):
    purpose: str = Field(pattern="^(processing|talent_pool|ai_assisted_review|verification|background_check)$")
    granted: bool
    note: str = Field(min_length=5, max_length=500)  # how and when the candidate gave it (call, email date)


@router.post("/candidates/{cand_id}/consents", status_code=201)
def record_consent(tenant_id: str, cand_id: str, body: ConsentIn, p: Principal = Depends(RECRUITER),
                   s: Session = Depends(get_session)) -> dict:
    """Record consent a candidate gave outside the portal (e.g. on a call). The portal is preferred: it captures
    the exact text shown. FCRA authorization must be written: it cannot be recorded here."""
    if body.purpose == "background_check":
        raise HTTPException(422, "FCRA authorization must be signed by the candidate in the portal")
    c = owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    row = compliance.record_consent(s, c, body.purpose, body.granted, "recruiter_call", p.actor)
    audit.record(s, tenant_id, p.actor, "consent.note", "candidate", c.id, note=body.note[:200])
    return {"id": row.id}


@router.post("/candidates/{cand_id}/portal-link", status_code=202)
def send_portal_link(tenant_id: str, cand_id: str, role: str = "", _: Principal = Depends(COORD),
                     s: Session = Depends(get_session)) -> dict:
    owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    job = enqueue(s, tenant_id, "communication.template", "communication", None, candidate_id=cand_id,
                  template="portal_access", with_portal_link=True, values={"role": role or "your application"})
    return {"job_id": job.id}


class FactIn(BaseModel):
    kind: str = Field(pattern="^(years_experience|education|certification)$")
    value: str = Field(min_length=1, max_length=200)
    verified: bool = False
    source: str = Field(default="resume", max_length=60)


@router.post("/candidates/{cand_id}/facts", status_code=201)
def add_fact(tenant_id: str, cand_id: str, body: FactIn, p: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    f = CandidateFact(tenant_id=tenant_id, candidate_id=cand_id, confirmed_by=p.email, **body.model_dump())
    s.add(f)
    s.flush()
    return {"id": f.id}


class ClearanceIn(BaseModel):
    level: str = Field(min_length=3, max_length=40)
    verified_on: date
    method: str = Field(min_length=5, max_length=300)  # e.g. "Confirmed by sponsoring FSO via DISS"


@router.post("/candidates/{cand_id}/clearance")
def verify_clearance(tenant_id: str, cand_id: str, body: ClearanceIn, p: Principal = Depends(LEAD),
                     s: Session = Depends(get_session)) -> dict:
    """Clearance is recorded only by a lead after confirmation through the authorized process."""
    c = owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    c.clearance_verified, c.clearance_verified_by, c.clearance_verified_on = body.level, p.email, body.verified_on
    audit.record(s, tenant_id, p.actor, "clearance.verified", "candidate", c.id, level=body.level, method=body.method)
    return {"clearance_verified": c.clearance_verified}


@router.get("/candidates/{cand_id}/export")
def export_candidate(tenant_id: str, cand_id: str, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    c = owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    audit.record(s, tenant_id, p.actor, "candidate.exported", "candidate", c.id)
    return compliance.export_candidate(s, c)


@router.post("/candidates/{cand_id}/anonymize")
def anonymize(tenant_id: str, cand_id: str, reason: str = Query(min_length=3), p: Principal = Depends(LEAD),
              s: Session = Depends(get_session)) -> dict:
    from recruitops import providers

    c = owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    compliance.anonymize_candidate(s, c, providers.store_for(get_settings()), p.actor, reason)
    return {"anonymized": True}


class LicenseIn(BaseModel):
    provider: str
    license_ref: str
    permitted_uses: list[str]
    expires_on: date | None = None
    notes: str | None = None


@router.post("/licenses", status_code=201)
def add_license(tenant_id: str, body: LicenseIn, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    lic = DataLicense(tenant_id=tenant_id, **body.model_dump())
    s.add(lic)
    s.flush()
    audit.record(s, tenant_id, p.actor, "license.added", "data_license", lic.id, provider=body.provider)
    return {"id": lic.id}


@router.post("/licenses/{license_id}/import", status_code=202)
async def import_candidates(tenant_id: str, license_id: str, file: UploadFile = File(...), p: Principal = Depends(RECRUITER),
                            s: Session = Depends(get_session)) -> dict:
    lic = owned(s.get(DataLicense, license_id), tenant_id, "licence")
    if tenant(s, tenant_id).sandbox:
        raise HTTPException(403, "this agency is in its trial and works with test data only: licensed imports "
                                 "start once the agency has a paid package and has completed onboarding")
    raw = (await file.read(5 * 1024 * 1024 + 1))
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "import files are limited to 5 MB")
    text = raw.decode("utf-8", "replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows or "email" not in rows[0]:
        raise HTTPException(422, "CSV needs a header row with at least: email, first_name, last_name")
    a = Approval(tenant_id=tenant_id, action="candidate.import_licensed",
                 summary=f"Import {len(rows)} candidates from {lic.provider} ({lic.license_ref}); permitted uses: "
                         f"{', '.join(lic.permitted_uses)}",
                 payload={"on_approve": {"type": "sourcing.import", "bot": "sourcing",
                                         "payload": {"license_id": lic.id, "csv": text}}},
                 requested_by=p.email, required_role="lead")
    s.add(a)
    s.flush()
    return {"approval_id": a.id, "rows": len(rows)}


# ============================================================================================ applications
class ApplicationIn(BaseModel):
    requisition_id: str
    candidate_id: str


@router.post("/applications", status_code=201)
def create_application(tenant_id: str, body: ApplicationIn, p: Principal = Depends(RECRUITER),
                       s: Session = Depends(get_session)) -> dict:
    r = owned(s.get(Requisition, body.requisition_id), tenant_id, "requisition")
    c = owned(s.get(Candidate, body.candidate_id), tenant_id, "candidate")
    if r.status != "open":
        raise HTTPException(409, "the requisition is not open")
    if c.anonymized_at:
        raise HTTPException(409, "candidate deleted")
    if s.scalar(select(Application.id).where(Application.requisition_id == r.id, Application.candidate_id == c.id)):
        raise HTTPException(409, "already in this pipeline")
    stage = "interested" if c.source in ("applied", "candidate_portal") and compliance.has_consent(s, c.id, "processing") else "sourced"
    a = Application(tenant_id=tenant_id, requisition_id=r.id, candidate_id=c.id, stage=stage, created_by=p.email,
                    stage_changed_by=p.actor)
    s.add(a)
    s.flush()
    s.add(StageEvent(tenant_id=tenant_id, application_id=a.id, from_stage=None, to_stage=stage, actor=p.actor))
    audit.record(s, tenant_id, p.actor, "application.created", "application", a.id)
    return {"id": a.id, "stage": stage}


@router.get("/requisitions/{req_id}/applications")
def list_applications(tenant_id: str, req_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    owned(s.get(Requisition, req_id), tenant_id, "requisition")
    rows = s.execute(select(Application, Candidate).join(Candidate, Candidate.id == Application.candidate_id)
                     .where(Application.requisition_id == req_id).order_by(Application.created_at)).all()
    return [{"id": a.id, "candidate_id": c.id, "name": c.full_name, "headline": c.headline, "stage": a.stage,
             "review_mode": a.review_mode, "stage_changed_at": a.stage_changed_at} for a, c in rows]


@router.get("/applications/{app_id}")
def get_application(tenant_id: str, app_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Application, app_id), tenant_id, "application")
    report = s.scalar(select(EvidenceReport).where(EvidenceReport.application_id == a.id)
                      .order_by(EvidenceReport.created_at.desc()).limit(1))
    return {**row_dict(a),
            "evidence": row_dict(report) if report else None,
            "assessments": [row_dict(x) for x in s.scalars(select(AssessmentAssignment).where(AssessmentAssignment.application_id == a.id))],
            "interviews": [row_dict(x) for x in s.scalars(select(Interview).where(Interview.application_id == a.id))],
            "verifications": [row_dict(x) for x in s.scalars(select(Verification).where(Verification.application_id == a.id))],
            "submission": (lambda x: row_dict(x) if x else None)(s.scalar(select(Submission).where(Submission.application_id == a.id))),
            "history": [row_dict(e) for e in s.scalars(select(StageEvent).where(StageEvent.application_id == a.id)
                                                       .order_by(StageEvent.created_at))]}


class MoveIn(BaseModel):
    stage: str
    reason: str | None = None
    note: str | None = Field(default=None, max_length=2000)


@router.post("/applications/{app_id}/move")
def move_application(tenant_id: str, app_id: str, body: MoveIn, p: Principal = Depends(RECRUITER),
                     s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Application, app_id), tenant_id, "application")
    try:
        pipeline.move(s, a, body.stage, p.actor, get_settings(), reason=body.reason, note=body.note)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e)) from e
    return {"stage": a.stage}


@router.post("/applications/{app_id}/outreach", status_code=202)
def outreach(tenant_id: str, app_id: str, _: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Application, app_id), tenant_id, "application")
    plans.require_feature(tenant(s, tenant_id), "outreach")
    if a.stage != "sourced":
        raise HTTPException(409, "outreach is for sourced candidates")
    return {"job_id": enqueue(s, tenant_id, "communication.draft_outreach", "communication", f"outreach-job:{a.id}",
                              candidate_id=a.candidate_id, application_id=a.id).id}


@router.post("/applications/{app_id}/evidence/review")
def review_evidence(tenant_id: str, app_id: str, notes: str = Query(min_length=3, max_length=2000),
                    p: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Application, app_id), tenant_id, "application")
    report = s.scalar(select(EvidenceReport).where(EvidenceReport.application_id == a.id)
                      .order_by(EvidenceReport.created_at.desc()).limit(1))
    if report is None:
        raise HTTPException(404, "no evidence report")
    report.reviewed_by, report.reviewed_at, report.reviewer_notes = p.email, utcnow(), notes
    audit.record(s, tenant_id, p.actor, "evidence.reviewed", "evidence_report", report.id)
    return {"reviewed": True}


class ScoreIn(BaseModel):
    scores: dict[str, float]


@router.post("/assignments/{asg_id}/score")
def score_assignment(tenant_id: str, asg_id: str, body: ScoreIn, p: Principal = Depends(RECRUITER),
                     s: Session = Depends(get_session)) -> dict:
    asg = owned(s.get(AssessmentAssignment, asg_id), tenant_id, "assignment")
    a = s.get(Assessment, asg.assessment_id)
    rubric = {r["id"]: r["max_points"] for r in a.rubric}
    if set(body.scores) != set(rubric):
        raise HTTPException(422, f"score every rubric item: {sorted(rubric)}")
    for k, v in body.scores.items():
        if not 0 <= v <= rubric[k]:
            raise HTTPException(422, f"{k} must be between 0 and {rubric[k]}")
    asg.scores, asg.scored_by, asg.scored_at, asg.status = body.scores, p.email, utcnow(), "scored"
    audit.record(s, tenant_id, p.actor, "assessment.scored", "assessment_assignment", asg.id)
    return {"total": sum(body.scores.values()), "max": sum(rubric.values())}


class InterviewIn(BaseModel):
    kind: str = Field(pattern="^(recruiter_screen|technical|employer)$")
    interviewers: list[str] = Field(default_factory=list)


@router.post("/applications/{app_id}/interviews", status_code=202)
def request_interview(tenant_id: str, app_id: str, body: InterviewIn, p: Principal = Depends(COORD),
                      s: Session = Depends(get_session)) -> dict:
    plans.require_feature(tenant(s, tenant_id), "scheduling")
    a = owned(s.get(Application, app_id), tenant_id, "application")
    if body.interviewers:
        existing = s.scalar(select(Interview).where(Interview.application_id == a.id, Interview.kind == body.kind,
                                                    Interview.status == "proposed"))
        if existing is None:
            s.add(Interview(tenant_id=tenant_id, application_id=a.id, kind=body.kind,
                            interviewers=[e.lower() for e in body.interviewers],
                            duration_minutes=60 if body.kind == "employer" else 45))
            s.flush()
    return {"job_id": enqueue(s, tenant_id, "interview.propose", "interview", f"interview:{a.id}:{body.kind}:{utcnow().date()}",
                              candidate_id=a.candidate_id, application_id=a.id, kind=body.kind).id}


class NoteIn(BaseModel):
    question_id: str | None = None
    note: str = Field(min_length=2, max_length=4000)


@router.post("/interviews/{itv_id}/notes", status_code=201)
def add_interview_note(tenant_id: str, itv_id: str, body: NoteIn, p: Principal = Depends(RECRUITER),
                       s: Session = Depends(get_session)) -> dict:
    itv = owned(s.get(Interview, itv_id), tenant_id, "interview")
    itv.notes = [*itv.notes, {"by": p.email, "question_id": body.question_id, "note": body.note, "at": utcnow().isoformat()}]
    if itv.status == "scheduled":
        itv.status = "completed"
    enqueue(s, tenant_id, "interview.summarize", "interview", None, interview_id=itv.id)
    return {"notes": len(itv.notes)}


# ============================================================================================ verification
class VerificationIn(BaseModel):
    candidate_id: str
    application_id: str | None = None
    kind: str = Field(pattern="^(certification|employment|education|identity|clearance)$")
    claim: dict
    is_consumer_report: bool = False
    price_usd: Decimal = Field(default=Decimal(0), ge=0)


@router.post("/verifications", status_code=202)
def request_verification(tenant_id: str, body: VerificationIn, p: Principal = Depends(RECRUITER),
                         s: Session = Depends(get_session)) -> dict:
    plans.require_feature(tenant(s, tenant_id), "verification")
    owned(s.get(Candidate, body.candidate_id), tenant_id, "candidate")
    purpose = "background_check" if body.is_consumer_report else "verification"
    if not compliance.has_consent(s, body.candidate_id, purpose):
        raise HTTPException(409, f"the candidate has not authorized this ({purpose}); send them the portal link")
    v = Verification(tenant_id=tenant_id, **body.model_dump(), provider="pending")
    s.add(v)
    s.flush()
    enqueue(s, tenant_id, "verification.run", "verification", f"verify:{v.id}", candidate_id=v.candidate_id, verification_id=v.id)
    return {"id": v.id}


class ResolveIn(BaseModel):
    outcome: str = Field(pattern="^(cleared|candidate_explained|follow_up)$")
    note: str = Field(min_length=5, max_length=2000)


@router.post("/verifications/{vid}/resolve")
def resolve_verification(tenant_id: str, vid: str, body: ResolveIn, p: Principal = Depends(RECRUITER),
                         s: Session = Depends(get_session)) -> dict:
    v = owned(s.get(Verification, vid), tenant_id, "verification")
    v.outcome, v.reviewed_by, v.reviewed_at = body.outcome, p.email, utcnow()
    audit.record(s, tenant_id, p.actor, "verification.resolved", "verification", v.id, outcome=body.outcome)
    return {"outcome": v.outcome}


@router.post("/verifications/{vid}/adverse-action", status_code=202)
async def fcra_adverse_action(tenant_id: str, vid: str, stage: str = Query(pattern="^(pre_adverse|final)$"),
                              report: UploadFile | None = File(default=None),
                              summary_of_rights: UploadFile | None = File(default=None),
                              p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    """FCRA steps for a consumer report. Pre-adverse: the lead uploads the consumer report and the CFPB "A Summary of
    Your Rights Under the Fair Credit Reporting Act"; both are published to the candidate's page and the notice links
    there. Final: only after the waiting period."""
    from recruitops.models import AdverseActionNotice

    v = owned(s.get(Verification, vid), tenant_id, "verification")
    if not v.is_consumer_report:
        raise HTTPException(409, "FCRA adverse-action steps apply to consumer reports only")
    c = s.get(Candidate, v.candidate_id)
    if stage == "final":
        pre = s.scalar(select(AdverseActionNotice).where(AdverseActionNotice.verification_id == v.id,
                                                         AdverseActionNotice.stage == "pre_adverse"))
        if pre is None:
            raise HTTPException(409, "send the pre-adverse notice first")
        if date.today() < pre.earliest_final_on:
            raise HTTPException(409, f"the candidate has until {pre.earliest_final_on} to respond")
    else:
        if report is None or summary_of_rights is None:
            raise HTTPException(422, "upload the consumer report and the CFPB Summary of Your Rights (PDF)")
        for kind, upload in (("consumer_report", report), ("rights_summary", summary_of_rights)):
            if not (upload.filename or "").lower().endswith(".pdf"):
                raise HTTPException(422, f"{kind.replace('_', ' ')} must be a PDF")
            await store_upload(s, tenant_id, c, kind, upload, p.actor)
    wait = get_settings().fcra_pre_adverse_wait_business_days
    link = issue_portal_link(s, tenant_id, "candidate", c.id, days=60)
    body = (f"Dear {c.first_name},\n\n" + (
        "We are considering a decision that may be adverse to you, based in whole or in part on a consumer report. "
        "A copy of the report and \"A Summary of Your Rights Under the Fair Credit Reporting Act\" are on your "
        f"private candidate page: {link}\n\nYou may dispute the report's accuracy or completeness with the reporting "
        f"agency. We will wait at least {wait} business days before making a final decision." if stage == "pre_adverse" else
        "We have made a final decision that was based in whole or in part on a consumer report. The reporting agency "
        "did not make this decision and cannot explain why it was made. You have the right to a free copy of the "
        "report from the agency within 60 days and to dispute its accuracy or completeness."))
    msg = Message(tenant_id=tenant_id, candidate_id=c.id, direction="out",
                  purpose="fcra_pre_adverse" if stage == "pre_adverse" else "fcra_final", to_address=c.email,
                  subject="Notice regarding your background report", body=body, status="pending_approval",
                  drafted_by=p.actor)
    s.add(msg)
    s.flush()
    action = "fcra.pre_adverse" if stage == "pre_adverse" else "fcra.final_adverse"
    appr = human_approval(s, tenant_id, action, f"FCRA {stage} notice to {c.full_name}", p, {"message_id": msg.id})
    enqueue(s, tenant_id, "communication.send", "communication", f"send:{msg.id}", candidate_id=c.id,
            message_id=msg.id, approval_id=appr.id)
    s.add(AdverseActionNotice(tenant_id=tenant_id, candidate_id=c.id, verification_id=v.id, stage=stage, sent_by=p.email,
                              earliest_final_on=compliance.business_days_after(date.today(), wait) if stage == "pre_adverse" else None))
    s.add(NoticeRecord(tenant_id=tenant_id, candidate_id=c.id, kind=f"fcra_{stage}", content_version="2026-12-v1",
                       message_id=msg.id))
    return {"message_id": msg.id}


# ============================================================================================ submission & placement
class SubmissionIn(BaseModel):
    summary: str = Field(min_length=20, max_length=5000)


@router.post("/applications/{app_id}/submission", status_code=201)
def prepare_submission(tenant_id: str, app_id: str, body: SubmissionIn, p: Principal = Depends(RECRUITER),
                       s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Application, app_id), tenant_id, "application")
    if a.stage != "interview":
        raise HTTPException(409, "submit candidates after your interview")
    r = s.get(Requisition, a.requisition_id)
    if s.get(Employer, r.employer_id).agreement_status != "approved":
        raise HTTPException(409, "the employer's fees and terms are not approved yet (lifecycle step 2)")
    sub = s.scalar(select(Submission).where(Submission.application_id == a.id))
    if sub is None:
        sub = Submission(tenant_id=tenant_id, application_id=a.id, employer_id=r.employer_id, summary=body.summary,
                         recruiter_approved_by=p.email)
        s.add(sub)
    else:
        sub.summary = body.summary
    s.flush()
    enqueue(s, tenant_id, "submission.request_candidate_approval", "submission", f"sub-request:{sub.id}",
            candidate_id=a.candidate_id, submission_id=sub.id)
    audit.record(s, tenant_id, p.actor, "submission.prepared", "submission", sub.id)
    return {"submission_id": sub.id, "status": sub.status}


class PlacementIn(BaseModel):
    base_salary: Decimal = Field(gt=0)
    start_date: date
    fee_percent: Decimal | None = Field(default=None, ge=0, le=50)
    employer_decision_note: str = Field(min_length=5, max_length=1000)


@router.post("/applications/{app_id}/placement", status_code=201)
def record_placement(tenant_id: str, app_id: str, body: PlacementIn, p: Principal = Depends(RECRUITER),
                     s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Application, app_id), tenant_id, "application")
    if a.stage != "offer":
        raise HTTPException(409, "record a placement once the employer's offer is accepted")
    r = s.get(Requisition, a.requisition_id)
    emp = s.get(Employer, r.employer_id)
    if emp.agreement_status != "approved":
        raise HTTPException(409, "the employer's fees and terms are not approved yet")
    sub = s.scalar(select(Submission).where(Submission.application_id == a.id))
    if sub is None or sub.candidate_decision != "accepted":
        raise HTTPException(409, "the candidate has not accepted the offer (portal, or POST /submissions/{id}/candidate-decision)")
    pct = body.fee_percent or r.fee_percent or emp.fee_percent
    settings = get_settings()
    if not Decimal(str(settings.fee_percent_min)) <= pct <= Decimal(str(settings.fee_percent_max)):
        raise HTTPException(422, f"fee must be within the agency's {settings.fee_percent_min}-{settings.fee_percent_max}% range")
    fee = fee_for(body.base_salary, pct)
    m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == (r.owner or p.email)))
    commission = (fee * (m.commission_percent if m else Decimal(0)) / 100).quantize(Decimal("0.01"))
    pl = Placement(tenant_id=tenant_id, application_id=a.id, employer_id=emp.id, base_salary=body.base_salary,
                   fee_percent=pct, fee_amount=fee, start_date=body.start_date,
                   guarantee_until=body.start_date + timedelta(days=emp.guarantee_days), recruiter=r.owner,
                   commission_amount=commission, recorded_by=p.email)
    s.add(pl)
    s.flush()
    pipeline.move(s, a, "placed", p.actor, get_settings(), note=body.employer_decision_note)
    s.add(Approval(tenant_id=tenant_id, action="placement.invoice",
                   summary=f"Invoice {emp.name} {fee:,.2f} USD ({pct}% of {body.base_salary:,.2f}) for {r.title}",
                   payload={"placement_id": pl.id, "on_approve": {"type": "placement.invoice", "bot": "orchestrator",
                                                                   "payload": {"placement_id": pl.id}}},
                   requested_by="orchestrator", required_role="lead"))
    audit.record(s, tenant_id, p.actor, "placement.recorded", "placement", pl.id, fee=str(fee))
    return {"placement_id": pl.id, "fee_amount": str(fee), "guarantee_until": pl.guarantee_until.isoformat()}


@router.post("/placements/{pl_id}/status")
def placement_status(tenant_id: str, pl_id: str, status: str = Query(pattern="^(started|fell_off|replaced|refunded)$"),
                     p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    pl = owned(s.get(Placement, pl_id), tenant_id, "placement")
    if status == "refunded" and rank(role_in(s, tenant_id, p) or "viewer") < rank("owner"):
        raise HTTPException(403, "refunds need the owner")
    pl.status = status
    audit.record(s, tenant_id, p.actor, "placement.status", "placement", pl.id, status=status)
    return {"status": status}


# ============================================================================================ review queue & ops
class DecisionIn(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=2000)


@router.get("/approvals")
def list_approvals(tenant_id: str, status: str = "pending", _: Principal = Depends(VIEWER),
                   s: Session = Depends(get_session)) -> list[dict]:
    rows = s.scalars(select(Approval).where(Approval.tenant_id == tenant_id, Approval.status == status)
                     .order_by(Approval.created_at))
    out = []
    for a in rows:
        d = {k: getattr(a, k) for k in ("id", "action", "summary", "status", "required_role", "requested_by",
                                         "decided_by", "decided_at", "created_at")}
        mid = (a.payload or {}).get("message_id")
        if mid:
            m = s.get(Message, mid)
            d["message"] = {"to": m.to_address, "subject": m.subject, "body": m.body} if m else None
        out.append(d)
    return out


@router.post("/approvals/{approval_id}/decision")
def decide(tenant_id: str, approval_id: str, body: DecisionIn, p: Principal = Depends(VIEWER),
           s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Approval, approval_id), tenant_id, "approval")
    check_role(s, tenant_id, p, a.required_role if a.required_role in ROLES else "lead")
    if a.requested_by == p.email:
        raise HTTPException(403, "you cannot approve your own request")
    if a.action == "submission.send":
        sub = s.get(Submission, (a.payload or {}).get("submission_id"))
        if sub is None or sub.candidate_approved_at is None:
            raise HTTPException(409, "the candidate has not approved this submission")
    try:
        approvals_mod.decide(s, a, approve=body.approve, decided_by=p.email, note=body.note)
    except approvals_mod.ApprovalError as e:
        raise HTTPException(409, str(e)) from e
    if not body.approve and (a.payload or {}).get("message_id"):
        m = s.get(Message, a.payload["message_id"])
        if m:
            m.status = "draft"
    return {"status": a.status.value, "decided_by": a.decided_by}


@router.get("/tasks")
def list_tasks(tenant_id: str, status: str = "open", mine: bool = False, p: Principal = Depends(VIEWER),
               s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Task).where(Task.tenant_id == tenant_id, Task.status == status).order_by(Task.due_date, Task.created_at)
    if mine:
        stmt = stmt.where(Task.assignee == p.email)
    return [row_dict(t) for t in s.scalars(stmt.limit(500))]


@router.post("/tasks/{task_id}/close")
def close_task(tenant_id: str, task_id: str, p: Principal = Depends(COORD), s: Session = Depends(get_session)) -> dict:
    t = owned(s.get(Task, task_id), tenant_id, "task")
    t.status, t.closed_by, t.closed_at = "done", p.email, utcnow()
    if t.kind == "adverse_explanation" and t.application_id:
        a = s.get(Application, t.application_id)
        sent = s.scalar(select(Message.id).where(Message.candidate_id == a.candidate_id, Message.purpose == "adverse_explanation",
                                                 Message.status == "sent"))
        if sent is None:
            raise HTTPException(409, "the explanation has not been sent yet (approve it in the review queue)")
        a.adverse_explanation_sent_at = a.adverse_explanation_sent_at or utcnow()
    return {"status": "done"}


@router.get("/jobs")
def list_jobs(tenant_id: str, status: str | None = None, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Job).where(Job.tenant_id == tenant_id).order_by(Job.created_at.desc()).limit(200)
    if status:
        stmt = stmt.where(Job.status == JobStatus(status))
    return [{k: getattr(j, k) for k in ("id", "type", "bot", "status", "attempts", "last_error", "created_at")} for j in s.scalars(stmt)]


@router.post("/jobs/{job_id}/replay")
def replay(tenant_id: str, job_id: str, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    job = owned(s.get(Job, job_id), tenant_id, "job")
    if job.status != JobStatus.dead:
        raise HTTPException(409, "only dead-letter jobs can be replayed")
    q.requeue_dead(s, job, p.actor)
    return {"status": job.status.value}


@router.get("/audit")
def audit_log(tenant_id: str, entity_id: str | None = None, limit: int = Query(200, le=1000), _: Principal = Depends(LEAD),
              s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(AuditEvent).where(AuditEvent.tenant_id == tenant_id).order_by(AuditEvent.id.desc()).limit(limit)
    if entity_id:
        stmt = stmt.where(AuditEvent.entity_id == entity_id)
    return [row_dict(e) for e in s.scalars(stmt)]


# ============================================================================================ compliance & analytics
@router.get("/compliance/policy")
def policy_table(tenant_id: str, _: Principal = Depends(VIEWER)) -> dict:
    return policy.rules()


@router.get("/compliance/bias-report")
def bias_report(tenant_id: str, from_stage: str = "screening", days: int = Query(365, ge=30, le=1100),
                p: Principal = Depends(compliance_officer), s: Session = Depends(get_session)) -> dict:
    audit.record(s, tenant_id, p.actor, "bias_report.viewed", "tenant", tenant_id)
    return compliance.impact_ratios(s, tenant_id, from_stage=from_stage, since=utcnow() - timedelta(days=days))


@router.get("/compliance/data-requests")
def list_data_requests(tenant_id: str, status: str = "open", _: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(r) for r in s.scalars(select(DataRequest).where(DataRequest.tenant_id == tenant_id,
                                                                     DataRequest.status == status).order_by(DataRequest.due_on))]


class ResolveRequestIn(BaseModel):
    status: str = Field(pattern="^(completed|declined)$")
    resolution: str = Field(min_length=5, max_length=4000)


@router.post("/compliance/data-requests/{rid}/resolve")
def resolve_data_request(tenant_id: str, rid: str, body: ResolveRequestIn, p: Principal = Depends(LEAD),
                         s: Session = Depends(get_session)) -> dict:
    r = owned(s.get(DataRequest, rid), tenant_id, "request")
    if r.kind == "deletion" and body.status == "completed":
        from recruitops import providers

        c = s.get(Candidate, r.candidate_id)
        if c and not c.anonymized_at:
            compliance.anonymize_candidate(s, c, providers.store_for(get_settings()), p.actor, "deletion request")
    r.status, r.resolution, r.resolved_by, r.completed_at = body.status, body.resolution, p.email, utcnow()
    audit.record(s, tenant_id, p.actor, f"data_request.{body.status}", "data_request", r.id, kind=r.kind)
    return {"status": r.status}


@router.get("/analytics")
def analytics(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    """Workflow health, cost, funnel conversion, placements, revenue, retention, satisfaction and fairness flags."""
    plans.require_feature(tenant(s, tenant_id), "analytics")
    from recruitops import finance

    return finance.analytics(s, tenant_id)


# ============================================================================================ assessments & govcon
class AssessmentIn(BaseModel):
    skill: str
    title: str
    instructions: str = Field(min_length=20)
    rubric: list[dict]
    time_limit_minutes: int = Field(default=90, ge=10, le=480)


@router.post("/assessments", status_code=201)
def create_assessment(tenant_id: str, body: AssessmentIn, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    plans.require_feature(tenant(s, tenant_id), "assessments")
    rubric = [{"id": r.get("id") or f"r{i}", "criterion": str(r["criterion"])[:300], "max_points": int(r.get("max_points", 5))}
              for i, r in enumerate(body.rubric, start=1)]
    a = Assessment(tenant_id=tenant_id, **body.model_dump(exclude={"rubric"}), rubric=rubric)
    s.add(a)
    s.flush()
    return {"id": a.id}


@router.get("/assessments")
def list_assessments(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(a) for a in s.scalars(select(Assessment).where(Assessment.tenant_id == tenant_id))]


class LcatIn(BaseModel):
    contract: str
    code: str
    title: str
    min_years: int = 0
    min_education: str | None = None
    education_substitution_years: int = 0
    required_certs: list[list[str]] = Field(default_factory=list)
    clearance_required: str | None = None
    description: str = ""


@router.post("/lcats/{lcat_id}/screen", status_code=202)
def screen_lcat(tenant_id: str, lcat_id: str, p: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    """The GovTalent agent checks the talent pool against this labour category (neutral order, for review)."""
    plans.require_feature(tenant(s, tenant_id), "govcon")
    owned(s.get(Lcat, lcat_id), tenant_id, "labour category")
    n = s.scalar(select(func.count(Job.id)).where(Job.tenant_id == tenant_id, Job.type == "govcon.screen_pool")) or 0
    job = q.enqueue(s, tenant_id=tenant_id, type="govcon.screen_pool", bot="govtalent",
                    idempotency_key=f"lcat-screen:{lcat_id}:{n + 1}", payload={"lcat_id": lcat_id})
    return {"job_id": job.id}


@router.post("/lcats", status_code=201)
def create_lcat(tenant_id: str, body: LcatIn, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    plans.require_feature(tenant(s, tenant_id), "govcon")
    lc = Lcat(tenant_id=tenant_id, **body.model_dump())
    s.add(lc)
    s.flush()
    return {"id": lc.id}


@router.get("/lcats/{lcat_id}/qualify/{cand_id}")
def qualify(tenant_id: str, lcat_id: str, cand_id: str, _: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    lc = owned(s.get(Lcat, lcat_id), tenant_id, "LCAT")
    c = owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    return govcon.qualify(s, c, lc)


class StaffingIn(BaseModel):
    bid: str = Field(min_length=3, max_length=200)
    lcat_id: str
    candidate_id: str


@router.post("/staffing-plan", status_code=201)
def add_staffing(tenant_id: str, body: StaffingIn, p: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> dict:
    lc = owned(s.get(Lcat, body.lcat_id), tenant_id, "LCAT")
    c = owned(s.get(Candidate, body.candidate_id), tenant_id, "candidate")
    e = StaffingPlanEntry(tenant_id=tenant_id, bid=body.bid, lcat_id=lc.id, candidate_id=c.id,
                          qualification=govcon.qualify(s, c, lc), created_by=p.email,
                          letter_of_commitment="signed" if compliance.has_consent(s, c.id, f"proposal_naming:{body.bid}") else "requested")
    s.add(e)
    s.flush()
    return {"id": e.id, "qualification": e.qualification["overall"], "letter_of_commitment": e.letter_of_commitment}


@router.get("/staffing-plan", response_class=PlainTextResponse)
def staffing_csv(tenant_id: str, bid: str, _: Principal = Depends(RECRUITER), s: Session = Depends(get_session)) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["LCAT", "Title", "Candidate", "Qualification", "Letter of commitment", "Named in proposal"])
    for e in s.scalars(select(StaffingPlanEntry).where(StaffingPlanEntry.tenant_id == tenant_id, StaffingPlanEntry.bid == bid)):
        lc, c = s.get(Lcat, e.lcat_id), s.get(Candidate, e.candidate_id)
        named = compliance.has_consent(s, c.id, f"proposal_naming:{bid}")
        w.writerow([lc.code, lc.title, c.full_name if named else f"Candidate {c.id[:6]} (consent pending)",
                    e.qualification.get("overall"), e.letter_of_commitment, "yes" if named else "no"])
    return out.getvalue()


# ============================================================================================ billing
@router.post("/billing/checkout")
def checkout(tenant_id: str, plan: str = Query(pattern="^(starter|growth|scale)$"), p: Principal = Depends(OWNER),
             s: Session = Depends(get_session)) -> dict:
    import json as _json
    import os

    from recruitops import providers

    t = tenant(s, tenant_id)
    prices = _json.loads(os.environ.get("RECRUITOPS_STRIPE_PRICES", "{}"))
    if plan not in prices and get_settings().billing_provider == "stripe":
        raise HTTPException(503, f"no Stripe price configured for {plan}")
    billing = providers.billing_for(get_settings())
    t.stripe_customer_id = billing.ensure_customer(t.name, p.email, {"tenant_id": t.id}, t.stripe_customer_id)
    base = get_settings().public_base_url.rstrip("/")
    url = billing.subscription_checkout(t.stripe_customer_id, prices.get(plan, f"price_{plan}"), f"{base}/?billing=ok",
                                        f"{base}/?billing=cancelled", {"tenant_id": t.id, "plan": plan})
    return {"checkout_url": url}


from recruitops import api_ext, portal_ext  # noqa: E402
from recruitops.portal import portal_router, public_router  # noqa: E402

app.include_router(router)
from recruitops import saas  # noqa: E402

app.include_router(saas.public)
app.include_router(saas.tenant_router)
app.include_router(saas.platform)
from recruitops import intake  # noqa: E402

app.include_router(intake.public)
app.include_router(intake.portal)
app.include_router(intake.staff)
from recruitops import career  # noqa: E402

app.include_router(career.router)
from recruitops import contracts  # noqa: E402

app.include_router(contracts.staff)
app.include_router(contracts.portal)
from recruitops import briefs  # noqa: E402

app.include_router(briefs.staff)
app.include_router(briefs.candidate)
app.include_router(briefs.client)
from recruitops import sms  # noqa: E402

app.include_router(sms.portal)
app.include_router(sms.webhooks)
app.include_router(api_ext.router, dependencies=[Depends(current_principal)])
app.include_router(api_ext.platform)
app.include_router(api_ext.ops)
app.include_router(public_router)
app.include_router(portal_router)
app.include_router(portal_ext.router)
