"""Candidate portal, employer portal, public job pages and webhooks."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from recruitops import audit, compliance, pipeline, plans
from recruitops import queue as q
from recruitops.auth import PortalSubject, candidate_portal, employer_portal
from recruitops.config import get_settings
from recruitops.db import bind_tenant, get_session
from recruitops.models import (
    Application,
    Approval,
    Assessment,
    AssessmentAssignment,
    BillingEvent,
    Candidate,
    CareerSubscription,
    DataRequest,
    DemographicResponse,
    Document,
    Employer,
    EvidenceReport,
    Interview,
    Placement,
    Requisition,
    Submission,
    Tenant,
    utcnow,
)

STATIC = Path(__file__).parent / "static"
public_router = APIRouter()
portal_router = APIRouter(prefix="/portal/api")

CANDIDATE_STAGE_LABELS = {  # what a candidate sees: plain, no internal notes
    "sourced": "Not yet contacted", "contacted": "We reached out", "interested": "Application received",
    "screening": "Under review", "assessment": "Technical exercise", "interview": "Interviewing",
    "submitted": "Presented to the employer", "employer_interview": "Interviewing with the employer",
    "offer": "Offer stage", "placed": "Hired", "rejected": "Not moving forward", "withdrawn": "Withdrawn",
}


def _agency(s: Session, tenant_id: str) -> dict:
    t = s.get(Tenant, tenant_id)
    b = t.branding or {}
    return {"name": b.get("display_name") or t.name, "color": b.get("primary_color"), "logo_url": b.get("logo_url"),
            "support_email": b.get("support_email"), "footer": b.get("portal_footer")}


# ============================================================================================ pages
@public_router.get("/portal/candidate", response_class=HTMLResponse, include_in_schema=False)
def candidate_page() -> str:
    return (STATIC / "candidate.html").read_text()


@public_router.get("/portal/employer", response_class=HTMLResponse, include_in_schema=False)
def employer_page() -> str:
    return (STATIC / "employer.html").read_text()


@public_router.get("/jobs/{slug}", response_class=HTMLResponse, include_in_schema=False)
def jobs_page(slug: str) -> str:
    return (STATIC / "jobs.html").read_text()


# ============================================================================================ public jobs + apply
@public_router.get("/public/{slug}/jobs")
def public_jobs(slug: str, s: Session = Depends(get_session)) -> dict:
    t = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if t is None:
        raise HTTPException(404, "not found")
    bind_tenant(s, t.id)
    reqs = s.scalars(select(Requisition).where(Requisition.tenant_id == t.id, Requisition.status == "open"))
    return {"agency": _agency(s, t.id),
            "ai_use": "We use software that looks for evidence of each role's published requirements in your documents "
                      "and quotes it for a recruiter. It does not score, rank or decide; people make every decision. "
                      "You can ask for a review without the software.",
            "jobs": [{"id": r.id, "title": r.title, "location": r.location, "work_mode": r.work_mode,
                      "salary_min": str(r.salary_min) if r.salary_min else None,
                      "salary_max": str(r.salary_max) if r.salary_max else None,
                      "description": r.description[:5000], "requirements": [c["text"] for c in r.criteria]} for r in reqs]}


@public_router.post("/public/{slug}/jobs/{req_id}/apply", status_code=201)
async def apply(slug: str, req_id: str, request: Request, first_name: str = Form(min_length=1, max_length=120),
                last_name: str = Form(min_length=1, max_length=120), email: str = Form(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
                city: str | None = Form(default=None), region: str | None = Form(default=None),
                consent_processing: bool = Form(...), consent_talent_pool: bool = Form(default=False),
                human_only_review: bool = Form(default=False), resume: UploadFile | None = File(default=None),
                s: Session = Depends(get_session)) -> dict:
    from recruitops.api import store_upload

    t = s.scalar(select(Tenant).where(Tenant.slug == slug))
    if t is None:
        raise HTTPException(404, "job not found")
    bind_tenant(s, t.id)
    r = s.get(Requisition, req_id)
    if r is None or r.tenant_id != t.id or r.status != "open":
        raise HTTPException(404, "job not found")
    if not consent_processing:
        raise HTTPException(422, "we need your agreement to process your application")
    email = email.strip().lower()
    from recruitops.saas import require_test_data

    require_test_data(t, email)
    c = s.scalar(select(Candidate).where(Candidate.tenant_id == t.id, Candidate.email == email))
    if c is None:
        c = Candidate(tenant_id=t.id, first_name=first_name, last_name=last_name, email=email, city=city, region=region,
                      source="applied", source_detail=f"job page {r.id}")
        s.add(c)
        s.flush()
        from recruitops import candidates

        candidates.flag_duplicates(s, c, f"candidate:{c.id}")
    elif c.anonymized_at:
        raise HTTPException(409, "please contact the agency")
    compliance.record_consent(s, c, "processing", True, "portal", f"candidate:{c.id}")
    if consent_talent_pool:
        compliance.record_consent(s, c, "talent_pool", True, "portal", f"candidate:{c.id}")
    if resume is not None and resume.filename:  # a résumé is optional (PDF or Word, 5 MB)
        await store_upload(s, t.id, c, "resume", resume, f"candidate:{c.id}")
    a = s.scalar(select(Application).where(Application.requisition_id == r.id, Application.candidate_id == c.id))
    if a is None:
        a = Application(tenant_id=t.id, requisition_id=r.id, candidate_id=c.id, stage="interested",
                        review_mode="human_only" if human_only_review else "ai_assisted", created_by=f"candidate:{c.id}")
        s.add(a)
        s.flush()
        from recruitops.models import StageEvent

        s.add(StageEvent(tenant_id=t.id, application_id=a.id, from_stage=None, to_stage="interested",
                         actor=f"candidate:{c.id}"))
    q.enqueue(s, tenant_id=t.id, type="communication.template", bot="communication", candidate_id=c.id,
              idempotency_key=f"applied:{a.id}",
              payload={"candidate_id": c.id, "template": "portal_access", "with_portal_link": True,
                       "values": {"role": r.title}, "key": f"applied-msg:{a.id}"})
    audit.record(s, t.id, f"candidate:{c.id}", "candidate.applied", "application", a.id, review_mode=a.review_mode)
    return {"application_id": a.id, "message": "Thanks — check your email for a private link to follow your application."}


# ============================================================================================ candidate portal
@portal_router.get("/candidate/me")
def candidate_me(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    c = p.candidate
    apps = []
    for a in s.scalars(select(Application).where(Application.candidate_id == c.id)):
        r = s.get(Requisition, a.requisition_id)
        emp = s.get(Employer, r.employer_id)
        sub = s.scalar(select(Submission).where(Submission.application_id == a.id))
        assignments = [{"id": x.id, "title": s.get(Assessment, x.assessment_id).title,
                        "instructions": s.get(Assessment, x.assessment_id).instructions,
                        "status": x.status, "due_at": x.due_at, "accommodation": x.accommodation}
                       for x in s.scalars(select(AssessmentAssignment).where(AssessmentAssignment.application_id == a.id))]
        interviews = [{"id": i.id, "kind": i.kind, "status": i.status, "slots": i.proposed_slots, "start_at": i.start_at,
                       "can_reschedule": i.reschedule_count < get_settings().interview_max_reschedules}
                      for i in s.scalars(select(Interview).where(Interview.application_id == a.id,
                                                                 Interview.status.in_(["proposed", "scheduled"])))]
        disclosed = a.stage in ("submitted", "employer_interview", "offer", "placed") or (sub and sub.status == "awaiting_candidate")
        apps.append({"id": a.id, "role": r.title, "employer": emp.name if disclosed else "Confidential client",
                     "status": CANDIDATE_STAGE_LABELS.get(a.stage, a.stage), "review_mode": a.review_mode,
                     "submission": ({"id": sub.id, "status": sub.status, "summary": sub.summary, "employer": emp.name,
                                     "offer": sub.offer or None, "candidate_decision": sub.candidate_decision}
                                    if sub else None),
                     "assessments": assignments, "interviews": interviews})
    consents = {k: compliance.has_consent(s, c.id, k)
                for k in ("processing", "talent_pool", "ai_assisted_review", "verification", "background_check")}
    provided = [{"id": d.id, "kind": d.kind, "filename": d.filename, "created_at": d.created_at}
                for d in s.scalars(select(Document).where(Document.candidate_id == c.id,
                                                          Document.kind.in_(PROVIDED_TO_CANDIDATE),
                                                          Document.scan_status == "clean"))]
    return {"agency": _agency(s, c.tenant_id), "documents_for_you": provided,
            "profile": {"first_name": c.first_name, "last_name": c.last_name, "email": c.email, "city": c.city,
                        "region": c.region, "headline": c.headline},
            "applications": apps, "consents": consents,
            "consent_texts": {k: compliance.consent_text(k, agency=_agency(s, c.tenant_id)["name"])[1]
                              for k in ("processing", "talent_pool", "ai_assisted_review", "verification", "background_check")},
            "self_id_on_file": s.scalar(select(DemographicResponse.id).where(DemographicResponse.candidate_id == c.id)) is not None,
            "preferences": c.preferences or {}, **_extras().candidate_extras(s, c.id),
            "career_available": _extras()._career_enabled(s, c.tenant_id)}


PROVIDED_TO_CANDIDATE = ("consumer_report", "rights_summary")


def _extras():
    from recruitops import portal_ext  # imported late: portal_ext builds on the staff API module

    return portal_ext


@portal_router.get("/candidate/documents/{doc_id}")
def candidate_document(doc_id: str, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> Response:
    """Documents the agency must give the candidate (FCRA consumer report and summary of rights)."""
    from recruitops import providers

    d = s.get(Document, doc_id)
    if d is None or d.candidate_id != p.candidate.id or d.kind not in PROVIDED_TO_CANDIDATE or d.scan_status != "clean":
        raise HTTPException(404, "not found")
    audit.record(s, p.tenant_id, p.actor, "document.downloaded_by_candidate", "document", d.id, kind=d.kind)
    return Response(providers.store_for(get_settings()).get(d.storage_key), media_type=d.mime_type,
                    headers={"Content-Disposition": f'attachment; filename="{d.filename}"'})


class PortalConsentIn(BaseModel):
    purpose: str = Field(pattern="^(processing|talent_pool|ai_assisted_review|verification|background_check)$")
    granted: bool
    signature: str | None = Field(default=None, max_length=200)  # typed full name, required for FCRA authorization


@portal_router.post("/candidate/consents")
def candidate_consent(body: PortalConsentIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    c = p.candidate
    if body.purpose == "background_check" and body.granted:
        if not body.signature or body.signature.strip().lower() != c.full_name.lower():
            raise HTTPException(422, "type your full name exactly to sign the background-check authorization")
    compliance.record_consent(s, c, body.purpose, body.granted, "portal", p.actor)
    if body.purpose == "processing" and body.granted:
        for a in s.scalars(select(Application).where(Application.candidate_id == c.id,
                                                     Application.stage.in_(["sourced", "contacted"]))).all():
            pipeline.move(s, a, "interested", p.actor, get_settings())
    if body.purpose == "processing" and not body.granted:
        for a in s.scalars(select(Application).where(Application.candidate_id == c.id,
                                                     Application.stage.notin_(["placed", "rejected", "withdrawn"]))).all():
            if "withdrawn" in pipeline.TRANSITIONS[a.stage]:
                pipeline.move(s, a, "withdrawn", p.actor, get_settings(), note="Candidate withdrew consent")
    return {"ok": True}


class ReviewModeIn(BaseModel):
    application_id: str
    human_only: bool = True
    accommodation: str | None = Field(default=None, max_length=2000)


@portal_router.post("/candidate/review-mode")
def review_mode(body: ReviewModeIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    """The alternative process: no AI-assisted review of this candidate's application. Also takes accommodation requests."""
    a = s.get(Application, body.application_id)
    if a is None or a.candidate_id != p.candidate.id:
        raise HTTPException(404, "application not found")
    if body.human_only:
        a.review_mode = "human_only"
    if body.accommodation:
        a.accommodation_request = body.accommodation
    from recruitops.models import Task

    r = s.get(Requisition, a.requisition_id)
    s.add(Task(tenant_id=a.tenant_id, candidate_id=a.candidate_id, application_id=a.id, kind="alternative_process",
               title=("Human-only review requested" if body.human_only else "Accommodation requested") + f" for {r.title}",
               assignee=r.owner, due_date=date.today() + timedelta(days=3), detail={"accommodation": body.accommodation}))
    audit.record(s, a.tenant_id, p.actor, "application.review_mode", "application", a.id, human_only=body.human_only,
                 accommodation=bool(body.accommodation))
    return {"review_mode": a.review_mode}


@portal_router.post("/candidate/resume", status_code=202)
async def candidate_resume(file: UploadFile = File(...), p: PortalSubject = Depends(candidate_portal),
                           s: Session = Depends(get_session)) -> dict:
    from recruitops.api import store_upload

    return await store_upload(s, p.tenant_id, p.candidate, "resume", file, p.actor)


class SubmissionDecisionIn(BaseModel):
    approve: bool


@portal_router.post("/candidate/submissions/{sub_id}")
def candidate_submission(sub_id: str, body: SubmissionDecisionIn, p: PortalSubject = Depends(candidate_portal),
                         s: Session = Depends(get_session)) -> dict:
    sub = s.get(Submission, sub_id)
    a = s.get(Application, sub.application_id) if sub else None
    if a is None or a.candidate_id != p.candidate.id:
        raise HTTPException(404, "not found")
    if sub.status != "awaiting_candidate":
        raise HTTPException(409, f"already {sub.status}")
    r = s.get(Requisition, a.requisition_id)
    emp = s.get(Employer, sub.employer_id)
    compliance.record_consent(s, p.candidate, f"submission:{r.id}", body.approve, "portal", p.actor,
                              agency=_agency(s, a.tenant_id)["name"], employer=emp.name, role=r.title)
    if not body.approve:
        sub.status = "withdrawn"
        return {"status": sub.status}
    sub.candidate_approved_at, sub.status = utcnow(), "awaiting_recruiter"
    s.add(Approval(tenant_id=a.tenant_id, action="submission.send",
                   summary=f"Send {p.candidate.full_name} to {emp.name} for {r.title} (candidate approved)",
                   payload={"submission_id": sub.id, "on_approve": {"type": "submission.send", "bot": "submission",
                                                                    "payload": {"submission_id": sub.id}}},
                   requested_by="portal", required_role="recruiter", dedupe_key=f"submission:{sub.id}"))
    return {"status": sub.status}


class SubmitWorkIn(BaseModel):
    text: str = Field(min_length=20, max_length=50000)


@portal_router.post("/candidate/assignments/{asg_id}/submit")
def submit_work(asg_id: str, body: SubmitWorkIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    asg = s.get(AssessmentAssignment, asg_id)
    a = s.get(Application, asg.application_id) if asg else None
    if a is None or a.candidate_id != p.candidate.id:
        raise HTTPException(404, "not found")
    if asg.status != "assigned":
        raise HTTPException(409, f"already {asg.status}")
    if utcnow() > asg.due_at:
        raise HTTPException(409, "the deadline has passed; ask your recruiter for an extension")
    asg.submission_text, asg.submitted_at, asg.status = body.text, utcnow(), "submitted"
    q.enqueue(s, tenant_id=a.tenant_id, type="assessment.summarize", bot="assessment", candidate_id=a.candidate_id,
              idempotency_key=f"summarize:{asg.id}", payload={"assignment_id": asg.id})
    return {"status": asg.status}


class AccommodationIn(BaseModel):
    request: str = Field(min_length=5, max_length=2000)


@portal_router.post("/candidate/assignments/{asg_id}/accommodation")
def accommodation(asg_id: str, body: AccommodationIn, p: PortalSubject = Depends(candidate_portal),
                  s: Session = Depends(get_session)) -> dict:
    asg = s.get(AssessmentAssignment, asg_id)
    a = s.get(Application, asg.application_id) if asg else None
    if a is None or a.candidate_id != p.candidate.id:
        raise HTTPException(404, "not found")
    # Extra time is granted at once; anything else goes to a recruiter. Asking never counts against anyone.
    asg.accommodation = body.request
    asg.due_at = max(asg.due_at, utcnow()) + timedelta(days=7)
    from recruitops.models import Task

    s.add(Task(tenant_id=a.tenant_id, candidate_id=a.candidate_id, application_id=a.id, kind="accommodation",
               title="Assessment accommodation requested", due_date=date.today() + timedelta(days=2),
               detail={"assignment_id": asg.id}))
    return {"due_at": asg.due_at}


class BookIn(BaseModel):
    slot: str


@portal_router.post("/candidate/interviews/{itv_id}/book", status_code=202)
def book(itv_id: str, body: BookIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    itv = s.get(Interview, itv_id)
    a = s.get(Application, itv.application_id) if itv else None
    if a is None or a.candidate_id != p.candidate.id:
        raise HTTPException(404, "not found")
    if body.slot not in itv.proposed_slots:
        raise HTTPException(422, "pick one of the offered times")
    job = q.enqueue(s, tenant_id=a.tenant_id, type="interview.book", bot="interview", candidate_id=a.candidate_id,
                    idempotency_key=f"book:{itv.id}:{body.slot}", payload={"interview_id": itv.id, "slot": body.slot})
    return {"job_id": job.id}


class DataRequestIn(BaseModel):
    kind: str = Field(pattern="^(export|correction|deletion|human_review|more_information)$")
    detail: str | None = Field(default=None, max_length=4000)
    application_id: str | None = None


@portal_router.post("/candidate/requests", status_code=201)
def data_request(body: DataRequestIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    if body.application_id:
        a = s.get(Application, body.application_id)
        if a is None or a.candidate_id != p.candidate.id:
            raise HTTPException(404, "application not found")
    r = DataRequest(tenant_id=p.tenant_id, candidate_id=p.candidate.id, kind=body.kind,
                    detail=(f"[application {body.application_id}] " if body.application_id else "") + (body.detail or ""),
                    due_on=date.today() + timedelta(days=30))
    s.add(r)
    s.flush()
    audit.record(s, p.tenant_id, p.actor, "data_request.opened", "data_request", r.id, kind=body.kind)
    return {"id": r.id, "due_on": r.due_on}


@portal_router.get("/candidate/export")
def candidate_export(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> Response:
    data = compliance.export_candidate(s, p.candidate)
    audit.record(s, p.tenant_id, p.actor, "candidate.self_export", "candidate", p.candidate.id)
    return Response(json.dumps(data, default=str, indent=2), media_type="application/json",
                    headers={"Content-Disposition": "attachment; filename=my-data.json"})


class SelfIdIn(BaseModel):
    sex: str | None = Field(default=None, max_length=40)
    race_ethnicity: str | None = Field(default=None, max_length=80)


@portal_router.post("/candidate/self-id")
def self_identify(body: SelfIdIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    """Voluntary. Stored separately, used only for aggregate bias monitoring, never seen by recruiters or models."""
    row = s.scalar(select(DemographicResponse).where(DemographicResponse.candidate_id == p.candidate.id))
    if row is None:
        row = DemographicResponse(tenant_id=p.tenant_id, candidate_id=p.candidate.id)
        s.add(row)
    row.sex, row.race_ethnicity, row.collected_at = body.sex or "decline", body.race_ethnicity or "decline", utcnow()
    return {"ok": True}


# ============================================================================================ employer portal
def _contact_submissions(s: Session, p: PortalSubject):
    return s.scalars(select(Submission).where(Submission.tenant_id == p.tenant_id,
                                              Submission.employer_id == p.contact.employer_id,
                                              Submission.status.in_(["sent", "employer_interview", "offer", "declined"])))


@portal_router.get("/employer/me")
def employer_me(p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> dict:
    emp = s.get(Employer, p.contact.employer_id)
    out = []
    for sub in _contact_submissions(s, p):
        a = s.get(Application, sub.application_id)
        r = s.get(Requisition, a.requisition_id)
        c = s.get(Candidate, a.candidate_id)
        report = s.scalar(select(EvidenceReport).where(EvidenceReport.application_id == a.id)
                          .order_by(EvidenceReport.created_at.desc()).limit(1))
        evidence = []
        if report and report.reviewed_by:  # only evidence a recruiter has reviewed is shared
            crit = {x["id"]: x["text"] for x in r.criteria}
            evidence = [{"requirement": crit.get(i["criterion_id"], ""), "status": i["status"], "quotes": i["quotes"]}
                        for i in report.items]
        out.append({"submission_id": sub.id, "role": r.title, "candidate": c.full_name, "headline": c.headline,
                    "email": c.email, "summary": sub.summary, "status": sub.status, "evidence": evidence,
                    "has_resume": s.scalar(select(Document.id).where(Document.candidate_id == c.id, Document.kind == "resume",
                                                                     Document.scan_status == "clean")) is not None})
    return {"agency": _agency(s, p.tenant_id), "employer": emp.name, "contact": p.contact.name, "submissions": out,
            "can_decide": p.contact.can_decide, **_extras().employer_extras(s, p.tenant_id, emp.id)}


class EmployerDecisionIn(BaseModel):
    decision: str = Field(pattern="^(interview|offer|decline)$")
    note: str = Field(min_length=3, max_length=2000)
    base_salary: float | None = Field(default=None, gt=0)
    start_date: date | None = None


@portal_router.post("/employer/submissions/{sub_id}/decision")
def employer_decision(sub_id: str, body: EmployerDecisionIn, p: PortalSubject = Depends(employer_portal),
                      s: Session = Depends(get_session)) -> dict:
    if not p.contact.can_decide:
        raise HTTPException(403, "this contact can view but not record decisions")
    sub = s.get(Submission, sub_id)
    if sub is None or sub.tenant_id != p.tenant_id or sub.employer_id != p.contact.employer_id:
        raise HTTPException(404, "not found")
    a = s.get(Application, sub.application_id)
    if body.decision == "offer" and not (body.base_salary and body.start_date):
        raise HTTPException(422, "an offer needs the base salary and start date, so the candidate can decide")
    stage = {"interview": "employer_interview", "offer": "offer", "decline": "rejected"}[body.decision]
    try:
        pipeline.move(s, a, stage, p.actor, get_settings(), reason="employer_declined" if stage == "rejected" else None,
                      note=body.note, via_employer=True)
    except pipeline.PipelineError as e:
        raise HTTPException(409, str(e)) from e
    sub.status = {"employer_interview": "employer_interview", "offer": "offer", "rejected": "declined"}[stage]
    sub.employer_feedback = [*sub.employer_feedback, {"by": p.contact.email, "decision": body.decision, "note": body.note,
                                                      "at": utcnow().isoformat()}]
    if body.decision == "offer":
        sub.offer = {"base_salary": body.base_salary, "start_date": body.start_date.isoformat(), "by": p.contact.email,
                     "at": utcnow().isoformat()}
        sub.candidate_decision = sub.candidate_decided_at = None
        r = s.get(Requisition, a.requisition_id)
        q.enqueue(s, tenant_id=a.tenant_id, type="communication.template", bot="communication", candidate_id=a.candidate_id,
                  idempotency_key=f"offer-notice:{sub.id}:{sub.offer['at']}",
                  payload={"candidate_id": a.candidate_id, "template": "offer_received", "with_portal_link": True,
                           "values": {"role": r.title, "employer": s.get(Employer, sub.employer_id).name,
                                      "salary": f"${body.base_salary:,.0f}", "start": body.start_date.strftime("%d %B %Y")},
                           "key": f"offer-notice:{sub.id}"})
    return {"status": sub.status}


@portal_router.get("/employer/submissions/{sub_id}/resume")
def employer_resume(sub_id: str, p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> Response:
    from recruitops import providers

    sub = s.get(Submission, sub_id)
    if sub is None or sub.tenant_id != p.tenant_id or sub.employer_id != p.contact.employer_id or sub.status == "withdrawn":
        raise HTTPException(404, "not found")
    a = s.get(Application, sub.application_id)
    doc = s.scalar(select(Document).where(Document.candidate_id == a.candidate_id, Document.kind == "resume",
                                          Document.scan_status == "clean").order_by(Document.created_at.desc()).limit(1))
    if doc is None:
        raise HTTPException(404, "no résumé")
    audit.record(s, p.tenant_id, p.actor, "resume.downloaded", "document", doc.id)
    return Response(providers.store_for(get_settings()).get(doc.storage_key), media_type=doc.mime_type,
                    headers={"Content-Disposition": f'attachment; filename="{doc.filename}"'})


# ============================================================================================ Stripe webhook
@public_router.post("/webhooks/stripe", include_in_schema=False)
async def stripe_webhook(request: Request, s: Session = Depends(get_session)) -> dict:
    from recruitops.integrations.billing import verify_webhook

    secret = get_settings().stripe_webhook_secret
    payload = await request.body()
    if not secret or not verify_webhook(payload, request.headers.get("Stripe-Signature", ""), secret):
        raise HTTPException(400, "invalid signature")
    event = json.loads(payload)
    if s.get(BillingEvent, event["id"]):
        return {"duplicate": True}
    obj = event.get("data", {}).get("object", {})
    meta = obj.get("metadata") or {}
    tenant_id = meta.get("tenant_id")
    effect = {}
    if event["type"] in ("invoice.paid", "invoice.payment_failed", "invoice.voided") and meta.get("placement_id"):
        pl = s.get(Placement, meta["placement_id"])
        if pl and pl.tenant_id == tenant_id:
            pl.invoice_status = {"invoice.paid": "paid", "invoice.payment_failed": "payment_failed",
                                 "invoice.voided": "void"}[event["type"]]
            effect = {"placement": pl.id, "invoice_status": pl.invoice_status}
    elif event["type"].startswith("customer.subscription.") and meta.get("career_subscription_id"):
        sub = s.get(CareerSubscription, meta["career_subscription_id"])
        if sub and sub.tenant_id == tenant_id:
            sub.stripe_subscription_id = obj.get("id")
            stripe_status = obj.get("status")
            if event["type"].endswith("deleted"):
                sub.status = "canceled"
            elif stripe_status == "trialing" and sub.trial_ends_at:
                sub.status = "trialing"  # a card is on file; the plan starts when the trial ends
            elif stripe_status in ("active", "trialing"):
                sub.status = "active"
            elif stripe_status:
                sub.status = stripe_status
            sub.cancel_at_period_end = bool(obj.get("cancel_at_period_end"))
            if obj.get("current_period_end"):
                from datetime import UTC, datetime

                sub.current_period_end = datetime.fromtimestamp(int(obj["current_period_end"]), UTC).replace(tzinfo=None)
            effect = {"career_subscription": sub.id, "status": sub.status}
    elif event["type"].startswith("customer.subscription.") and meta.get("addon") in plans.ADDONS and tenant_id:
        t = s.get(Tenant, tenant_id)
        if t:
            on = not event["type"].endswith("deleted") and obj.get("status") in ("active", "trialing")
            t.addons = sorted((set(t.addons or []) | {meta["addon"]}) if on else (set(t.addons or []) - {meta["addon"]}))
            effect = {"tenant": t.id, "addon": meta["addon"], "active": on}
    elif event["type"].startswith("customer.subscription.") and tenant_id:
        t = s.get(Tenant, tenant_id)
        if t:
            t.stripe_subscription_id = obj.get("id")
            t.subscription_status = "canceled" if event["type"].endswith("deleted") else obj.get("status", t.subscription_status)
            if meta.get("plan") in plans.PACKAGES or meta.get("plan") in plans.ALIASES:
                t.plan = plans.canonical(meta["plan"])
            from recruitops.saas import refresh_sandbox

            refresh_sandbox(t)
            effect = {"tenant": t.id, "status": t.subscription_status, "plan": t.plan}
    s.add(BillingEvent(id=event["id"], tenant_id=tenant_id if tenant_id and s.get(Tenant, tenant_id) else None,
                       type=event["type"], detail=effect))
    if tenant_id and effect and s.get(Tenant, tenant_id):
        audit.record(s, tenant_id, "stripe", f"billing.{event['type']}", None, None, **effect)
    return {"ok": True}
