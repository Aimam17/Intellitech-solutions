"""Weekly and semester progress reports (section 04: student and parent reporting).

The facts come from approved grades and evidence only. The model writes a short, encouraging narrative from those
facts, with the student referred to as [STUDENT]; the name is filled in afterwards. Reports stay drafts until the
teacher approves them; only then do students and parents see them, in their language (English or Spanish).
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from eduflow.models import Assignment, LearningGap, Submission, utcnow
from eduflow.services import analytics

LABELS = {
    "en": {"subject": "Progress report: {room} ({period})", "grade": "Current grade", "change": "Change",
           "completed": "Completed", "practice": "Practice completed", "strengths": "Strengths", "focus": "Focus next",
           "note": "Prepared with AI assistance and reviewed by the teacher."},
    "es": {"subject": "Informe de progreso: {room} ({period})", "grade": "Calificación actual", "change": "Cambio",
           "completed": "Completadas", "practice": "Práctica completada", "strengths": "Fortalezas", "focus": "Próximo enfoque",
           "note": "Preparado con ayuda de IA y revisado por el maestro."},
}


def period_for(kind: str, now=None) -> str:
    now = now or utcnow()
    if kind == "semester":
        return f"{now.year}-S{1 if now.month <= 6 else 2}"
    return now.strftime("%G-W%V")


def facts(session: Session, student, room, settings, kind: str = "weekly") -> dict:
    profile = analytics.student_profile(session, student, room.id, settings)
    since = utcnow() - timedelta(days=7 if kind == "weekly" else 180)
    recent = [{"title": a.title, "score": s.approved_score, "out_of": a.total_points}
              for s, a in session.execute(select(Submission, Assignment).join(Assignment, Assignment.id == Submission.assignment_id)
                                          .where(Submission.student_id == student.id, Assignment.classroom_id == room.id,
                                                 Submission.released_at.is_not(None), Submission.released_at >= since)).all()]
    m = profile["mastery"]
    scored = [(v["estimate"], t) for t, v in m.items() if v["estimate"] is not None]
    gaps = [g.topic for g in session.scalars(select(LearningGap).where(LearningGap.student_id == student.id,
                                                                     LearningGap.classroom_id == room.id, LearningGap.status != "closed"))]
    return {"subject": room.subject, "grade_level": room.grade_level, "period_kind": kind,
            "current_grade": profile["current_grade"], "change_points": profile["change_points"],
            "completed": profile["completed"], "assigned": profile["assigned"], "practice_completed": profile["practice_completed"],
            "recent": recent, "strengths": [t for e, t in sorted(scored, reverse=True) if e >= 0.75][:3],
            "focus": gaps[:3] or [t for e, t in sorted(scored) if e < 0.75][:2]}


def render(report, student, room, locale: str = "en") -> tuple[str, str]:
    L = LABELS.get(locale, LABELS["en"])
    c = report.content
    lines = [f"{student.first_name},", "", (report.narrative or "").replace("[STUDENT]", student.first_name), "",
             f"{L['grade']}: {c.get('current_grade') if c.get('current_grade') is not None else '-'}%"]
    if c.get("change_points") is not None:
        lines.append(f"{L['change']}: {c['change_points']:+} pts")
    lines += [f"{L['completed']}: {c.get('completed', 0)}/{c.get('assigned', 0)}", f"{L['practice']}: {c.get('practice_completed', 0)}"]
    if c.get("strengths"):
        lines.append(f"{L['strengths']}: {', '.join(c['strengths'])}")
    if c.get("focus"):
        lines.append(f"{L['focus']}: {', '.join(c['focus'])}")
    lines += ["", L["note"]]
    return L["subject"].format(room=room.name, period=report.period), "\n".join(lines)
