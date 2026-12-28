"""Notification rules (section 04). Each rule produces candidate notifications; the communication agent records
them (deduplicated) and, for anything that would reach a student or parent, asks the teacher first.

| Trigger                                   | Action                                             | Audience          |
|-------------------------------------------|----------------------------------------------------|-------------------|
| Grade drops 10+ points in two weeks       | teacher alert with the evidence                     | teacher           |
| Difficulty on a topic in 3 assessments    | teacher alert; suggested practice, teacher decides  | teacher           |
| 40%+ of a class below 60% on a topic      | recommend a classroom review                        | teacher           |
| Missing work past the due date            | reminder drafted, sent after teacher approval       | student, guardian |
| Uncertain grading                         | review-queue notice                                 | teacher           |
| Improvement of 10+ points / topic mastery | milestone recognition, sent after teacher approval  | student, guardian |
| Weekly / semester report due              | report drafts for teacher approval                  | teacher           |
| Processing failure                        | operational alert (worker)                          | admin             |
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from eduflow.models import (
    Assignment,
    Classroom,
    Enrollment,
    LearningEvidence,
    Student,
    StudentAnswer,
    Submission,
    utcnow,
)
from eduflow.services import analytics


@dataclass
class Candidate:
    rule: str
    audience: str
    title: str
    key: str
    classroom_id: str
    student_id: str | None = None
    detail: dict = field(default_factory=dict)
    message: str | None = None  # for student/guardian rules: the purpose of the message to draft


def _students(session: Session, classroom_id: str) -> list[Student]:
    return list(session.scalars(select(Student).join(Enrollment, Enrollment.student_id == Student.id)
                                .where(Enrollment.classroom_id == classroom_id, Student.deleted_at.is_(None))))


def grade_changes(session: Session, room: Classroom, settings) -> list[Candidate]:
    out = []
    two_weeks = utcnow() - timedelta(days=14)
    week = utcnow().strftime("%G-W%V")
    for s in _students(session, room.id):
        now = analytics.current_grade(session, s.id, room.id)
        before = analytics.current_grade(session, s.id, room.id, until=two_weeks)
        if now is None or before is None:
            continue
        change = round(now - before, 1)
        if change <= -settings.grade_drop_points:
            out.append(Candidate("grade_drop", "teacher", f"Grade down {abs(change)} points in two weeks", f"grade_drop:{s.id}:{week}",
                                 room.id, s.id, {"from": before, "to": now}))
        elif change >= settings.improvement_points:
            out.append(Candidate("improvement", "teacher", f"Grade up {change} points: recognition drafted",
                                 f"improvement:{s.id}:{week}", room.id, s.id, {"from": before, "to": now}, message="milestone"))
    return out


def persistent_difficulty(session: Session, room: Classroom, settings) -> list[Candidate]:
    """Below 60% on the same topic in the last N distinct assessments."""
    out = []
    n = settings.persistent_difficulty_assessments
    since = utcnow() - timedelta(days=settings.mastery_window_days)
    rows = session.scalars(select(LearningEvidence).where(LearningEvidence.classroom_id == room.id, LearningEvidence.observed_at >= since))
    per: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    latest: dict[tuple[str, str], dict[str, object]] = defaultdict(dict)
    for e in rows:
        acc = per[(e.student_id, e.topic)][e.assignment_id]
        acc[0] += e.earned
        acc[1] += e.possible
        latest[(e.student_id, e.topic)][e.assignment_id] = e.observed_at
    for (sid, topic), by_assignment in per.items():
        ordered = sorted(by_assignment, key=lambda a: latest[(sid, topic)][a])[-n:]
        if len(ordered) < n:
            continue
        shares = [by_assignment[a][0] / by_assignment[a][1] for a in ordered if by_assignment[a][1]]
        if len(shares) == n and all(x < 0.6 for x in shares):
            out.append(Candidate("persistent_difficulty", "teacher", f"Difficulty with {topic} in {n} assessments",
                                 f"persistent:{sid}:{topic}:{ordered[-1]}", room.id, sid,
                                 {"topic": topic, "shares": [round(x, 2) for x in shares],
                                  "suggestion": "targeted practice; the teacher decides any intervention"}))
    return out


def class_difficulty(session: Session, room: Classroom, settings) -> list[Candidate]:
    out = []
    students = _students(session, room.id)
    if len(students) < 5:
        return out
    by_topic: dict[str, list[float]] = defaultdict(list)
    for s in students:
        for topic, v in analytics.mastery(session, s.id, settings, room.id).items():
            if v["estimate"] is not None:
                by_topic[topic].append(v["estimate"])
    week = utcnow().strftime("%G-W%V")
    for topic, est in by_topic.items():
        below = sum(1 for x in est if x < 0.6)
        if len(est) >= 5 and below / len(students) >= settings.class_difficulty_share:
            out.append(Candidate("class_difficulty", "teacher", f"{below} of {len(students)} students below 60% on {topic}: "
                                 "consider a classroom review", f"class:{room.id}:{topic}:{week}", room.id,
                                 detail={"topic": topic, "below": below, "students": len(students)}))
    return out


def mastery_milestones(session: Session, room: Classroom, settings) -> list[Candidate]:
    out = []
    for s in _students(session, room.id):
        for topic, v in analytics.mastery(session, s.id, settings, room.id).items():
            if v["estimate"] is not None and v["estimate"] >= settings.mastery_level:
                out.append(Candidate("topic_mastery", "teacher", f"Strong recent work on {topic}: recognition drafted",
                                     f"mastery:{s.id}:{topic}", room.id, s.id, {"topic": topic, "estimate": v["estimate"]},
                                     message="milestone"))
    return out


def missing_work(session: Session, room: Classroom, settings) -> list[Candidate]:
    out = []
    now = utcnow()
    due = session.scalars(select(Assignment).where(Assignment.classroom_id == room.id, Assignment.status == "published",
                                                   Assignment.due_at.is_not(None), Assignment.due_at < now,
                                                   Assignment.due_at > now - timedelta(days=14), Assignment.kind != "practice"))
    for a in due:
        submitted = set(session.scalars(select(Submission.student_id).where(Submission.assignment_id == a.id)))
        for s in _students(session, room.id):
            if a.assigned_student_ids and s.id not in a.assigned_student_ids:
                continue
            if s.id not in submitted:
                out.append(Candidate("missing_work", "teacher", f"Missing: {a.title}", f"missing:{a.id}:{s.id}", room.id, s.id,
                                     {"assignment_id": a.id, "title": a.title, "due_at": a.due_at.isoformat()}, message="missing_work"))
    return out


def uncertain_grading(session: Session, room: Classroom, settings) -> list[Candidate]:
    n = session.scalar(select(func.count(StudentAnswer.id)).join(Submission, Submission.id == StudentAnswer.submission_id)
                       .join(Assignment, Assignment.id == Submission.assignment_id)
                       .where(Assignment.classroom_id == room.id, StudentAnswer.needs_review.is_(True),
                              StudentAnswer.approved_points.is_(None))) or 0
    if not n:
        return []
    return [Candidate("uncertain_grading", "teacher", f"{n} answers need your review", f"review:{room.id}:{utcnow().date()}",
                      room.id, detail={"answers": n})]


RULES = (grade_changes, persistent_difficulty, class_difficulty, mastery_milestones, missing_work, uncertain_grading)


def evaluate(session: Session, room: Classroom, settings) -> list[Candidate]:
    out: list[Candidate] = []
    for rule in RULES:
        out.extend(rule(session, room, settings))
    return out
