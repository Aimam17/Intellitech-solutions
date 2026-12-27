"""Staff API for the workflow overview's orchestration, lifecycle, commercial, finance and compliance features.

Included by api.py (same /tenants/{tenant_id} prefix and the same role checks):

* agents and the live command center (WebSocket)       * employer agreements (fees and terms, owner approval)
* candidate preferences, duplicates and merges          * interview rescheduling, offer acceptance on the record
* placements' follow-ups                                * expenses, finance report, per-use charges
* access reviews and the compliance overview            * platform: commercial settings and revenue
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from recruitops import audit, candidates, finance, plans, policy, telemetry, workforce
from recruitops.agents.discovery import SIGNALS
from recruitops.api import COORD, LEAD, OWNER, RECRUITER, VIEWER, enqueue, owned, row_dict, tenant
from recruitops.auth import Principal, check_role, membership, platform_admin, principal_from_request, rank, role_in
from recruitops.config import get_settings
from recruitops.db import get_session, session_scope
from recruitops.models import (
    AccessReview,
    AgentControl,
    Application,
    Approval,
    ApprovalStatus,
    AuditEvent,
    Candidate,
    Consent,
    DataRequest,
    Employer,
    Expense,
    FollowUp,
    Interview,
    Job,
    JobStatus,
    LlmUsage,
    Membership,
    NoticeRecord,
    Placement,
    SatisfactionResponse,
    Submission,
    UsageRecord,
    utcnow,
)

router = APIRouter(prefix="/tenants/{tenant_id}")
platform = APIRouter(prefix="/platform")
ops = APIRouter()


# ============================================================================================ agents
def agent_status(s: Session, tenant_id: str) -> list[dict]:
    since = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    counts: dict[str, dict[str, int]] = {a: {} for a in workforce.AGENTS}
    for agent, status, n in s.execute(select(Job.bot, Job.status, func.count()).where(Job.tenant_id == tenant_id)
                                      .group_by(Job.bot, Job.status)):
        counts.setdefault(agent, {})[getattr(status, "value", status)] = n
    spend = dict(s.execute(select(LlmUsage.bot, func.sum(LlmUsage.cost_usd)).where(
        LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= since).group_by(LlmUsage.bot)).all())
    last = dict(s.execute(select(Job.bot, func.max(Job.updated_at)).where(
        Job.tenant_id == tenant_id, Job.status == JobStatus.succeeded).group_by(Job.bot)).all())
    controls = {c.agent: c for c in s.scalars(select(AgentControl).where(AgentControl.tenant_id == tenant_id))}
    out = []
    for name, a in workforce.AGENTS.items():
        c = controls.get(name)
        n = counts.get(name, {})
        state = "paused" if c and c.paused else "attention" if n.get("dead") else \
            "working" if n.get("running") else "queued" if n.get("pending") or n.get("failed") else "idle"
        out.append({"agent": name, "title": a.title, "responsibilities": a.responsibilities,
                    "depends_on": list(a.depends_on), "state": state, "paused": bool(c and c.paused),
                    "pause_reason": c.reason if c and c.paused else None,
                    "monthly_budget_usd": str(c.monthly_budget_usd) if c and c.monthly_budget_usd is not None else None,
                    "spend_this_month_usd": str(Decimal(str(spend.get(name, 0))).quantize(Decimal("0.01"))),
                    "jobs": n, "last_success_at": last.get(name)})
    return out


@router.get("/agents")
def list_agents(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    return agent_status(s, tenant_id)


class AgentControlIn(BaseModel):
    paused: bool | None = None
    monthly_budget_usd: Decimal | None = Field(default=None, ge=0, le=100000)
    clear_budget: bool = False
    reason: str | None = Field(default=None, max_length=300)


@router.put("/agents/{agent}")
def control_agent(tenant_id: str, agent: str, body: AgentControlIn, p: Principal = Depends(OWNER),
                  s: Session = Depends(get_session)) -> dict:
    if agent not in workforce.AGENTS:
        raise HTTPException(404, "unknown agent")
    if body.paused and not (body.reason and body.reason.strip()):
        raise HTTPException(422, "say why the agent is paused (shown to the team)")
    c = s.scalar(select(AgentControl).where(AgentControl.tenant_id == tenant_id, AgentControl.agent == agent))
    if c is None:
        c = AgentControl(tenant_id=tenant_id, agent=agent, updated_by=p.email)
        s.add(c)
    if body.paused is not None:
        c.paused, c.reason = body.paused, (body.reason if body.paused else None)
    if body.clear_budget:
        c.monthly_budget_usd = None
    elif body.monthly_budget_usd is not None:
        c.monthly_budget_usd = body.monthly_budget_usd
    c.updated_by = p.email
    s.flush()
    audit.record(s, tenant_id, p.actor, "agent.control", "agent", agent, paused=c.paused,
                 monthly_budget_usd=str(c.monthly_budget_usd) if c.monthly_budget_usd is not None else None, reason=c.reason)
    return {"agent": agent, "paused": c.paused, "monthly_budget_usd": c.monthly_budget_usd}


def command_center_snapshot(s: Session, tenant_id: str) -> dict:
    """What the live command center shows. Agent states, queue counts, approvals and recent activity as actions
    and ids only: no candidate names, emails or document text (redacted telemetry)."""
    events = s.scalars(select(AuditEvent).where(AuditEvent.tenant_id == tenant_id).order_by(AuditEvent.id.desc()).limit(25))
    return {"at": utcnow().isoformat(), "agents": agent_status(s, tenant_id),
            "edges": [{"from": d, "to": a.name} for a in workforce.AGENTS.values() for d in a.depends_on],
            "pending_approvals": s.scalar(select(func.count(Approval.id)).where(
                Approval.tenant_id == tenant_id, Approval.status == ApprovalStatus.pending)) or 0,
            "activity": [{"at": e.created_at.isoformat(), "actor": e.actor.split(":", 1)[0] if "@" in e.actor else e.actor,
                          "action": e.action, "entity": e.entity_type} for e in events]}


@router.get("/command-center")
def command_center(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    return command_center_snapshot(s, tenant_id)


@ops.websocket("/tenants/{tenant_id}/ws/command-center")
async def command_center_ws(websocket: WebSocket, tenant_id: str) -> None:
    """Live status every few seconds. Same sign-in as the API (the load balancer's OIDC header, or the development
    header) and at least the viewer role; controls go through PUT /agents/{agent} (owner)."""
    settings = get_settings()
    try:
        principal = principal_from_request(websocket, settings)  # type: ignore[arg-type]  # headers only
        with session_scope() as s:
            check_role(s, tenant_id, principal, "viewer")
    except HTTPException:
        await websocket.close(code=4403)
        return
    await websocket.accept()
    try:
        while True:
            with session_scope() as s:
                snap = command_center_snapshot(s, tenant_id)
            await websocket.send_json(jsonable_encoder(snap))
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=3)  # any message = refresh now
            except TimeoutError:
                pass
    except (WebSocketDisconnect, RuntimeError):
        return


# ============================================================================================ discovery
@router.get("/discovery/signals")
def discovery_signals(tenant_id: str, _: Principal = Depends(VIEWER)) -> dict:
    """The documented hiring signals and weights behind prospect priority (companies, never candidates)."""
    return {k: {"weight": w, "meaning": m} for k, (w, m) in SIGNALS.items()}


# ============================================================================================ agreements (step 2)
class AgreementIn(BaseModel):
    fee_percent: Decimal
    guarantee_days: int = Field(ge=0, le=365)
    payment_terms_days: int = Field(ge=0, le=120)
    agreement_ref: str = Field(min_length=2, max_length=120)
    agreement_signed_on: date | None = None


@router.post("/employers/{employer_id}/agreement", status_code=202)
def propose_agreement(tenant_id: str, employer_id: str, body: AgreementIn, p: Principal = Depends(LEAD),
                      s: Session = Depends(get_session)) -> dict:
    """A lead records the negotiated fee and terms; they apply only when the owner approves them."""
    e = owned(s.get(Employer, employer_id), tenant_id, "employer")
    settings = get_settings()
    if not Decimal(str(settings.fee_percent_min)) <= body.fee_percent <= Decimal(str(settings.fee_percent_max)):
        raise HTTPException(422, f"direct-hire fees must be {settings.fee_percent_min}-{settings.fee_percent_max}% of base salary")
    terms = {"fee_percent": str(body.fee_percent), "guarantee_days": body.guarantee_days,
             "payment_terms_days": body.payment_terms_days, "agreement_ref": body.agreement_ref,
             "agreement_signed_on": body.agreement_signed_on.isoformat() if body.agreement_signed_on else None}
    appr = Approval(tenant_id=tenant_id, action="employer.agreement", requested_by=p.email, required_role="owner",
                    summary=f"{e.name}: {body.fee_percent}% fee, {body.guarantee_days}-day guarantee, "
                            f"net {body.payment_terms_days} (ref {body.agreement_ref})",
                    payload={"employer_id": e.id, "terms": terms,
                             "on_approve": {"type": "employer.apply_agreement", "bot": "orchestrator", "payload": {}}})
    s.add(appr)
    if e.agreement_status != "approved":
        e.agreement_status = "proposed"
    s.flush()
    audit.record(s, tenant_id, p.actor, "employer.agreement_proposed", "employer", e.id, **terms)
    return {"approval_id": appr.id, "agreement_status": e.agreement_status}


# ============================================================================================ candidates
class PreferencesIn(BaseModel):
    roles: list[str] | None = None
    locations: list[str] | None = None
    work_modes: list[str] | None = None
    min_base_salary: Decimal | None = Field(default=None, ge=0)
    relocate: bool | None = None
    contact_channel: str | None = Field(default=None, pattern="^(email|phone)$")
    notes: str | None = Field(default=None, max_length=1000)


def set_preferences(s: Session, c: Candidate, body: PreferencesIn, actor: str) -> dict:
    data = {k: (str(v) if isinstance(v, Decimal) else v) for k, v in body.model_dump(exclude_none=True).items()}
    try:
        c.preferences = {**(c.preferences or {}), **candidates.clean_preferences(data)}
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    audit.record(s, c.tenant_id, actor, "candidate.preferences_set", "candidate", c.id, fields=sorted(data))
    return c.preferences


@router.put("/candidates/{cand_id}/preferences")
def candidate_preferences(tenant_id: str, cand_id: str, body: PreferencesIn, p: Principal = Depends(RECRUITER),
                          s: Session = Depends(get_session)) -> dict:
    return set_preferences(s, owned(s.get(Candidate, cand_id), tenant_id, "candidate"), body, p.actor)


@router.get("/candidates/{cand_id}/duplicates")
def candidate_duplicates(tenant_id: str, cand_id: str, _: Principal = Depends(RECRUITER),
                         s: Session = Depends(get_session)) -> list[dict]:
    c = owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    return [{"id": d.id, "name": d.full_name, "email": d.email, "phone": d.phone, "city": d.city, "region": d.region,
             "source": d.source, "created_at": d.created_at} for d in candidates.possible_duplicates(s, c)]


class MergeIn(BaseModel):
    duplicate_id: str
    note: str = Field(min_length=5, max_length=1000)


@router.post("/candidates/{cand_id}/merge")
def merge_candidates(tenant_id: str, cand_id: str, body: MergeIn, p: Principal = Depends(LEAD),
                     s: Session = Depends(get_session)) -> dict:
    keep = owned(s.get(Candidate, cand_id), tenant_id, "candidate")
    dup = owned(s.get(Candidate, body.duplicate_id), tenant_id, "candidate")
    try:
        moved = candidates.merge(s, keep, dup, p.actor, body.note)
    except candidates.MergeError as e:
        raise HTTPException(409, str(e)) from e
    enqueue(s, tenant_id, "sourcing.embed", "sourcing", f"embed:{keep.id}:merge:{dup.id}", candidate_id=keep.id)
    return {"kept": keep.id, "merged": dup.id, "moved": moved}


# ============================================================================================ interviews & offers
@router.post("/interviews/{itv_id}/reschedule", status_code=202)
def reschedule_interview(tenant_id: str, itv_id: str, p: Principal = Depends(COORD), s: Session = Depends(get_session)) -> dict:
    itv = owned(s.get(Interview, itv_id), tenant_id, "interview")
    if itv.status not in ("proposed", "scheduled"):
        raise HTTPException(409, f"interview is {itv.status}")
    a = s.get(Application, itv.application_id)
    job = enqueue(s, tenant_id, "interview.reschedule", "interview", f"reschedule:{itv.id}:{itv.reschedule_count}",
                  candidate_id=a.candidate_id, interview_id=itv.id, by=p.email)
    return {"job_id": job.id}


@router.post("/interviews/{itv_id}/cancel")
def cancel_interview(tenant_id: str, itv_id: str, reason: str = Query(min_length=3, max_length=300),
                     p: Principal = Depends(COORD), s: Session = Depends(get_session)) -> dict:
    from recruitops import providers

    itv = owned(s.get(Interview, itv_id), tenant_id, "interview")
    if itv.calendar_event_id:
        providers.calendar_for(tenant_id, get_settings()).cancel_event(itv.calendar_event_id)
    itv.status, itv.calendar_event_id = "cancelled", None
    audit.record(s, tenant_id, p.actor, "interview.cancelled", "interview", itv.id, reason=reason)
    return {"status": itv.status}


class CandidateDecisionIn(BaseModel):
    decision: str = Field(pattern="^(accepted|declined)$")
    evidence: str = Field(min_length=10, max_length=1000)  # e.g. "signed offer letter received 2027-01-04"


@router.post("/submissions/{sub_id}/candidate-decision")
def record_candidate_decision(tenant_id: str, sub_id: str, body: CandidateDecisionIn, p: Principal = Depends(RECRUITER),
                              s: Session = Depends(get_session)) -> dict:
    """Record the candidate's own answer to an offer given outside the portal (signed letter, email). The
    recruiter records it with evidence; only the candidate decides."""
    sub = owned(s.get(Submission, sub_id), tenant_id, "submission")
    if sub.status != "offer" or not sub.offer:
        raise HTTPException(409, "no offer from the employer is on record")
    sub.candidate_decision, sub.candidate_decided_at = body.decision, utcnow()
    audit.record(s, tenant_id, p.actor, "offer.candidate_decision_recorded", "submission", sub.id,
                 decision=body.decision, evidence=body.evidence)
    return {"candidate_decision": sub.candidate_decision}


@router.get("/placements/{pl_id}/follow-ups")
def placement_follow_ups(tenant_id: str, pl_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    pl = owned(s.get(Placement, pl_id), tenant_id, "placement")
    return {"placement": row_dict(pl, "commission_amount"),
            "follow_ups": [row_dict(f) for f in s.scalars(select(FollowUp).where(FollowUp.placement_id == pl.id))],
            "satisfaction": [row_dict(r) for r in s.scalars(select(SatisfactionResponse)
                                                           .where(SatisfactionResponse.placement_id == pl.id))]}


# ============================================================================================ finance
class ExpenseIn(BaseModel):
    spent_on: date
    category: str
    vendor: str = Field(min_length=1, max_length=200)
    amount: Decimal = Field(gt=0, le=10_000_000)
    recurring: bool = False
    notes: str | None = Field(default=None, max_length=2000)


@router.post("/expenses", status_code=201)
def add_expense(tenant_id: str, body: ExpenseIn, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    if body.category not in finance.EXPENSE_CATEGORIES:
        raise HTTPException(422, f"category must be one of {list(finance.EXPENSE_CATEGORIES)}")
    e = Expense(tenant_id=tenant_id, recorded_by=p.email, **body.model_dump())
    s.add(e)
    s.flush()
    audit.record(s, tenant_id, p.actor, "expense.recorded", "expense", e.id, category=e.category, amount=str(e.amount))
    return {"id": e.id}


@router.get("/expenses")
def list_expenses(tenant_id: str, year: int | None = None, _: Principal = Depends(LEAD),
                  s: Session = Depends(get_session)) -> list[dict]:
    stmt = select(Expense).where(Expense.tenant_id == tenant_id).order_by(Expense.spent_on.desc()).limit(1000)
    if year:
        stmt = stmt.where(Expense.spent_on >= date(year, 1, 1), Expense.spent_on < date(year + 1, 1, 1))
    return [row_dict(e) for e in s.scalars(stmt)]


@router.delete("/expenses/{expense_id}", status_code=204)
def delete_expense(tenant_id: str, expense_id: str, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> None:
    e = owned(s.get(Expense, expense_id), tenant_id, "expense")
    audit.record(s, tenant_id, p.actor, "expense.deleted", "expense", e.id, amount=str(e.amount))
    s.delete(e)


@router.get("/finance/report")
def finance_report(tenant_id: str, year: int = Query(default_factory=lambda: date.today().year, ge=2020, le=2100),
                   _: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    return finance.finance_report(s, tenant_id, year)


@router.get("/usage")
def usage(tenant_id: str, period: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"), _: Principal = Depends(OWNER),
          s: Session = Depends(get_session)) -> dict:
    """Per-use charges (TalentVerify, TalentAssess) for a month; the agency sees what it will be billed."""
    period = period or date.today().strftime("%Y-%m")
    rows = list(s.scalars(select(UsageRecord).where(UsageRecord.tenant_id == tenant_id, UsageRecord.period == period)))
    totals: dict[str, dict] = {}
    for r in rows:
        t = totals.setdefault(r.product, {"units": 0, "amount": Decimal(0)})
        t["units"] += 1
        t["amount"] += r.unit_price
    return {"period": period, "products": {k: {"units": v["units"], "amount": str(v["amount"])} for k, v in totals.items()},
            "reported": all(r.reported_at for r in rows) if rows else None}


class AddonCheckoutIn(BaseModel):
    product: str = Field(pattern="^(govtalent)$")
    tier: str = Field(pattern="^(team|program|enterprise)$")


@router.post("/billing/checkout-addon")
def checkout_addon(tenant_id: str, body: AddonCheckoutIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    """Subscribe to GovTalent AI ($999-$4,999/month) on top of any plan."""
    import json
    import os

    from recruitops import providers

    t = tenant(s, tenant_id)
    key = f"{body.product}_{body.tier}"
    prices = json.loads(os.environ.get("RECRUITOPS_STRIPE_PRICES", "{}"))
    if key not in prices and get_settings().billing_provider == "stripe":
        raise HTTPException(503, f"no Stripe price configured for {key}")
    billing = providers.billing_for(get_settings())
    t.stripe_customer_id = billing.ensure_customer(t.name, p.email, {"tenant_id": t.id}, t.stripe_customer_id)
    base = get_settings().public_base_url.rstrip("/")
    url = billing.subscription_checkout(t.stripe_customer_id, prices.get(key, f"price_{key}"), f"{base}/?billing=ok",
                                        f"{base}/?billing=cancelled", {"tenant_id": t.id, "addon": body.product, "tier": body.tier})
    return {"checkout_url": url}


# ============================================================================================ compliance
def _officer_or_owner(s: Session, tenant_id: str, p: Principal) -> None:
    role = check_role(s, tenant_id, p, "viewer")
    m = membership(s, tenant_id, p)
    if not (p.platform_admin or rank(role) >= rank("owner") or (m and m.compliance_officer)):
        raise HTTPException(403, "access reviews are for compliance officers and the owner")


@router.post("/compliance/access-reviews", status_code=201)
def start_access_review(tenant_id: str, p: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    _officer_or_owner(s, tenant_id, p)
    if s.scalar(select(AccessReview.id).where(AccessReview.tenant_id == tenant_id, AccessReview.status == "open")):
        raise HTTPException(409, "an access review is already open")
    items = [{"email": m.email, "role": m.role, "compliance_officer": m.compliance_officer,
              "last_seen_at": m.last_seen_at.isoformat() if m.last_seen_at else None,
              "member_since": m.created_at.isoformat()}
             for m in s.scalars(select(Membership).where(Membership.tenant_id == tenant_id).order_by(Membership.email))]
    r = AccessReview(tenant_id=tenant_id, items=items, started_by=p.email, due_on=date.today() + timedelta(days=14))
    s.add(r)
    s.flush()
    audit.record(s, tenant_id, p.actor, "access_review.started", "access_review", r.id, members=len(items))
    return row_dict(r)


@router.get("/compliance/access-reviews")
def list_access_reviews(tenant_id: str, p: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    _officer_or_owner(s, tenant_id, p)
    return [row_dict(r) for r in s.scalars(select(AccessReview).where(AccessReview.tenant_id == tenant_id)
                                           .order_by(AccessReview.created_at.desc()).limit(20))]


class AccessDecision(BaseModel):
    email: str
    decision: str = Field(pattern="^(keep|change|revoke)$")
    new_role: str | None = Field(default=None, pattern="^(viewer|coordinator|recruiter|lead|owner)$")
    note: str | None = Field(default=None, max_length=500)


class AccessReviewDoneIn(BaseModel):
    decisions: list[AccessDecision]


@router.post("/compliance/access-reviews/{review_id}/complete")
def complete_access_review(tenant_id: str, review_id: str, body: AccessReviewDoneIn, p: Principal = Depends(VIEWER),
                           s: Session = Depends(get_session)) -> dict:
    """Every member listed when the review started needs a decision. Revocations and role changes apply at once;
    nobody decides on their own access."""
    _officer_or_owner(s, tenant_id, p)
    r = owned(s.get(AccessReview, review_id), tenant_id, "access review")
    if r.status != "open":
        raise HTTPException(409, "review already completed")
    decided = {d.email.lower(): d for d in body.decisions}
    missing = [i["email"] for i in r.items if i["email"] not in decided]
    if missing:
        raise HTTPException(422, f"decide on every member: missing {missing}")
    if p.email in decided and decided[p.email].decision != "keep":
        raise HTTPException(403, "another reviewer must decide on your own access")
    my_role = role_in(s, tenant_id, p) or "viewer"
    for email, d in decided.items():
        m = s.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == email))
        if m is None or email == p.email:
            continue
        if d.decision != "keep" and rank(m.role) > rank(my_role):
            raise HTTPException(403, f"you cannot change the access of {email} (higher role)")
        if d.decision == "revoke":
            s.delete(m)
        elif d.decision == "change":
            if not d.new_role:
                raise HTTPException(422, f"new_role is required to change {email}")
            m.role = d.new_role
        audit.record(s, tenant_id, p.actor, f"access_review.{d.decision}", "membership", m.id, member=email,
                     new_role=d.new_role, note=d.note)
    r.decisions = [d.model_dump() for d in decided.values()]
    r.status, r.completed_by, r.completed_at = "completed", p.email, utcnow()
    return {"status": r.status, "revoked": sum(d.decision == "revoke" for d in decided.values()),
            "changed": sum(d.decision == "change" for d in decided.values())}


@router.get("/compliance/overview")
def compliance_overview(tenant_id: str, _: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    """The compliance portal's summary: consent, notices, privacy requests, audit trail, access reviews and
    fairness monitoring status (detail in /compliance/bias-report for compliance officers)."""
    from recruitops import compliance

    consents = dict(s.execute(select(Consent.purpose, func.count()).where(Consent.tenant_id == tenant_id,
                                                                         Consent.granted.is_(True))
                              .group_by(Consent.purpose)).all())
    notices = dict(s.execute(select(NoticeRecord.kind, func.count()).where(NoticeRecord.tenant_id == tenant_id)
                             .group_by(NoticeRecord.kind)).all())
    requests = dict(s.execute(select(DataRequest.status, func.count()).where(DataRequest.tenant_id == tenant_id)
                              .group_by(DataRequest.status)).all())
    last_review = s.scalar(select(AccessReview).where(AccessReview.tenant_id == tenant_id)
                           .order_by(AccessReview.created_at.desc()).limit(1))
    report = compliance.impact_ratios(s, tenant_id)
    return {"consents_granted": consents, "notices_sent": notices, "data_requests": requests,
            "audit_events_30d": s.scalar(select(func.count(AuditEvent.id)).where(
                AuditEvent.tenant_id == tenant_id, AuditEvent.created_at >= utcnow() - timedelta(days=30))),
            "access_review": {"last": row_dict(last_review, "items", "decisions") if last_review else None,
                              "every_days": get_settings().access_review_days},
            "fairness": {"stages_below_threshold": len(compliance.low_impact_ratios(
                report, get_settings().impact_ratio_alert_threshold)), "threshold": get_settings().impact_ratio_alert_threshold},
            "policy_actions": len(policy.rules())}


# ============================================================================================ platform operator
class CommercialIn(BaseModel):
    plan: str | None = Field(default=None, pattern="^(internal|starter|professional|enterprise|managed)$")
    addons: list[str] | None = None
    unit_prices: dict[str, Decimal] | None = None


@platform.put("/tenants/{tenant_id}/commercial")
def set_commercial(tenant_id: str, body: CommercialIn, p: Principal = Depends(platform_admin),
                   s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    if body.addons is not None:
        unknown = set(body.addons) - plans.ADDONS
        if unknown:
            raise HTTPException(422, f"unknown add-ons {sorted(unknown)}")
        t.addons = sorted(set(body.addons))
    if body.unit_prices is not None:
        try:
            t.unit_prices = plans.validate_unit_prices(body.unit_prices)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    if body.plan:
        t.plan = body.plan
    audit.record(s, t.id, p.actor, "tenant.commercial_set", "tenant", t.id, plan=t.plan, addons=t.addons,
                 unit_prices=t.unit_prices)
    return {"plan": t.plan, "addons": t.addons, "unit_prices": t.unit_prices}


@platform.get("/finance")
def platform_finance(_: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> dict:
    return finance.platform_finance(s)


@platform.get("/products")
def products(_: Principal = Depends(platform_admin)) -> dict:
    return {k: {kk: (sorted(vv) if isinstance(vv, set) else vv) for kk, vv in v.items()} for k, v in plans.PRODUCTS.items()}


# ============================================================================================ metrics
@ops.get("/metrics", include_in_schema=False)
def metrics(request: Request) -> Response:
    """Prometheus scrape endpoint. Off unless RECRUITOPS_METRICS_TOKEN is set; the scraper sends it as a bearer
    token. Metrics hold counts, durations and costs only."""
    token = get_settings().metrics_token
    if not token:
        raise HTTPException(404, "not found")
    import hmac

    if not hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {token}"):
        raise HTTPException(401, "unauthorized")
    with session_scope() as s:
        telemetry.refresh_gauges(s)
    body, ctype = telemetry.render()
    return Response(body, media_type=ctype)



# ============================================================================================ launch gates
@router.get("/launch-readiness")
def launch_readiness(tenant_id: str, _: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    """The 60-day roadmap's launch gates, checked against this agency's live data."""
    from recruitops import launch

    return launch.readiness(s, tenant(s, tenant_id))


class CounselReviewIn(BaseModel):
    topic: str
    reviewed_on: date
    reviewer: str = Field(min_length=3, max_length=200)  # counsel's name and firm
    notes: str | None = Field(default=None, max_length=2000)


@router.put("/launch/counsel-review")
def record_counsel_review(tenant_id: str, body: CounselReviewIn, p: Principal = Depends(OWNER),
                          s: Session = Depends(get_session)) -> dict:
    from recruitops import launch

    if body.topic not in launch.COUNSEL_TOPICS:
        raise HTTPException(422, f"topic must be one of {sorted(launch.COUNSEL_TOPICS)}")
    t = tenant(s, tenant_id)
    st = dict(t.settings or {})
    st["counsel_review"] = {**st.get("counsel_review", {}),
                            body.topic: {"reviewed_on": body.reviewed_on.isoformat(), "reviewer": body.reviewer,
                                         "notes": body.notes, "recorded_by": p.email}}
    t.settings = st
    audit.record(s, tenant_id, p.actor, "launch.counsel_review_recorded", "tenant", tenant_id, topic=body.topic,
                 reviewer=body.reviewer)
    return st["counsel_review"]
