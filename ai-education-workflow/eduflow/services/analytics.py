"""Performance analytics (sections 03-04): gradebook, topic mastery evidence, recurring errors, completion,
progress and question-level statistics.

Mastery is an *estimate from recent evidence*: approved points on topic-tagged questions within
``mastery_window_days``, weighted toward recent work (half-life three weeks), shown with its evidence count and
withheld below ``mastery_min_evidence``. Old results fade out, so a learner is never permanently labelled by past
performance. Only teacher-approved grades count.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from eduflow.models import (
    Approval,
    ApprovalStatus,
    Assignment,
    Enrollment,
    LearningEvidence,
    LearningGap,
    Question,
    Student,
    StudentAnswer,
    Submission,
    utcnow,
)

HALF_LIFE_DAYS = 21


def record_evidence(session: Session, sub: Submission, assignment: Assignment) -> int:
    n = 0
    answers = session.scalars(select(StudentAnswer).where(StudentAnswer.submission_id == sub.id))
    for a in answers:
        q = session.get(Question, a.question_id)
        if a.approved_points is None or not q.topics:
            continue
        for topic in q.topics:
            if session.scalar(select(LearningEvidence.id).where(LearningEvidence.answer_id == a.id, LearningEvidence.topic == topic)):
                continue
            session.add(LearningEvidence(tenant_id=sub.tenant_id, student_id=sub.student_id, classroom_id=assignment.classroom_id,
                                         assignment_id=assignment.id, answer_id=a.id, topic=topic,
                                         standard_code=(q.standard_codes or [None])[0], earned=a.approved_points,
                                         possible=q.points, error_tags=a.error_tags or [], observed_at=sub.approved_at or utcnow()))
            n += 1
    return n


def mastery(session: Session, student_id: str, settings, classroom_id: str | None = None, at=None) -> dict[str, dict]:
    """topic -> {estimate, evidence, recurring_errors}. Estimates need ``mastery_min_evidence`` items."""
    now = at or utcnow()
    since = now - timedelta(days=settings.mastery_window_days)
    stmt = select(LearningEvidence).where(LearningEvidence.student_id == student_id, LearningEvidence.observed_at >= since,
                                          LearningEvidence.observed_at <= now)
    if classroom_id:
        stmt = stmt.where(LearningEvidence.classroom_id == classroom_id)
    by_topic: dict[str, list[LearningEvidence]] = defaultdict(list)
    for e in session.scalars(stmt):
        by_topic[e.topic].append(e)
    out = {}
    for topic, items in by_topic.items():
        w_earned = w_possible = 0.0
        errors = Counter()
        for e in items:
            w = 0.5 ** ((now - e.observed_at).days / HALF_LIFE_DAYS)
            w_earned += w * e.earned
            w_possible += w * e.possible
            errors.update(e.error_tags or [])
        est = (w_earned / w_possible) if w_possible else None
        out[topic] = {"estimate": round(est, 3) if est is not None and len(items) >= settings.mastery_min_evidence else None,
                      "evidence": len(items), "recurring_errors": [t for t, c in errors.most_common() if c >= 2]}
    return out


def current_grade(session: Session, student_id: str, classroom_id: str, until=None, since=None) -> float | None:
    """Percent across approved graded assignments (points-weighted)."""
    stmt = (select(Submission.approved_score, Assignment.total_points).join(Assignment, Assignment.id == Submission.assignment_id)
            .where(Submission.student_id == student_id, Assignment.classroom_id == classroom_id, Assignment.graded.is_(True),
                   Submission.approved_score.is_not(None)))
    if until is not None:
        stmt = stmt.where(Submission.approved_at <= until)
    if since is not None:
        stmt = stmt.where(Submission.approved_at >= since)
    rows = session.execute(stmt).all()
    earned, possible = sum(r[0] for r in rows), sum(r[1] for r in rows)
    return round(100 * earned / possible, 1) if possible else None


def student_profile(session: Session, student: Student, classroom_id: str, settings) -> dict:
    assigned = _assigned(session, classroom_id, student.id)
    done = {s.assignment_id for s in session.scalars(select(Submission).where(Submission.student_id == student.id,
                                                                              Submission.status.in_(["approved", "released"])))}
    practice = [a for a in assigned if a.kind == "practice"]
    two_weeks = utcnow() - timedelta(days=14)
    now_grade = current_grade(session, student.id, classroom_id)
    before = current_grade(session, student.id, classroom_id, until=two_weeks)
    m = mastery(session, student.id, settings, classroom_id)
    return {"student_id": student.id, "name": student.display_name,
            "current_grade": now_grade, "target_grade": student.target_grade,
            "change_points": round(now_grade - before, 1) if now_grade is not None and before is not None else None,
            "completed": sum(1 for a in assigned if a.id in done and a.kind != "practice"),
            "assigned": sum(1 for a in assigned if a.kind != "practice"),
            "practice_completed": sum(1 for a in practice if a.id in done),
            "mastery": {t: v for t, v in sorted(m.items(), key=lambda kv: -(kv[1]["estimate"] or 0))},
            "review_topic": _weakest(m),
            "open_gaps": [{"topic": g.topic, "estimate": g.estimate, "since": g.detected_at.isoformat()}
                          for g in session.scalars(select(LearningGap).where(LearningGap.student_id == student.id,
                                                                             LearningGap.classroom_id == classroom_id,
                                                                             LearningGap.status != "closed"))],
            "note": f"Mastery estimates use the last {settings.mastery_window_days} days of approved work and change as "
                    "new evidence arrives."}


def _weakest(m: dict) -> str | None:
    """The topic to review next: the weakest estimate below 75% (the level at which a gap closes), if any."""
    scored = [(v["estimate"], t) for t, v in m.items() if v["estimate"] is not None and v["estimate"] < 0.75]
    return min(scored)[1] if scored else None


def _assigned(session: Session, classroom_id: str, student_id: str) -> list[Assignment]:
    rows = session.scalars(select(Assignment).where(Assignment.classroom_id == classroom_id, Assignment.status != "draft"))
    return [a for a in rows if not a.assigned_student_ids or student_id in a.assigned_student_ids]


def class_dashboard(session: Session, classroom_id: str, settings) -> dict:
    students = list(session.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                                    .where(Enrollment.classroom_id == classroom_id, Student.deleted_at.is_(None))))
    profiles = [student_profile(session, s, classroom_id, settings) for s in students]
    grades = [p["current_grade"] for p in profiles if p["current_grade"] is not None]
    two_weeks = utcnow() - timedelta(days=14)
    prev = [current_grade(session, s.id, classroom_id, until=two_weeks) for s in students]
    prev = [g for g in prev if g is not None]
    topics: dict[str, list[float]] = defaultdict(list)
    for p in profiles:
        for t, v in p["mastery"].items():
            if v["estimate"] is not None:
                topics[t].append(v["estimate"])
    review_queue = session.scalar(select(func.count(StudentAnswer.id)).join(Submission, Submission.id == StudentAnswer.submission_id)
                                  .join(Assignment, Assignment.id == Submission.assignment_id)
                                  .where(Assignment.classroom_id == classroom_id, StudentAnswer.needs_review.is_(True),
                                         StudentAnswer.approved_points.is_(None))) or 0
    pending = session.scalar(select(func.count(Approval.id)).where(Approval.classroom_id == classroom_id,
                                                                   Approval.status == ApprovalStatus.pending)) or 0
    support = [p for p in profiles if (p["change_points"] is not None and p["change_points"] <= -settings.grade_drop_points / 2)
               or p["open_gaps"]]
    avg = round(sum(grades) / len(grades), 1) if grades else None
    return {"students": len(students), "class_average": avg,
            "average_change_points": round(avg - sum(prev) / len(prev), 1) if avg is not None and prev else None,
            "assignments": session.scalar(select(func.count(Assignment.id)).where(Assignment.classroom_id == classroom_id)) or 0,
            "review_queue": review_queue, "pending_approval": pending, "support_review": len(support),
            "mastery": sorted(({"topic": t, "average": round(sum(v) / len(v), 3), "students": len(v)} for t, v in topics.items()),
                              key=lambda r: -r["average"]),
            "students_table": sorted(({"student_id": p["student_id"], "name": p["name"], "grade": p["current_grade"],
                                       "change": p["change_points"], "review_topic": p["review_topic"]} for p in profiles),
                                     key=lambda r: -(r["grade"] or 0)),
            "note": "Simulated or early data can be noisy; estimates are evidence for the teacher, not labels."}


def question_stats(session: Session, assignment_id: str) -> list[dict]:
    """Per question: share of points earned (difficulty), discrimination, common wrong answers, error patterns."""
    subs = list(session.scalars(select(Submission).where(Submission.assignment_id == assignment_id,
                                                         Submission.approved_score.is_not(None))))
    totals = {s.id: s.approved_score for s in subs}
    out = []
    for q in session.scalars(select(Question).where(Question.assignment_id == assignment_id).order_by(Question.number)):
        rows = [a for a in session.scalars(select(StudentAnswer).where(StudentAnswer.question_id == q.id,
                                                                       StudentAnswer.approved_points.is_not(None)))
                if a.submission_id in totals]
        if not rows:
            out.append({"question": q.number, "n": 0})
            continue
        share = [a.approved_points / q.points if q.points else 0 for a in rows]
        tot = [totals[a.submission_id] for a in rows]
        wrong = Counter((a.response or "").strip() for a in rows if a.approved_points < q.points and (a.response or "").strip())
        tags = Counter(t for a in rows for t in (a.error_tags or []))
        out.append({"question": q.number, "kind": q.kind, "topics": q.topics, "n": len(rows),
                    "difficulty": round(sum(share) / len(share), 3), "discrimination": _corr(share, tot),
                    "common_wrong_answers": wrong.most_common(3), "error_patterns": tags.most_common(3)})
    return out


def _corr(x: list[float], y: list[float]) -> float | None:
    n = len(x)
    if n < 3:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sx = math.sqrt(sum((a - mx) ** 2 for a in x))
    sy = math.sqrt(sum((b - my) ** 2 for b in y))
    if not sx or not sy:
        return None
    return round(sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True)) / (sx * sy), 3)


def update_gaps(session: Session, student_id: str, classroom_id: str, tenant_id: str, settings) -> dict:
    """Open a gap below 60% with enough evidence; close it once recent evidence reaches 75%."""
    opened, closed = [], []
    m = mastery(session, student_id, settings, classroom_id)
    open_gaps = {g.topic: g for g in session.scalars(select(LearningGap).where(LearningGap.student_id == student_id,
                                                                              LearningGap.classroom_id == classroom_id,
                                                                              LearningGap.status != "closed"))}
    for topic, v in m.items():
        est = v["estimate"]
        if est is None:
            continue
        if est < 0.6 and topic not in open_gaps:
            session.add(LearningGap(tenant_id=tenant_id, student_id=student_id, classroom_id=classroom_id, topic=topic,
                                    estimate=est, recurring_errors=v["recurring_errors"]))
            opened.append(topic)
        elif topic in open_gaps:
            g = open_gaps[topic]
            g.estimate, g.recurring_errors = est, v["recurring_errors"]
            if est >= 0.75:
                g.status, g.closed_at = "closed", utcnow()
                closed.append(topic)
    return {"opened": opened, "closed": closed}
