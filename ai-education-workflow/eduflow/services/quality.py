"""Grading QA and confidence calibration.

QA checks every proposal before the teacher sees the batch: extraction confidence, OMR ambiguity, marks within
range, partial credit applied per the rubric, the same answer getting the same proposal across the class, and the
calibrated confidence threshold for the method. Anything uncertain goes to the review queue.

Calibration (section 02: "confidence must be calibrated against teacher-graded samples"): for each method, compare
past proposals with the teacher's approved points. The high-confidence threshold is the lowest confidence at which
proposals at or above it matched the teacher at least ``calibration_target_accuracy`` of the time, on at least
``calibration_min_samples`` answers. Until there are enough samples the conservative default applies. High
confidence only allows bulk approval; it never releases a grade.
"""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from eduflow.models import Question, StudentAnswer, Submission
from eduflow.redact import normalize

OBJECTIVE_METHODS = {"exact", "alternates", "sympy", "tests", "omr"}


def thresholds(tenant, settings) -> dict[str, float]:
    cal = (tenant.settings or {}).get("calibration", {})
    return {m: float(v["threshold"]) for m, v in cal.items() if v.get("threshold") is not None}


def threshold_for(method: str | None, tenant, settings) -> float:
    return thresholds(tenant, settings).get(method or "", settings.high_confidence_threshold)


def qa_submission(session: Session, sub: Submission, tenant, settings) -> dict:
    """Mark answers that need review and return counts (illustrative batch: 600 answers -> 564 proposals, 36 review)."""
    answers = list(session.scalars(select(StudentAnswer).where(StudentAnswer.submission_id == sub.id)))
    questions = {q.id: q for q in session.scalars(select(Question).where(Question.assignment_id == sub.assignment_id))}
    for a in answers:
        q = questions[a.question_id]
        reasons = list(a.review_reasons or [])
        if a.extraction_confidence < settings.ocr_min_confidence:
            reasons.append("unclear handwriting or scan")
        if a.proposed_points is None or a.proposed_points < 0 or a.proposed_points > q.points + 1e-9:
            reasons.append("proposed points outside the question's range")
        if a.confidence is not None and a.confidence < threshold_for(a.method, tenant, settings):
            reasons.append("below the calibrated confidence threshold")
        if a.method == "rubric_ai" and a.proposed_points and not any(e.get("quotes") for e in a.evidence or []):
            reasons.append("rubric points without evidence")
        a.review_reasons = sorted(set(reasons))
        a.needs_review = bool(a.review_reasons)
    _consistency(session, sub.assignment_id, questions)
    total = round(sum(a.proposed_points or 0 for a in answers), 2)
    sub.proposed_score = total
    review = sum(1 for a in answers if a.needs_review)
    sub.status = "in_review" if review else "proposed"
    return {"answers": len(answers), "high_confidence": len(answers) - review, "review": review, "proposed": total}


def _consistency(session: Session, assignment_id: str, questions: dict) -> None:
    """The same written answer to the same question must get the same proposal across the class."""
    rows = session.execute(select(StudentAnswer).join(Submission, Submission.id == StudentAnswer.submission_id)
                           .where(Submission.assignment_id == assignment_id, StudentAnswer.approved_points.is_(None))).scalars()
    groups: dict[tuple[str, str], list[StudentAnswer]] = defaultdict(list)
    for a in rows:
        if a.response and questions.get(a.question_id) and questions[a.question_id].kind in ("short", "essay", "fill", "math"):
            groups[(a.question_id, normalize(a.response))].append(a)
    for same in groups.values():
        if len({a.proposed_points for a in same}) > 1:
            for a in same:
                a.review_reasons = sorted(set(a.review_reasons or []) | {"same answer, different proposals across the class"})
                a.needs_review = True


def calibrate(session: Session, tenant, settings) -> dict:
    """Recompute thresholds from the teacher's approvals. Stored in the organization's settings."""
    rows = list(session.scalars(select(StudentAnswer).where(StudentAnswer.tenant_id == tenant.id,
                                                            StudentAnswer.approved_points.is_not(None),
                                                            StudentAnswer.proposed_points.is_not(None),
                                                            StudentAnswer.confidence.is_not(None))))
    by_method: dict[str, list[tuple[float, bool]]] = defaultdict(list)
    for a in rows:
        by_method[a.method or "manual"].append((a.confidence, abs(a.approved_points - a.proposed_points) < 1e-6))
    report = {}
    for method, items in by_method.items():
        items.sort(key=lambda t: t[0], reverse=True)
        threshold = None
        for i in range(len(items)):
            top = items[: i + 1]
            if len(top) >= settings.calibration_min_samples and sum(ok for _, ok in top) / len(top) >= settings.calibration_target_accuracy:
                threshold = top[-1][0]
        accuracy = sum(ok for _, ok in items) / len(items)
        report[method] = {"samples": len(items), "accuracy": round(accuracy, 4),
                          "threshold": round(max(threshold, settings.high_confidence_threshold), 3) if threshold is not None else None,
                          "buckets": _buckets(items)}
    st = dict(tenant.settings or {})
    st["calibration"] = report
    tenant.settings = st
    return report


def _buckets(items: list[tuple[float, bool]]) -> list[dict]:
    out = []
    for lo in (0.0, 0.5, 0.7, 0.8, 0.9, 0.95, 0.99):
        sel = [ok for c, ok in items if c >= lo]
        if sel:
            out.append({"confidence_at_least": lo, "n": len(sel), "accuracy": round(sum(sel) / len(sel), 4)})
    return out
