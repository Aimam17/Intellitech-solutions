"""The candidate plan (build plan phase 3): a free account for every candidate, a 30-day trial of the paid career
tools, then one low-cost monthly plan.

* Free, always: profile, résumé, applications and their status, interview availability, consent controls, data
  export and deletion, correcting a candidate brief.
* Trial, then paid: AI résumé feedback, job matches from the candidate's own preferences, interview practice for a
  role they applied to, and salary and skills guidance from the agency's published roles.

Rules:

* **Paying never affects whether or how a candidate is considered.** Recruiters and agents cannot see who pays;
  matching, submissions and briefs ignore it. Interview practice uses only the public job description, never the
  agency's interview guide, so subscribers learn nothing other candidates cannot see.
* No card at the start. Reminders on day 23 and day 28 carry the price and a cancel link. On day 31 the account
  drops to Free unless the candidate added a card; then the plan renews monthly until cancelled.
* One trial per email address per agency, remembered as a hash so it survives account deletion.
* Charging candidates waits for counsel: with a live Stripe key, checkout refuses until
  ``RECRUITOPS_CAREERAI_COUNSEL_SIGNED_OFF`` is true. Employment-agency laws can restrict fees charged to job seekers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import statistics
from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from recruitops import audit
from recruitops import queue as q
from recruitops.auth import PortalSubject, candidate_portal
from recruitops.config import get_settings
from recruitops.db import get_session
from recruitops.models import (
    Application,
    Candidate,
    CareerSubscription,
    CareerTrialClaim,
    Document,
    Requisition,
    Tenant,
    utcnow,
)

TRIAL_DAYS = 30
PRICE_USD = "9.99"  # proposed test price, not confirmed
PRICE_KEY = "careerai_monthly"
REMINDER_DAYS = (23, 28)
FEEDBACK_PER_MONTH = 5
PAID_TOOLS = ("resume_feedback", "job_matches", "interview_practice", "salary_guide")
router = APIRouter(prefix="/portal/api/candidate/career", tags=["candidate plan"])


def career_enabled(s: Session, tenant_id: str) -> bool:
    t = s.get(Tenant, tenant_id)
    return bool(get_settings().careerai_enabled and t is not None and (t.settings or {}).get("careerai_enabled"))


def _cand(p: PortalSubject) -> Candidate:
    if p.candidate is None:
        raise HTTPException(404, "not found")
    return p.candidate


def _sub(s: Session, c: Candidate) -> CareerSubscription | None:
    return s.scalar(select(CareerSubscription).where(CareerSubscription.candidate_id == c.id))


def has_access(sub: CareerSubscription | None, now: datetime | None = None) -> bool:
    if sub is None:
        return False
    now = now or utcnow()
    if sub.status == "trialing":
        return sub.trial_ends_at is not None and sub.trial_ends_at > now
    return sub.status == "active"


def email_hash(tenant_id: str, email: str) -> str:
    return hashlib.sha256(f"{tenant_id}:{email.strip().lower()}".encode()).hexdigest()


def _require_tools(s: Session, p: PortalSubject) -> CareerSubscription:
    if not career_enabled(s, p.tenant_id):
        raise HTTPException(404, "not available")
    sub = _sub(s, _cand(p))
    if not has_access(sub):
        raise HTTPException(402, "this is part of the career plan: start your free 30-day trial to use it")
    assert sub is not None
    return sub


def _view(sub: CareerSubscription | None, trial_available: bool) -> dict:
    now = utcnow()
    days_left = max(0, (sub.trial_ends_at - now).days + 1) if sub and sub.status == "trialing" and sub.trial_ends_at else None
    return {"plan": {"price_usd": PRICE_USD, "interval": "month", "trial_days": TRIAL_DAYS,
                     "note": "Proposed test price, not confirmed."},
            "free_forever": ["profile", "resume", "applications", "interview availability", "consent controls",
                             "data export and deletion", "correct a candidate brief"],
            "paid_tools": list(PAID_TOOLS), "trial_available": trial_available,
            "access": has_access(sub),
            "subscription": None if sub is None else {
                "status": sub.status, "trial_ends_at": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
                "days_left_in_trial": days_left, "card_on_file": bool(sub.stripe_subscription_id),
                "renews": bool(sub.stripe_subscription_id) and not sub.cancel_at_period_end and sub.status in ("trialing", "active"),
                "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
                "feedback": sub.feedback or []},
            "promise": "Paying never affects whether or how you are considered for a job. Recruiters cannot see "
                       "whether you subscribe."}


@router.get("")
def career(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    c = _cand(p)
    enabled = career_enabled(s, p.tenant_id)
    sub = _sub(s, c)
    claimed = s.scalar(select(CareerTrialClaim.id).where(CareerTrialClaim.tenant_id == c.tenant_id,
                                                         CareerTrialClaim.email_hash == email_hash(c.tenant_id, c.email)))
    return {"enabled": enabled, **_view(sub, enabled and sub is None and claimed is None)}


@router.post("/trial", status_code=201)
def start_trial(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    """Opening the emailed portal link verified the address; starting needs no card."""
    if not career_enabled(s, p.tenant_id):
        raise HTTPException(404, "not available")
    c = _cand(p)
    if _sub(s, c) is not None:
        raise HTTPException(409, "you have already used your free trial")
    try:
        with s.begin_nested():
            s.add(CareerTrialClaim(tenant_id=c.tenant_id, email_hash=email_hash(c.tenant_id, c.email)))
    except IntegrityError:
        raise HTTPException(409, "you have already used your free trial") from None
    now = utcnow()
    sub = CareerSubscription(tenant_id=c.tenant_id, candidate_id=c.id, tier="monthly", status="trialing",
                             trial_started_at=now, trial_ends_at=now + timedelta(days=TRIAL_DAYS), reminders=[])
    s.add(sub)
    s.flush()
    audit.record(s, c.tenant_id, p.actor, "careerai.trial_started", "career_subscription", sub.id)
    return _view(sub, False)


class CheckoutIn(BaseModel):
    tier: str | None = Field(default=None, max_length=20)  # accepted for older clients; there is one plan


def _counsel_gate() -> None:
    settings = get_settings()
    live = settings.billing_provider == "stripe" and (settings.stripe_api_key or "").startswith(("sk_live", "rk_live"))
    if live and not settings.careerai_counsel_signed_off:
        raise HTTPException(503, "charging candidates is waiting for counsel's sign-off; the free trial still works")


@router.post("/checkout")
def checkout(body: CheckoutIn | None = None, p: PortalSubject = Depends(candidate_portal),
             s: Session = Depends(get_session)) -> dict:
    """Add a card. During the trial the plan starts when the trial ends; nothing is charged before then."""
    from recruitops import providers

    if not career_enabled(s, p.tenant_id):
        raise HTTPException(404, "not available")
    _counsel_gate()
    c = _cand(p)
    sub = _sub(s, c)
    if sub is not None and sub.stripe_subscription_id and sub.status in ("trialing", "active") and not sub.cancel_at_period_end:
        raise HTTPException(409, "your plan is already set up")
    if sub is None:
        sub = CareerSubscription(tenant_id=c.tenant_id, candidate_id=c.id, tier="monthly", status="pending", reminders=[])
        s.add(sub)
        s.flush()
    settings = get_settings()
    prices = json.loads(os.environ.get("RECRUITOPS_STRIPE_PRICES", "{}"))
    if PRICE_KEY not in prices and settings.billing_provider == "stripe":
        raise HTTPException(503, "the career plan's price is not configured")
    billing = providers.billing_for(settings)
    sub.stripe_customer_id = billing.ensure_customer(c.full_name, c.email, {"career_subscription_id": sub.id},
                                                     sub.stripe_customer_id)
    trial_end = int(sub.trial_ends_at.timestamp()) if sub.status == "trialing" and sub.trial_ends_at else None
    base = settings.public_base_url.rstrip("/")
    url = billing.subscription_checkout(sub.stripe_customer_id, prices.get(PRICE_KEY, f"price_{PRICE_KEY}"),
                                        f"{base}/portal/candidate?career=ok", f"{base}/portal/candidate?career=cancelled",
                                        {"tenant_id": c.tenant_id, "career_subscription_id": sub.id}, trial_end=trial_end)
    audit.record(s, c.tenant_id, p.actor, "careerai.checkout_started", "career_subscription", sub.id,
                 during_trial=trial_end is not None)
    return {"checkout_url": url, "first_charge": "when your trial ends" if trial_end else "today"}


@router.post("/cancel")
def cancel(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    """One click. A paid month runs to its end; a trial without a card ends now. The free account stays."""
    from recruitops import providers

    c = _cand(p)
    sub = _sub(s, c)
    if sub is None or sub.status not in ("trialing", "active", "pending"):
        raise HTTPException(409, "there is nothing to cancel")
    if sub.stripe_subscription_id:
        out = providers.billing_for(get_settings()).cancel_subscription(sub.stripe_subscription_id, at_period_end=True)
        sub.cancel_at_period_end = True
        if out.get("current_period_end"):
            sub.current_period_end = datetime.fromtimestamp(int(out["current_period_end"]), UTC).replace(tzinfo=None)
        effective = "at the end of the current period"
    else:
        sub.status = "free"
        effective = "now"
    audit.record(s, c.tenant_id, p.actor, "careerai.cancelled", "career_subscription", sub.id, effective=effective)
    return {"cancelled": True, "effective": effective, **_view(sub, False)}


# ============================================================================================ paid tools
@router.post("/resume-feedback", status_code=202)
def resume_feedback(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    sub = _require_tools(s, p)
    month = date.today().strftime("%Y-%m")
    if sum(1 for f in sub.feedback or [] if f.get("kind", "resume") == "resume" and f["at"].startswith(month)) >= FEEDBACK_PER_MONTH:
        raise HTTPException(429, f"the plan includes {FEEDBACK_PER_MONTH} résumé reviews a month")
    doc_id = s.scalar(select(Document.id).where(Document.candidate_id == sub.candidate_id, Document.kind == "resume",
                                                Document.scan_status == "clean").order_by(Document.created_at.desc()).limit(1))
    if doc_id is None:
        raise HTTPException(409, "upload a résumé or build one first")
    job = q.enqueue(s, tenant_id=p.tenant_id, type="careerai.resume_feedback", bot="communication",
                    idempotency_key=f"career-feedback:{sub.id}:{doc_id}:{len(sub.feedback or [])}",
                    payload={"subscription_id": sub.id})
    return {"job_id": job.id}


@router.get("/jobs")
def job_matches(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> list[dict]:
    """Open roles that fit the candidate's own preferences: the same public list anyone sees on the job page."""
    _require_tools(s, p)
    prefs = _cand(p).preferences or {}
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


class PracticeIn(BaseModel):
    application_id: str = Field(min_length=8, max_length=32)


@router.post("/interview-practice")
def interview_practice(body: PracticeIn, p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    """Practice prompts for a role the candidate applied to, built from the public job description only."""
    sub = _require_tools(s, p)
    a = s.get(Application, body.application_id)
    if a is None or a.candidate_id != sub.candidate_id:
        raise HTTPException(404, "not found")
    r = s.get(Requisition, a.requisition_id)
    if r is None:
        raise HTTPException(404, "not found")
    skills = [m.group(1).strip() for m in re.finditer(r"Required:\s*([^.\n]+)", r.description or "")][:8]
    prompts = [f"Describe a specific project where you used {x}. What was the goal, what did you do yourself, and "
               "what changed because of it?" for x in skills]
    prompts += ["Tell me about a time something you built failed in production. How did you find out and what did you change?",
                f"Why does this {r.title} role interest you, and what would you want to learn in your first 90 days?"]
    tips = ["Use real examples with numbers you can stand behind.", "Say what you did, not only what the team did.",
            "It is fine to say you have not used something yet and how you would learn it."]
    entry = {"kind": "interview_practice", "at": utcnow().isoformat(), "role": r.title, "prompts": prompts, "tips": tips}
    sub.feedback = [*(sub.feedback or [])[-19:], entry]
    return entry


@router.get("/salary-guide")
def salary_guide(p: PortalSubject = Depends(candidate_portal), s: Session = Depends(get_session)) -> dict:
    """Ranges from this agency's published open roles that match the candidate's preferences. Not a market survey."""
    _require_tools(s, p)
    roles = [r.lower() for r in (_cand(p).preferences or {}).get("roles", [])]
    rows = [r for r in s.scalars(select(Requisition).where(Requisition.tenant_id == p.tenant_id, Requisition.status == "open",
                                                            Requisition.salary_min.is_not(None), Requisition.salary_max.is_not(None)))
            if not roles or any(word in r.title.lower() for role in roles for word in role.split())]
    if not rows:
        return {"roles": 0, "note": "No published roles with salary ranges match your preferences yet."}
    lows = [float(r.salary_min or 0) for r in rows]
    highs = [float(r.salary_max or 0) for r in rows]
    skills: dict[str, int] = {}
    for r in rows:
        for m in re.finditer(r"Required:\s*([^.\n]+)", r.description or ""):
            k = m.group(1).strip()[:60]
            skills[k] = skills.get(k, 0) + 1
    return {"roles": len(rows), "base_salary_usd": {"lowest": min(lows), "median_low": statistics.median(lows),
                                                    "median_high": statistics.median(highs), "highest": max(highs)},
            "most_requested_skills": [k for k, _ in sorted(skills.items(), key=lambda kv: -kv[1])[:8]],
            "source": "this agency's published open roles", "note": "A small sample; not a market survey."}


# ============================================================================================ daily sweep
def sweep(s: Session, tenant_id: str, now: datetime | None = None) -> list[dict]:
    """Reminders on day 23 and day 28; at the end of the trial, drop to Free unless a card is on file."""
    now = now or utcnow()
    actions: list[dict] = []
    for sub in s.scalars(select(CareerSubscription).where(CareerSubscription.tenant_id == tenant_id,
                                                          CareerSubscription.status == "trialing")):
        if sub.trial_ends_at is None or sub.trial_started_at is None:
            continue
        if sub.trial_ends_at <= now:
            if sub.stripe_subscription_id and not sub.cancel_at_period_end:
                sub.status = "active"  # Stripe charges at trial end; its webhook confirms the payment
            else:
                sub.status = "free"
            actions.append({"subscription": sub.id, "trial": "ended", "status": sub.status})
            audit.record(s, tenant_id, "agent:communication", "careerai.trial_ended", "career_subscription", sub.id,
                         status=sub.status)
            continue
        day = (now - sub.trial_started_at).days + 1
        for d in REMINDER_DAYS:
            if day >= d and d not in (sub.reminders or []):
                sub.reminders = [*(sub.reminders or []), d]
                actions.append({"subscription": sub.id, "remind": d})
                break
    return actions
