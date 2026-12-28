"""Grading and grading-QA agents (section 03, steps 4-6).

Grading proposes points per answer with the method for its format; QA routes anything uncertain to the teacher
and checks consistency across the class. Nothing here approves or releases a grade.
"""

from __future__ import annotations

from sqlalchemy import select

from eduflow import queue as q
from eduflow.agents.base import AgentContext, handles
from eduflow.models import Assignment, Question, Rubric, StudentAnswer, Submission
from eduflow.services import grading, quality


@handles("submission.grade", "grading")
def grade_submission(ctx: AgentContext) -> dict:
    sub = ctx.owned(Submission, ctx.payload["submission_id"])
    if sub is None:
        raise q.PermanentError("submission not found")
    if sub.status in ("approved", "released", "held"):
        return {"skipped": sub.status}
    ctx.decide("grade.propose")
    questions = {x.id: x for x in ctx.session.scalars(select(Question).where(Question.assignment_id == sub.assignment_id))}
    answers = {a.question_id: a for a in ctx.session.scalars(select(StudentAnswer).where(StudentAnswer.submission_id == sub.id))}
    pending = 0
    for qid, question in sorted(questions.items(), key=lambda kv: kv[1].number):
        a = answers.get(qid)
        if a is None:  # nothing written for this question
            a = StudentAnswer(tenant_id=ctx.tenant_id, submission_id=sub.id, question_id=qid, response="", extraction_confidence=1.0)
            ctx.session.add(a)
        if a.approved_points is not None:
            continue
        rubric = None
        if question.rubric_id:
            r = ctx.owned(Rubric, question.rubric_id)
            rubric = r.criteria if r else None
        elif question.answer_key.get("rubric"):
            rubric = question.answer_key["rubric"]
        needs_llm = question.kind in ("short", "essay") or (question.kind == "fill" and question.answer_key.get("semantic"))
        p = grading.grade(question, a.response, extraction_confidence=a.extraction_confidence,
                          llm=ctx.llm if needs_llm else None, rubric=rubric,
                          runner=ctx.code_runner if question.kind == "code" else None, run_id=f"{sub.id}-{question.number}")
        if p.pending:
            pending += 1
            continue
        a.method, a.proposed_points, a.confidence, a.rationale = p.method, p.points, round(p.confidence, 3), p.rationale[:2000]
        a.error_tags, a.evidence, a.feedback_proposed = p.error_tags, p.evidence, p.feedback
        a.review_reasons = sorted(set(a.review_reasons or []) | set(p.review_reasons))
        a.needs_review = bool(a.review_reasons)
    if pending:
        raise q.Reschedule(20, f"{pending} program(s) still running in the sandbox", keep_changes=True)
    ctx.enqueue("submission.qa", "grading_qa", {"submission_id": sub.id}, key=f"qa:{sub.id}:{ctx.job.id}")
    return {"answers": len(questions)}


@handles("submission.qa", "grading_qa")
def qa(ctx: AgentContext) -> dict:
    sub = ctx.owned(Submission, ctx.payload["submission_id"])
    if sub is None:
        raise q.PermanentError("submission not found")
    ctx.decide("grade.qa")
    result = quality.qa_submission(ctx.session, sub, ctx.tenant, ctx.settings)
    a = ctx.session.get(Assignment, sub.assignment_id)
    ctx.audit("grade.proposed", "submission", sub.id, **result)
    if result["review"]:
        ctx.notify("uncertain_grading", "teacher", f"{a.title}: answers need your review",
                   key=f"review:{a.id}:{sub.batch_id or sub.id}", classroom_id=a.classroom_id,
                   detail={"assignment_id": a.id})
    return result


@handles("calibration.update", "grading_qa")
def calibrate(ctx: AgentContext) -> dict:
    report = quality.calibrate(ctx.session, ctx.tenant, ctx.settings)
    ctx.audit("calibration.updated", "tenant", ctx.tenant_id, methods=sorted(report))
    return {m: {k: v for k, v in r.items() if k != "buckets"} for m, r in report.items()}
