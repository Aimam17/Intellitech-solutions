"""Portal additions from the workflow overview.

Candidate: preferences, interview rescheduling, accepting or declining an offer, retention and satisfaction
check-ins, and CareerAI (a separate, optional subscription). Employer: submitting jobs, offer terms and
satisfaction check-ins.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from recruitops import audit, plans
from recruitops import queue as q
from recruitops.api_ext import PreferencesIn, set_preferences
from recruitops.auth import PortalSubject, candidate_portal, employer_portal
from recruitops.config import get_settings
from recruitops.db import get_session
from recruitops.models import (
    Application,
    CareerSubscription,
    Document,
    Employer,
    FollowUp,
    Interview,
    Placement,
    Requisition,
    SatisfactionResponse,
    Submission,
    Tenant,
    utcnow,
)

router = APIRouter(prefix="/portal/api")


def _own_application(s: Session, p: PortalSubject, application_id: str) -> Application:
    a = s.get(Application, application_id)
    if a is None or a.candidate_id != p.candidate.id:
        raise HTTPException(404, "not found")
    return a


# ============================================================================================ candidate
@router.put("/candidate/preferences")
def candidate_preferences(body: PreferencesIn, p: PortalSubject = Depends(candidate_portal),
                          s: Session = Depends(get_session)) -> dict:
    return set_preferences(s, p.candidate, body, p.actor)


@router.post("/candidate/interviews/{itv_id}/reschedule", status_code=202)
def reschedule(itv_id: str, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    itv = s.get(Interview, itv_id)
    if itv is None:
        raise HTTPException(404, "not found")
    a = _own_application(s, p, itv.application_id)
    if itv.status not in ("proposed", "scheduled"):
        raise HTTPException(409, "this interview cannot be rescheduled")
    if itv.reschedule_count >= get_settings().interview_max_reschedules:
        from recruitops.models import Task

        s.add(Task(tenant_id=a.tenant_id, candidate_id=a.candidate_id, application_id=a.id, kind="interview_reschedule",
                   title="Candidate asked to reschedule again: arrange a time with them directly",
                   detail={"interview_id": itv.id}))
        return {"handed_to_coordinator": True}
    job = q.enqueue(s, tenant_id=a.tenant_id, type="interview.reschedule", bot="interview", candidate_id=a.candidate_id,
                    idempotency_key=f"reschedule:{itv.id}:{itv.reschedule_count}",
                    payload={"interview_id": itv.id, "by": "candidate"})
    return {"job_id": job.id}


class OfferDecisionIn(BaseModel):
    accept: bool
    note: str | None = Field(default=None, max_length=1000)


@router.post("/candidate/offers/{sub_id}")
def offer_decision(sub_id: str, body: OfferDecisionIn, p: PortalSubject = Depends(candidate_portal),
                   s: Session = Depends(get_session)) -> dict:
    """Lifecycle step 10: only the candidate accepts or declines the employer's offer."""
    sub = s.get(Submission, sub_id)
    if sub is None:
        raise HTTPException(404, "not found")
    a = _own_application(s, p, sub.application_id)
    if sub.status != "offer" or not sub.offer:
        raise HTTPException(409, "there is no open offer")
    if sub.candidate_decision:
        raise HTTPException(409, f"you already {sub.candidate_decision} this offer; contact your recruiter to change it")
    sub.candidate_decision, sub.candidate_decided_at = ("accepted" if body.accept else "declined"), utcnow()
    from recruitops.models import Task

    req = s.get(Requisition, a.requisition_id)
    s.add(Task(tenant_id=a.tenant_id, candidate_id=a.candidate_id, application_id=a.id, kind="offer_response",
               title=f"Candidate {sub.candidate_decision} the offer for {req.title}"
                     + (": record the placement" if body.accept else ": withdraw the application"),
               assignee=req.owner, detail={"submission_id": sub.id, "note": body.note}))
    audit.record(s, a.tenant_id, p.actor, "offer.candidate_decision", "submission", sub.id, decision=sub.candidate_decision)
    return {"candidate_decision": sub.candidate_decision}


class FeedbackIn(BaseModel):
    placement_id: str
    score: int = Field(ge=1, le=5)
    still_employed: bool | None = None
    comment: str | None = Field(default=None, max_length=2000)


def _record_feedback(s: Session, pl: Placement, respondent: str, body: FeedbackIn, actor: str) -> dict:
    fu = s.scalar(select(FollowUp).where(FollowUp.placement_id == pl.id).order_by(FollowUp.due_on.desc()).limit(1))
    milestone = fu.milestone if fu else "ad_hoc"
    try:
        with s.begin_nested():
            s.add(SatisfactionResponse(tenant_id=pl.tenant_id, placement_id=pl.id, respondent=respondent,
                                       milestone=milestone, score=body.score, still_employed=body.still_employed,
                                       comment=body.comment))
    except IntegrityError as e:
        raise HTTPException(409, "thanks, we already have your answer for this check-in") from e
    if body.still_employed is False:
        from recruitops.models import Task

        s.add(Task(tenant_id=pl.tenant_id, application_id=pl.application_id, kind="retention_risk",
                   title=f"{respondent.title()} reports the hire is no longer in role: check the guarantee",
                   assignee=pl.recruiter, detail={"placement_id": pl.id}))
    audit.record(s, pl.tenant_id, actor, "satisfaction.recorded", "placement", pl.id, respondent=respondent,
                 milestone=milestone, score=body.score)
    return {"milestone": milestone}


@router.post("/candidate/feedback", status_code=201)
def candidate_feedback(body: FeedbackIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    pl = s.get(Placement, body.placement_id)
    if pl is None:
        raise HTTPException(404, "not found")
    _own_application(s, p, pl.application_id)
    return _record_feedback(s, pl, "candidate", body, p.actor)


# ---------------------------------------------------------------------------------------------- CareerAI
def _career_enabled(s: Session, tenant_id: str) -> bool:
    t = s.get(Tenant, tenant_id)
    return get_settings().careerai_enabled and bool((t.settings or {}).get("careerai_enabled"))


@router.get("/candidate/career")
def career(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    sub = s.scalar(select(CareerSubscription).where(CareerSubscription.candidate_id == p.candidate.id))
    return {"enabled": _career_enabled(s, p.tenant_id), "tiers": plans.PRODUCTS["careerai"]["tiers"],
            "note": "CareerAI is optional and separate from your applications: recruiters cannot see whether you "
                    "subscribe, and it never affects how your applications are handled.",
            "subscription": {"tier": sub.tier, "status": sub.status, "feedback": sub.feedback} if sub else None}


class CareerCheckoutIn(BaseModel):
    tier: str = Field(pattern="^(basic|plus|pro)$")


@router.post("/candidate/career/checkout")
def career_checkout(body: CareerCheckoutIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    import json
    import os

    from recruitops import providers

    if not _career_enabled(s, p.tenant_id):
        raise HTTPException(404, "not available")
    c = p.candidate
    sub = s.scalar(select(CareerSubscription).where(CareerSubscription.candidate_id == c.id))
    if sub and sub.status == "active":
        raise HTTPException(409, "you already subscribe")
    if sub is None:
        sub = CareerSubscription(tenant_id=c.tenant_id, candidate_id=c.id, tier=body.tier)
        s.add(sub)
    sub.tier, sub.status = body.tier, "pending"
    s.flush()
    settings = get_settings()
    prices = json.loads(os.environ.get("RECRUITOPS_STRIPE_PRICES", "{}"))
    key = f"careerai_{body.tier}"
    if key not in prices and settings.billing_provider == "stripe":
        raise HTTPException(503, "CareerAI pricing is not configured")
    billing = providers.billing_for(settings)
    sub.stripe_customer_id = billing.ensure_customer(c.full_name, c.email, {"career_subscription_id": sub.id},
                                                     sub.stripe_customer_id)
    base = settings.public_base_url.rstrip("/")
    url = billing.subscription_checkout(sub.stripe_customer_id, prices.get(key, f"price_{key}"),
                                        f"{base}/portal/candidate?career=ok", f"{base}/portal/candidate?career=cancelled",
                                        {"tenant_id": c.tenant_id, "career_subscription_id": sub.id, "tier": body.tier})
    return {"checkout_url": url}


@router.post("/candidate/career/resume-feedback", status_code=202)
def career_resume_feedback(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    sub = s.scalar(select(CareerSubscription).where(CareerSubscription.candidate_id == p.candidate.id))
    if sub is None or sub.status != "active" or not _career_enabled(s, p.tenant_id):
        raise HTTPException(402, "résumé feedback is part of a CareerAI subscription")
    month = date.today().strftime("%Y-%m")
    limit = {"basic": 2, "plus": 10, "pro": 50}[sub.tier]
    if sum(1 for f in sub.feedback or [] if f["at"].startswith(month)) >= limit:
        raise HTTPException(429, f"your {sub.tier} plan includes {limit} reviews a month")
    doc_id = s.scalar(select(Document.id).where(Document.candidate_id == p.candidate.id, Document.kind == "resume",
                                                Document.scan_status == "clean").order_by(Document.created_at.desc()).limit(1))
    if doc_id is None:
        raise HTTPException(409, "upload a résumé first")
    job = q.enqueue(s, tenant_id=p.tenant_id, type="careerai.resume_feedback", bot="communication",
                    idempotency_key=f"career-feedback:{sub.id}:{doc_id}:{len(sub.feedback or [])}",
                    payload={"subscription_id": sub.id})
    return {"job_id": job.id}


@router.get("/candidate/career/jobs")
def career_jobs(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> list[dict]:
    """Open roles that fit the candidate's stated preferences. Public job information only, the same list anyone
    sees on the agency's job page, so subscribers get no access others lack."""
    prefs = p.candidate.preferences or {}
    roles = [r.lower() for r in prefs.get("roles", [])]
    modes = set(prefs.get("work_modes", []))
    out = []
    for r in s.scalars(select(Requisition).where(Requisition.tenant_id == p.tenant_id, Requisition.status == "open")):
        if roles and not any(word in r.title.lower() for role in roles for word in role.split()):
            continue
        if modes and r.work_mode not in modes:
            continue
        out.append({"id": r.id, "title": r.title, "location": r.location, "work_mode": r.work_mode})
    return out[:50]


# ============================================================================================ employer
class EmployerJobIn(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    description: str = Field(min_length=50, max_length=20000)
    location: str | None = Field(default=None, max_length=200)
    work_mode: str = Field(default="hybrid", pattern="^(remote|hybrid|onsite)$")
    salary_min: Decimal | None = Field(default=None, ge=0)
    salary_max: Decimal | None = Field(default=None, ge=0)


@router.post("/employer/requisitions", status_code=201)
def employer_submit_job(body: EmployerJobIn, p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> dict:
    """Lifecycle step 3 from the employer's side: the job arrives as a draft. The qualification agent drafts
    job-related criteria and a recruiter approves them before anyone is evaluated."""
    emp = s.get(Employer, p.contact.employer_id)
    if emp.agreement_status != "approved":
        raise HTTPException(409, "your recruitment agreement is not in place yet; please contact the agency")
    if body.salary_min and body.salary_max and body.salary_min > body.salary_max:
        raise HTTPException(422, "salary_min is above salary_max")
    r = Requisition(tenant_id=p.tenant_id, employer_id=emp.id, title=body.title, description=body.description,
                    location=body.location, work_mode=body.work_mode, salary_min=body.salary_min,
                    salary_max=body.salary_max, source="employer_portal", submitted_by_contact_id=p.contact.id)
    s.add(r)
    s.flush()
    q.enqueue(s, tenant_id=p.tenant_id, type="requisition.draft_criteria", bot="qualification",
              idempotency_key=f"criteria:{r.id}:1", payload={"requisition_id": r.id})
    audit.record(s, p.tenant_id, p.actor, "requisition.submitted_by_employer", "requisition", r.id)
    return {"id": r.id, "status": r.status}


@router.get("/employer/requisitions")
def employer_jobs(p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> list[dict]:
    rows = s.scalars(select(Requisition).where(Requisition.tenant_id == p.tenant_id,
                                               Requisition.employer_id == p.contact.employer_id)
                     .order_by(Requisition.created_at.desc()).limit(100))
    return [{"id": r.id, "title": r.title, "status": r.status, "location": r.location, "created_at": r.created_at}
            for r in rows]


@router.post("/employer/feedback", status_code=201)
def employer_feedback(body: FeedbackIn, p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> dict:
    pl = s.get(Placement, body.placement_id)
    if pl is None or pl.tenant_id != p.tenant_id or pl.employer_id != p.contact.employer_id:
        raise HTTPException(404, "not found")
    return _record_feedback(s, pl, "employer", body, p.actor)


def candidate_extras(s: Session, candidate_id: str) -> dict:
    """Extra fields for /candidate/me: offers awaiting an answer and placements with an open check-in."""
    feedback_due = []
    for pl in s.scalars(select(Placement).join(Application, Application.id == Placement.application_id)
                        .where(Application.candidate_id == candidate_id)):
        fu = s.scalar(select(FollowUp).where(FollowUp.placement_id == pl.id).order_by(FollowUp.due_on.desc()).limit(1))
        if fu and not s.scalar(select(SatisfactionResponse.id).where(SatisfactionResponse.placement_id == pl.id,
                                                                     SatisfactionResponse.respondent == "candidate",
                                                                     SatisfactionResponse.milestone == fu.milestone)):
            req = s.get(Requisition, s.get(Application, pl.application_id).requisition_id)
            feedback_due.append({"placement_id": pl.id, "role": req.title, "milestone": fu.milestone})
    return {"feedback_due": feedback_due}


def employer_extras(s: Session, tenant_id: str, employer_id: str) -> dict:
    emp = s.get(Employer, employer_id)
    feedback_due = []
    for pl in s.scalars(select(Placement).where(Placement.tenant_id == tenant_id, Placement.employer_id == employer_id)):
        fu = s.scalar(select(FollowUp).where(FollowUp.placement_id == pl.id).order_by(FollowUp.due_on.desc()).limit(1))
        if fu and not s.scalar(select(SatisfactionResponse.id).where(SatisfactionResponse.placement_id == pl.id,
                                                                     SatisfactionResponse.respondent == "employer",
                                                                     SatisfactionResponse.milestone == fu.milestone)):
            req = s.get(Requisition, s.get(Application, pl.application_id).requisition_id)
            feedback_due.append({"placement_id": pl.id, "role": req.title, "milestone": fu.milestone})
    return {"agreement_in_place": emp.agreement_status == "approved", "feedback_due": feedback_due}
