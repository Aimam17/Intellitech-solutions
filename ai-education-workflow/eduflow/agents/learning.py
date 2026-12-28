"""Analytics, assessment-generation and tutoring agents (sections 03-04)."""

from __future__ import annotations

import re

from sqlalchemy import func, select

from eduflow import queue as q
from eduflow.agents.base import AgentContext, handles
from eduflow.models import (
    Assignment,
    Classroom,
    Enrollment,
    GenerationRequest,
    MasterySnapshot,
    Question,
    Student,
    Submission,
    TutorMessage,
    TutorSession,
    utcnow,
)
from eduflow.redact import redact_text
from eduflow.services import analytics, assessments, curriculum, tutoring


# ---------------------------------------------------------------------------------------------- analytics
@handles("analytics.update", "analytics")
def update(ctx: AgentContext) -> dict:
    """After the teacher approves a submission: evidence from approved points, then gaps for that student."""
    sub = ctx.owned(Submission, ctx.payload["submission_id"])
    if sub is None or sub.approved_at is None or not sub.student_id:
        return {"skipped": True}
    ctx.decide("analytics.update")
    a = ctx.session.get(Assignment, sub.assignment_id)
    n = analytics.record_evidence(ctx.session, sub, a)
    ctx.session.flush()
    gaps = analytics.update_gaps(ctx.session, sub.student_id, a.classroom_id, ctx.tenant_id, ctx.settings)
    for topic in gaps["opened"]:
        ctx.notify("learning_gap", "teacher", f"New review topic: {topic}", key=f"gap:{sub.student_id}:{topic}:{utcnow().date()}",
                   classroom_id=a.classroom_id, student_id=sub.student_id, detail={"topic": topic})
    return {"evidence": n, **gaps}


@handles("analytics.snapshot", "analytics")
def snapshot(ctx: AgentContext) -> dict:
    week = utcnow().strftime("%G-W%V")
    n = 0
    for s in ctx.session.scalars(select(Student).where(Student.tenant_id == ctx.tenant_id, Student.deleted_at.is_(None))):
        for topic, v in analytics.mastery(ctx.session, s.id, ctx.settings).items():
            if v["estimate"] is None:
                continue
            row = ctx.session.scalar(select(MasterySnapshot).where(MasterySnapshot.student_id == s.id, MasterySnapshot.topic == topic,
                                                                    MasterySnapshot.week == week))
            if row is None:
                ctx.session.add(MasterySnapshot(tenant_id=ctx.tenant_id, student_id=s.id, topic=topic, week=week,
                                                estimate=v["estimate"], evidence_count=v["evidence"]))
            else:
                row.estimate, row.evidence_count = v["estimate"], v["evidence"]
            n += 1
    return {"snapshots": n, "week": week}


# ---------------------------------------------------------------------------------------------- assessments
@handles("assessment.generate", "assessment_generation")
def generate(ctx: AgentContext) -> dict:
    req = ctx.owned(GenerationRequest, ctx.payload["request_id"])
    if req is None:
        raise q.PermanentError("request not found")
    ctx.decide("assessment.draft")
    spec = req.spec
    room = ctx.session.get(Classroom, req.classroom_id)
    estimates: dict[str, list[float]] = {t: [] for t in spec["topics"]}
    for sid in spec.get("student_ids") or [s for s in ctx.session.scalars(select(Enrollment.student_id).where(Enrollment.classroom_id == room.id))]:
        m = analytics.mastery(ctx.session, sid, ctx.settings, room.id)
        for t in spec["topics"]:
            if m.get(t, {}).get("estimate") is not None:
                estimates[t].append(m[t]["estimate"])
    avg = {t: (sum(v) / len(v) if v else None) for t, v in estimates.items()}
    split = assessments.topic_split(spec["topics"], spec["length"], avg)
    chunks = curriculum.retrieve(ctx.session, ctx.tenant_id, room.id, spec["topics"], spec["subject"], ctx.embeddings, k=6)
    drafts = []
    for topic, count in split.items():
        level = assessments.adaptive_level(avg[topic]) if spec["difficulty"] == "adaptive" else spec["difficulty"]
        sub_spec = {**spec, "topics": [topic], "difficulty": level}
        drafts += ctx.llm.generate_questions(sub_spec, [c.text[:1200] for c in chunks if topic in (c.topics or [])] or
                                             [c.text[:1200] for c in chunks[:2]], count)
    checked = assessments.validate(drafts, spec)
    req.questions = checked
    req.sources = [{"chunk_id": c.id, "document_id": c.document_id} for c in chunks]
    req.status = "ready"
    ctx.notify("practice_ready", "teacher", f"{sum(1 for x in checked if x['valid'])} practice questions ready to review",
               key=f"generated:{req.id}", classroom_id=room.id, detail={"request_id": req.id})
    return {"drafted": len(drafts), "valid": sum(1 for x in checked if x["valid"]), "split": split}


@handles("assessment.assign", "assessment_generation")
def assign(ctx: AgentContext) -> dict:
    ctx.require_authorization("assessment.assign")
    req = ctx.owned(GenerationRequest, ctx.payload["request_id"])
    if req is None or req.status != "ready":
        raise q.PermanentError("request is not ready to assign")
    keep = [x for x in req.questions if x.get("verdict") in ("accepted", "edited") and x.get("valid")]
    if not keep:
        raise q.PermanentError("no accepted questions")
    spec = req.spec
    a = Assignment(tenant_id=ctx.tenant_id, classroom_id=req.classroom_id, title=ctx.payload.get("title") or
                   f"Practice: {', '.join(spec['topics'])}", kind="practice", graded=False, mode="digital", status="published",
                   source="generated", assigned_student_ids=spec.get("student_ids") or [], created_by=f"agent:{ctx.agent}",
                   due_at=None)
    ctx.session.add(a)
    ctx.session.flush()
    total = 0.0
    for i, x in enumerate(keep, start=1):
        kind = "mc" if x["kind"] == "mc" else x["kind"]
        key = assessments.answer_key(x)
        if x.get("rubric"):
            key["rubric"] = x["rubric"]
        points = float(sum(float(c["points"]) for c in x["rubric"])) if x.get("rubric") and kind == "short" else 1.0
        ctx.session.add(Question(tenant_id=ctx.tenant_id, assignment_id=a.id, number=i, kind=kind, prompt=x["prompt"],
                                 options=x.get("options") or [], points=points, answer_key=key, topics=[x["topic"]],
                                 difficulty=x.get("difficulty"), explanation=x.get("explanation")))
        total += points
    a.total_points = total
    req.status, req.assignment_id = "assigned", a.id
    ctx.audit("assessment.assigned", "assignment", a.id, questions=len(keep), request_id=req.id)
    return {"assignment_id": a.id, "questions": len(keep)}


# ---------------------------------------------------------------------------------------------- tutoring
@handles("tutor.reply", "tutoring")
def tutor_reply(ctx: AgentContext) -> dict:
    ts = ctx.owned(TutorSession, ctx.payload["session_id"])
    msg = ctx.owned(TutorMessage, ctx.payload["message_id"])
    if ts is None or msg is None:
        raise q.PermanentError("tutoring session not found")
    student = ctx.session.get(Student, ts.student_id)
    if tutoring.is_safety_concern(msg.content):
        msg.flagged = True
        ctx.session.add(TutorMessage(tenant_id=ctx.tenant_id, session_id=ts.id, role="tutor", content=tutoring.SAFETY_REPLY,
                                     refused="safety", flagged=True))
        ctx.notify("safety_concern", "teacher", "A student's tutoring message needs your attention today",
                   key=f"safety:{msg.id}", classroom_id=ts.classroom_id, student_id=student.id, detail={"session_id": ts.id})
        ctx.audit("tutor.safety_flag", "tutor_session", ts.id)
        return {"flagged": True}
    g = tutoring.gate(ctx.session, student)
    if not g.allowed:
        ctx.session.add(TutorMessage(tenant_id=ctx.tenant_id, session_id=ts.id, role="tutor",
                                     content=tutoring.REFUSALS[g.reason], refused=g.reason))
        if g.reason == "graded_assessment_open":
            ctx.audit("tutor.refused", "tutor_session", ts.id, reason=g.reason)
        return {"refused": g.reason}
    if ts.question_id:
        question = ctx.owned(Question, ts.question_id)
        a = ctx.session.get(Assignment, question.assignment_id) if question else None
        if a is None or a.graded:
            raise q.PermanentError("tutoring is only for practice questions")
        problem = question.prompt
    else:
        problem = f"Practice on the topic: {ts.topic}"
    ctx.decide("tutor.hint")
    history = [{"role": m.role, "content": m.content} for m in ctx.session.scalars(
        select(TutorMessage).where(TutorMessage.session_id == ts.id, TutorMessage.id != msg.id).order_by(TutorMessage.created_at))][-10:]
    asked = ctx.session.scalar(select(func.count(TutorMessage.id)).where(TutorMessage.session_id == ts.id, TutorMessage.role == "tutor",
                                                                         TutorMessage.refused.is_(None))) or 0
    level = min(3, max(int(ctx.payload.get("hint_level") or 1), 1 + asked // 2))
    reply = ctx.llm.tutor_reply(problem, history, redact_text(msg.content, [student.first_name, student.last_name]), level)
    if ts.question_id and _reveals(reply, str((question.answer_key or {}).get("answer", ""))):
        reply = "Let's work toward it together: what would you do as the next step?"
    ctx.session.add(TutorMessage(tenant_id=ctx.tenant_id, session_id=ts.id, role="tutor", content=reply, hint_level=level))
    return {"hint_level": level}


def _reveals(reply: str, answer: str) -> bool:
    """The tutor never gives the final answer to the practice question it is helping with."""
    answer = answer.strip()
    if not answer or len(answer) == 1 and answer.isalpha():  # a multiple-choice letter is too common to test
        return False
    return re.search(rf"(?<![\w.]){re.escape(answer)}(?![\w.])", reply, re.I) is not None
