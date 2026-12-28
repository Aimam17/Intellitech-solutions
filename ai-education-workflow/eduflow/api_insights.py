"""Staff API, part two: dashboards and analytics, the assessment builder, tutoring supervision, notifications and
approvals, reports and parent messages, school and district analytics, LMS connections, billing, pilot metrics
and launch gates. Platform finance and the Stripe webhook live here too.
"""

from __future__ import annotations

import json
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from eduflow import approvals as approvals_mod
from eduflow import audit, plans, providers
from eduflow.api import assignment_for, classroom, student_for
from eduflow.apiutil import DISTRICT_ADMIN, OWNER, SCHOOL_ADMIN, TEACHER, enqueue, human_approval, owned, row_dict, tenant
from eduflow.auth import Principal, check_role, platform_admin, rank, role_in, visible_classroom_ids
from eduflow.config import get_settings
from eduflow.db import get_session
from eduflow.integrations.billing import verify_webhook
from eduflow.integrations.lms import CAPABILITIES, PROVIDERS
from eduflow.models import (
    Approval,
    ApprovalStatus,
    AuditEvent,
    BillingEvent,
    Classroom,
    Enrollment,
    Feedback,
    GenerationRequest,
    Guardian,
    LmsConnection,
    Message,
    Notification,
    Report,
    Student,
    Tenant,
    TutorMessage,
    TutorSession,
    utcnow,
)
from eduflow.services import analytics, assessments, finance, pilot, quality

router = APIRouter(prefix="/tenants/{tenant_id}")
platform = APIRouter(prefix="/platform")
public = APIRouter()


# ============================================================================================ dashboards
@router.get("/classrooms/{classroom_id}/dashboard")
def dashboard(tenant_id: str, classroom_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    room = classroom(s, p, tenant_id, classroom_id)
    d = analytics.class_dashboard(s, room.id, get_settings())
    d["notifications"] = [row_dict(n) for n in s.scalars(select(Notification).where(
        Notification.classroom_id == room.id, Notification.audience == "teacher", Notification.status == "open")
        .order_by(Notification.created_at.desc()).limit(20))]
    return {"classroom": row_dict(room), **d}


@router.get("/classrooms/{classroom_id}/students/{student_id}/profile")
def profile(tenant_id: str, classroom_id: str, student_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    room = classroom(s, p, tenant_id, classroom_id)
    st = student_for(s, p, tenant_id, student_id)
    return analytics.student_profile(s, st, room.id, get_settings())


@router.get("/assignments/{assignment_id}/stats")
def stats(tenant_id: str, assignment_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    a = assignment_for(s, p, tenant_id, assignment_id)
    return analytics.question_stats(s, a.id)


# ============================================================================================ assessment builder
class GenerateIn(BaseModel):
    subject: str = "math"
    grade: int = Field(ge=1, le=12)
    topics: list[str] = Field(min_length=1, max_length=8)
    difficulty: str = "intermediate"
    format: str = "mixed"
    audience: str = "class"
    student_ids: list[str] = Field(default_factory=list)
    length: int = 10
    outputs: list[str] = Field(default_factory=lambda: ["answer_key", "explanations"])


@router.post("/classrooms/{classroom_id}/generate", status_code=202)
def generate(tenant_id: str, classroom_id: str, body: GenerateIn, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    room = classroom(s, p, tenant_id, classroom_id)
    t = tenant(s, tenant_id)
    month = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    n = s.scalar(select(func.count(GenerationRequest.id)).where(GenerationRequest.tenant_id == tenant_id,
                                                                GenerationRequest.created_at >= month)) or 0
    plans.check_monthly(s, t, "generations_per_month", n)
    try:
        spec = assessments.validate_spec(body.model_dump())
    except assessments.SpecError as e:
        raise HTTPException(422, str(e)) from e
    enrolled = set(s.scalars(select(Enrollment.student_id).where(Enrollment.classroom_id == room.id)))
    if set(spec.get("student_ids") or []) - enrolled:
        raise HTTPException(422, "students must be in this class")
    req = GenerationRequest(tenant_id=tenant_id, classroom_id=room.id, requested_by=p.email, spec=spec)
    s.add(req)
    s.flush()
    enqueue(s, tenant_id, "assessment.generate", "assessment_generation", key=f"generate:{req.id}", request_id=req.id)
    return {"id": req.id, "status": req.status}


def _generation(s: Session, p: Principal, tenant_id: str, request_id: str) -> GenerationRequest:
    req = owned(s.get(GenerationRequest, request_id), tenant_id, "request")
    classroom(s, p, tenant_id, req.classroom_id)
    return req


@router.get("/generations/{request_id}")
def get_generation(tenant_id: str, request_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    return row_dict(_generation(s, p, tenant_id, request_id))


class Verdict(BaseModel):
    index: int = Field(ge=0)
    verdict: str = Field(pattern="^(accepted|edited|rejected)$")
    edits: dict = Field(default_factory=dict)  # prompt, options, answer, explanation, rubric


@router.post("/generations/{request_id}/verdicts")
def verdicts(tenant_id: str, request_id: str, body: list[Verdict], p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    """The teacher reviews each drafted question. Edited questions are checked again before they can be assigned."""
    req = _generation(s, p, tenant_id, request_id)
    if req.status != "ready":
        raise HTTPException(409, f"the request is {req.status}")
    qs = [dict(x) for x in req.questions]
    for v in body:
        if v.index >= len(qs):
            raise HTTPException(422, f"no question {v.index}")
        x = qs[v.index]
        if v.verdict == "edited":
            allowed = {k: v.edits[k] for k in ("prompt", "options", "answer", "explanation", "rubric", "check") if k in v.edits}
            x.update(allowed)
            checked = assessments.check_question(x, req.spec)
            x["problems"], x["valid"] = checked.problems, checked.valid
        if v.verdict in ("accepted", "edited") and not x.get("valid"):
            raise HTTPException(422, f"question {v.index} has problems: {', '.join(x.get('problems', []))}")
        x["verdict"], x["reviewed_by"] = v.verdict, p.email
        qs[v.index] = x
    req.questions = qs
    reviewed = [x for x in qs if x.get("verdict")]
    return {"reviewed": len(reviewed), "accepted": sum(1 for x in reviewed if x["verdict"] in ("accepted", "edited"))}


@router.post("/generations/{request_id}/assign", status_code=202)
def assign(tenant_id: str, request_id: str, title: str | None = Query(default=None, max_length=300), p: Principal = Depends(TEACHER),
           s: Session = Depends(get_session)) -> dict:
    req = _generation(s, p, tenant_id, request_id)
    if not any(x.get("verdict") in ("accepted", "edited") for x in req.questions):
        raise HTTPException(409, "accept at least one question first")
    appr = human_approval(s, tenant_id, "assessment.assign", f"Assign practice ({', '.join(req.spec['topics'])})", p,
                          {"request_id": req.id}, classroom_id=req.classroom_id)
    enqueue(s, tenant_id, "assessment.assign", "assessment_generation", key=f"assign:{req.id}", request_id=req.id,
            approval_id=appr.id, title=title)
    return {"approval_id": appr.id}


# ============================================================================================ tutoring supervision
@router.get("/classrooms/{classroom_id}/tutoring")
def tutoring_log(tenant_id: str, classroom_id: str, flagged: bool = False, p: Principal = Depends(TEACHER),
                 s: Session = Depends(get_session)) -> list[dict]:
    room = classroom(s, p, tenant_id, classroom_id)
    out = []
    for ts in s.scalars(select(TutorSession).where(TutorSession.classroom_id == room.id).order_by(TutorSession.created_at.desc()).limit(100)):
        msgs = list(s.scalars(select(TutorMessage).where(TutorMessage.session_id == ts.id).order_by(TutorMessage.created_at)))
        if flagged and not any(m.flagged for m in msgs):
            continue
        st = s.get(Student, ts.student_id)
        out.append({"session_id": ts.id, "student": st.display_name, "topic": ts.topic, "question_id": ts.question_id,
                    "started": ts.created_at, "flagged": any(m.flagged for m in msgs),
                    "messages": [{"role": m.role, "content": m.content, "hint_level": m.hint_level, "refused": m.refused,
                                  "flagged": m.flagged, "at": m.created_at} for m in msgs]})
    return out


# ============================================================================================ notifications & approvals
@router.get("/notifications")
def notifications(tenant_id: str, status: str = "open", p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    rooms = visible_classroom_ids(s, tenant_id, p)
    admin = rank(role_in(s, tenant_id, p)) >= rank("school_admin")
    stmt = select(Notification).where(Notification.tenant_id == tenant_id, Notification.status == status)
    if admin:
        stmt = stmt.where((Notification.classroom_id.in_(rooms or [""])) | (Notification.classroom_id.is_(None)))
    else:
        stmt = stmt.where(Notification.classroom_id.in_(rooms or [""]), Notification.audience == "teacher")
    return [row_dict(n) for n in s.scalars(stmt.order_by(Notification.created_at.desc()).limit(200))]


@router.post("/notifications/{notification_id}/dismiss")
def dismiss(tenant_id: str, notification_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    n = owned(s.get(Notification, notification_id), tenant_id, "notification")
    if n.classroom_id:
        classroom(s, p, tenant_id, n.classroom_id)
    else:
        check_role(s, tenant_id, p, "school_admin")
    n.status = "dismissed"
    return {"id": n.id, "status": n.status}


def _approval_visible(s: Session, p: Principal, tenant_id: str, a: Approval) -> None:
    if a.classroom_id:
        classroom(s, p, tenant_id, a.classroom_id)
    check_role(s, tenant_id, p, a.required_role if a.required_role in ("teacher", "school_admin", "district_admin", "owner") else "owner")


@router.get("/approvals")
def list_approvals(tenant_id: str, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    rooms = visible_classroom_ids(s, tenant_id, p)
    out = []
    for a in s.scalars(select(Approval).where(Approval.tenant_id == tenant_id, Approval.status == ApprovalStatus.pending)
                       .order_by(Approval.created_at)):
        if a.classroom_id and a.classroom_id not in rooms:
            continue
        d = row_dict(a)
        d["payload"] = {k: v for k, v in (a.payload or {}).items() if k not in ("on_approve", "on_reject")}
        if a.payload.get("message_id"):
            m = s.get(Message, a.payload["message_id"])
            d["preview"] = {"to": m.to_address, "subject": m.subject, "body": m.body} if m else None
        out.append(d)
    return out


class DecideIn(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=1000)


@router.post("/approvals/{approval_id}")
def decide(tenant_id: str, approval_id: str, body: DecideIn, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    a = owned(s.get(Approval, approval_id), tenant_id, "approval")
    _approval_visible(s, p, tenant_id, a)
    try:
        approvals_mod.decide(s, a, approve=body.approve, decided_by=p.email, note=body.note)
    except approvals_mod.ApprovalError as e:
        raise HTTPException(409, str(e)) from e
    return {"id": a.id, "status": a.status.value}


# ============================================================================================ reports & messages
@router.get("/classrooms/{classroom_id}/reports")
def reports(tenant_id: str, classroom_id: str, period: str | None = None, p: Principal = Depends(TEACHER),
            s: Session = Depends(get_session)) -> list[dict]:
    room = classroom(s, p, tenant_id, classroom_id)
    stmt = select(Report).where(Report.classroom_id == room.id)
    if period:
        stmt = stmt.where(Report.period == period)
    names = {st.id: st.display_name for st in s.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                                                         .where(Enrollment.classroom_id == room.id))}
    return [{**row_dict(r), "student": names.get(r.student_id)} for r in s.scalars(stmt.order_by(Report.created_at.desc()).limit(300))]


class ReportEdit(BaseModel):
    narrative: str = Field(min_length=1, max_length=3000)


@router.patch("/reports/{report_id}")
def edit_report(tenant_id: str, report_id: str, body: ReportEdit, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    r = owned(s.get(Report, report_id), tenant_id, "report")
    classroom(s, p, tenant_id, r.classroom_id)
    if r.status == "released":
        raise HTTPException(409, "already released")
    r.narrative = body.narrative
    audit.record(s, tenant_id, p.actor, "report.edited", "report", r.id)
    return row_dict(r)


@router.post("/reports/generate", status_code=202)
def generate_reports(tenant_id: str, kind: str = Query("weekly", pattern="^(weekly|semester)$"), p: Principal = Depends(TEACHER),
                     s: Session = Depends(get_session)) -> dict:
    plans.require(tenant(s, tenant_id), "parent_reports")
    job = enqueue(s, tenant_id, "report.weekly", "communication", key=f"reports:{kind}:{utcnow():%Y%m%d%H}", kind=kind)
    return {"job_id": job.id}


class MessageIn(BaseModel):
    subject: str = Field(min_length=2, max_length=300)
    body: str = Field(min_length=2, max_length=5000)
    guardian_ids: list[str] = Field(default_factory=list)  # default: every guardian who receives reports


@router.post("/students/{student_id}/messages", status_code=202)
def message_parents(tenant_id: str, student_id: str, body: MessageIn, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    """A teacher's own message to a student's parents: the teacher wrote it, so sending it is the approval."""
    st = student_for(s, p, tenant_id, student_id)
    gs = [g for g in s.scalars(select(Guardian).where(Guardian.student_id == st.id))
          if (g.id in body.guardian_ids if body.guardian_ids else g.receives_reports)]
    if not gs:
        raise HTTPException(409, "no parent contact on file")
    ids = []
    for g in gs:
        m = Message(tenant_id=tenant_id, audience="guardian", student_id=st.id, guardian_id=g.id, to_address=g.email,
                    purpose="parent_message", subject=body.subject, body=body.body, status="approved", approved_by=p.email,
                    dedupe_key=f"teacher:{utcnow().timestamp()}:{g.id}")
        s.add(m)
        s.flush()
        appr = human_approval(s, tenant_id, "message.parent", f"Message to {g.relationship}: {body.subject}", p, {"message_id": m.id})
        enqueue(s, tenant_id, "message.send", "communication", key=f"send:{m.id}", message_id=m.id, approval_id=appr.id)
        ids.append(m.id)
    return {"messages": ids}


# ============================================================================================ school & district analytics
def _suppress(n: int, value, k: int):
    return value if n >= k else {"suppressed": True, "reason": f"fewer than {k} students"}


@router.get("/analytics/school")
def school_analytics(tenant_id: str, _: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    settings = get_settings()
    out = []
    for room in s.scalars(select(Classroom).where(Classroom.tenant_id == tenant_id).order_by(Classroom.grade_level, Classroom.name)):
        d = analytics.class_dashboard(s, room.id, settings)
        out.append({"classroom_id": room.id, "name": room.name, "grade_level": room.grade_level, "subject": room.subject,
                    "students": d["students"], "class_average": d["class_average"], "change": d["average_change_points"],
                    "review_queue": d["review_queue"], "topics": d["mastery"][:8]})
    return {"classrooms": out, "note": "Within the school, staff with a legitimate educational interest see class-level results."}


@router.get("/analytics/district")
def district_analytics(tenant_id: str, _: Principal = Depends(DISTRICT_ADMIN), s: Session = Depends(get_session)) -> dict:
    """Aggregates across the district's schools by grade and subject. Groups smaller than the suppression threshold
    are hidden; no student-level data leaves the school."""
    t = tenant(s, tenant_id)
    if t.kind != "district":
        raise HTTPException(409, "district analytics are for district organizations")
    settings = get_settings()
    k = settings.small_cell_suppression
    schools = list(s.scalars(select(Tenant).where(Tenant.parent_id == t.id)))
    out = []
    for school in schools:
        groups: dict[tuple[int, str], dict] = defaultdict(lambda: {"students": 0, "grades": [], "topics": defaultdict(list)})
        for room in s.scalars(select(Classroom).where(Classroom.tenant_id == school.id)):
            g = groups[(room.grade_level, room.subject)]
            for st in s.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                                .where(Enrollment.classroom_id == room.id, Student.deleted_at.is_(None))):
                g["students"] += 1
                grade = analytics.current_grade(s, st.id, room.id)
                if grade is not None:
                    g["grades"].append(grade)
                for topic, v in analytics.mastery(s, st.id, settings, room.id).items():
                    if v["estimate"] is not None:
                        g["topics"][topic].append(v["estimate"])
        rows = []
        for (grade_level, subject), g in sorted(groups.items()):
            avg = round(sum(g["grades"]) / len(g["grades"]), 1) if g["grades"] else None
            rows.append({"grade_level": grade_level, "subject": subject,
                         "students": g["students"] if g["students"] >= k else f"<{k}",
                         "average": _suppress(len(g["grades"]), avg, k),
                         "topics": {tp: _suppress(len(v), round(sum(v) / len(v), 3), k) for tp, v in g["topics"].items()}})
        out.append({"school_id": school.id, "school": school.name, "groups": rows})
    return {"schools": out, "suppression_threshold": k}


# ============================================================================================ LMS
class LmsIn(BaseModel):
    provider: str = Field(pattern="^(" + "|".join(PROVIDERS) + ")$")
    grade_passback: bool = True


@router.post("/lms/connections", status_code=201)
def connect_lms(tenant_id: str, body: LmsIn, p: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    """Records the connection. The OAuth credentials are stored by the operator in Secrets Manager
    (EDUFLOW_LMS_CREDENTIALS, keyed by this connection's id): never through this API."""
    t = tenant(s, tenant_id)
    plans.require(t, "lms")
    c = s.scalar(select(LmsConnection).where(LmsConnection.tenant_id == tenant_id, LmsConnection.provider == body.provider))
    if c is None:
        c = LmsConnection(tenant_id=tenant_id, provider=body.provider, connected_by=p.email)
        s.add(c)
    c.grade_passback = body.grade_passback and "grades" in CAPABILITIES[body.provider]
    c.status = "connected"
    s.flush()
    audit.record(s, tenant_id, p.actor, "lms.connected", "lms_connection", c.id, provider=body.provider)
    return {**row_dict(c), "capabilities": sorted(CAPABILITIES[body.provider]),
            "credentials_secret_key": c.id}


@router.get("/lms/connections")
def list_lms(tenant_id: str, _: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> list[dict]:
    return [{**row_dict(c), "capabilities": sorted(CAPABILITIES[c.provider])}
            for c in s.scalars(select(LmsConnection).where(LmsConnection.tenant_id == tenant_id))]


@router.post("/lms/sync", status_code=202)
def sync_lms(tenant_id: str, _: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    job = enqueue(s, tenant_id, "lms.sync_rosters", "orchestrator", key=f"lms-sync:{utcnow():%Y%m%d%H%M}")
    return {"job_id": job.id}


class LinkIn(BaseModel):
    provider: str = Field(pattern="^(" + "|".join(PROVIDERS) + ")$")
    course_id: str = Field(min_length=1, max_length=120)


@router.post("/classrooms/{classroom_id}/lms-link")
def link_classroom(tenant_id: str, classroom_id: str, body: LinkIn, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    room = classroom(s, p, tenant_id, classroom_id)
    if not s.scalar(select(LmsConnection.id).where(LmsConnection.tenant_id == tenant_id, LmsConnection.provider == body.provider)):
        raise HTTPException(409, "connect the LMS for the organization first")
    room.lms_provider, room.lms_course_id = body.provider, body.course_id
    return row_dict(room)


# ============================================================================================ billing
@router.get("/billing")
def billing(tenant_id: str, _: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    return {"plan": t.plan, "status": t.subscription_status, "limits": plans.plan(t),
            "students": plans.student_count(s, tenant_id), "pages_this_month": plans.pages_this_month(s, tenant_id),
            "usage": finance.usage_costs(s, tenant_id), "catalog": plans.catalog()}


@router.post("/billing/checkout")
def checkout(tenant_id: str, plan: str = Query(pattern="^(teacher_pro|premium)$"), p: Principal = Depends(OWNER),
             s: Session = Depends(get_session)) -> dict:
    settings = get_settings()
    t = tenant(s, tenant_id)
    if t.kind != "individual":
        raise HTTPException(409, "schools and districts are invoiced by contract")
    price = settings.stripe_price_teacher_pro if plan == "teacher_pro" else settings.stripe_price_premium
    if not price and settings.billing_provider == "stripe":
        raise HTTPException(503, "this plan is not configured for online checkout")
    b = providers.billing_for(settings)
    t.stripe_customer_id = b.ensure_customer(t.name, p.email, {"tenant_id": t.id}, t.stripe_customer_id)
    base = settings.public_base_url.rstrip("/")
    url = b.subscription_checkout(t.stripe_customer_id, price or f"price_{plan}", f"{base}/?billing=ok", f"{base}/?billing=cancel",
                                  {"tenant_id": t.id, "plan": plan})
    return {"url": url}


@public.post("/billing/webhook", include_in_schema=False)
async def stripe_webhook(request: Request, s: Session = Depends(get_session)) -> dict:
    secret = get_settings().stripe_webhook_secret
    payload = await request.body()
    if not secret or not verify_webhook(payload, request.headers.get("stripe-signature", ""), secret):
        raise HTTPException(400, "invalid signature")
    event = json.loads(payload)
    if s.get(BillingEvent, event["id"]):
        return {"duplicate": True}
    obj = event.get("data", {}).get("object", {})
    meta = obj.get("metadata") or {}
    t = s.get(Tenant, meta.get("tenant_id")) if meta.get("tenant_id") else None
    if t is None and obj.get("customer"):
        t = s.scalar(select(Tenant).where(Tenant.stripe_customer_id == obj["customer"]))
    if t is not None:
        if event["type"] == "checkout.session.completed" and meta.get("plan") in ("teacher_pro", "premium"):
            t.plan, t.subscription_status = meta["plan"], "active"
            t.stripe_subscription_id = obj.get("subscription")
        elif event["type"] in ("customer.subscription.updated", "customer.subscription.deleted"):
            t.subscription_status = obj.get("status", "canceled")
            if event["type"] == "customer.subscription.deleted":
                t.plan, t.subscription_status = "free", "active"
        elif event["type"] == "invoice.payment_failed":
            t.subscription_status = "past_due"
    s.add(BillingEvent(id=event["id"], tenant_id=t.id if t else None, type=event["type"], detail={"object": obj.get("id")}))
    return {"ok": True}


# ============================================================================================ pilot, calibration, audit
@router.get("/pilot/metrics")
def pilot_metrics(tenant_id: str, _: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    return pilot.metrics(s, tenant_id)


@router.get("/pilot/launch-gates")
def launch_gates(tenant_id: str, _: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    return pilot.launch_gates(s, tenant(s, tenant_id), get_settings())


class ReviewIn(BaseModel):
    area: str = Field(pattern="^(privacy_security|accessibility|legal)$")
    reviewer: str = Field(min_length=2, max_length=200)
    reference: str = Field(min_length=2, max_length=300)


@router.put("/pilot/reviews")
def record_review(tenant_id: str, body: ReviewIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    st = dict(t.settings or {})
    st.setdefault("launch_review", {})[body.area] = {"reviewer": body.reviewer, "reference": body.reference,
                                                     "recorded_by": p.email, "at": utcnow().isoformat()}
    t.settings = st
    audit.record(s, tenant_id, p.actor, "launch.review_recorded", "tenant", tenant_id, area=body.area)
    return st["launch_review"]


class FeedbackIn(BaseModel):
    score: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=2000)


@router.post("/feedback", status_code=201)
def feedback(tenant_id: str, body: FeedbackIn, p: Principal = Depends(TEACHER), s: Session = Depends(get_session)) -> dict:
    s.add(Feedback(tenant_id=tenant_id, email=p.email, score=body.score, comment=body.comment))
    return {"thanks": True}


@router.get("/calibration")
def calibration(tenant_id: str, _: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    t = tenant(s, tenant_id)
    return {"thresholds": quality.thresholds(t, get_settings()), "detail": (t.settings or {}).get("calibration", {}),
            "target_accuracy": get_settings().calibration_target_accuracy, "min_samples": get_settings().calibration_min_samples}


@router.post("/calibration/run", status_code=202)
def run_calibration(tenant_id: str, _: Principal = Depends(SCHOOL_ADMIN), s: Session = Depends(get_session)) -> dict:
    job = enqueue(s, tenant_id, "calibration.update", "grading_qa", key=f"calibrate:{tenant_id}:{utcnow():%Y%m%d%H%M}")
    return {"job_id": job.id}


@router.get("/audit")
def audit_log(tenant_id: str, limit: int = Query(200, le=1000), _: Principal = Depends(SCHOOL_ADMIN),
              s: Session = Depends(get_session)) -> list[dict]:
    return [row_dict(e) for e in s.scalars(select(AuditEvent).where(AuditEvent.tenant_id == tenant_id)
                                           .order_by(AuditEvent.id.desc()).limit(limit))]


# ============================================================================================ platform
@platform.get("/finance")
def platform_finance(_: Principal = Depends(platform_admin), s: Session = Depends(get_session)) -> dict:
    return {"planning": finance.PLANNING, "scenarios": finance.scenario_table(), "productivity": finance.productivity(),
            "live": finance.live_revenue(s), "usage": finance.usage_costs(s)}


@platform.get("/plans")
def platform_plans() -> dict:
    return plans.catalog()


# ============================================================================================ metrics
@public.get("/metrics", include_in_schema=False)
def metrics(request: Request):
    """Prometheus scrape endpoint. Off unless EDUFLOW_METRICS_TOKEN is set; the scraper sends it as a bearer token.
    Metrics hold counts, durations and costs only: no student data."""
    import hmac as _hmac

    from fastapi.responses import Response

    from eduflow import telemetry
    from eduflow.db import session_scope

    token = get_settings().metrics_token
    if not token:
        raise HTTPException(404, "not found")
    if not _hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {token}"):
        raise HTTPException(401, "unauthorized")
    with session_scope() as s:
        telemetry.refresh_gauges(s)
    body, ctype = telemetry.render()
    return Response(body, media_type=ctype)
