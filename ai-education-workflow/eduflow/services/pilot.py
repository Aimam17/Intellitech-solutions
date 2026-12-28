"""Pilot acceptance targets and launch gates (section 09), measured from the platform's own records.

| Measure                 | Target                                          | Measured as                                     |
|-------------------------|-------------------------------------------------|-------------------------------------------------|
| Objective grading       | 99%+ validated accuracy                         | deterministic proposals the teacher kept as is  |
| Answer extraction       | 95%+ on supported formats                       | readings the teacher did not have to correct    |
| Rubric scoring          | agreement with independent teacher grading      | exact and within-one agreement, weighted kappa  |
| Time savings            | 50-70% measured reduction                       | review time vs the teacher's stated baseline    |
| Generated assessments   | 95%+ teacher acceptance after review            | accepted / reviewed generated questions         |
| Teacher satisfaction    | 4.5/5 or higher                                 | in-app ratings                                  |
| Uptime                  | 99.9% target                                    | CloudWatch / load balancer health (external)    |
| Student improvement     | against baseline and comparable instruction     | topic change: students who did targeted practice vs. those who did not |

None of these is guaranteed; small pilots give noisy numbers, so each result is reported with its sample size.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from eduflow.models import (
    Assignment,
    DataAgreement,
    Feedback,
    GenerationRequest,
    Incident,
    LearningEvidence,
    StudentAnswer,
    Submission,
    utcnow,
)
from eduflow.services.quality import OBJECTIVE_METHODS

TARGETS = {"objective_accuracy": 0.99, "extraction_accuracy": 0.95, "rubric_within_one": 0.9, "time_savings": 0.5,
           "assessment_acceptance": 0.95, "satisfaction": 4.5}


def _qwk(pairs: list[tuple[int, int]]) -> float | None:
    """Quadratic weighted kappa on integer scores (rubric agreement)."""
    if len(pairs) < 5:
        return None
    lo = min(min(p) for p in pairs)
    hi = max(max(p) for p in pairs)
    k = hi - lo + 1
    if k < 2:
        return 1.0
    obs = [[0] * k for _ in range(k)]
    for a, b in pairs:
        obs[a - lo][b - lo] += 1
    n = len(pairs)
    ra = [sum(row) for row in obs]
    rb = [sum(obs[i][j] for i in range(k)) for j in range(k)]
    num = den = 0.0
    for i in range(k):
        for j in range(k):
            w = (i - j) ** 2 / (k - 1) ** 2
            num += w * obs[i][j]
            den += w * ra[i] * rb[j] / n
    return round(1 - num / den, 3) if den else 1.0


def metrics(session: Session, tenant_id: str) -> dict:
    answers = list(session.scalars(select(StudentAnswer).where(StudentAnswer.tenant_id == tenant_id,
                                                               StudentAnswer.approved_points.is_not(None),
                                                               StudentAnswer.proposed_points.is_not(None))))
    objective = [a for a in answers if a.method in OBJECTIVE_METHODS]
    obj_ok = sum(1 for a in objective if abs(a.approved_points - a.proposed_points) < 1e-6)
    extracted = [a for a in answers if a.extracted_response is not None]
    ext_ok = sum(1 for a in extracted if (a.extracted_response or "").strip() == (a.response or "").strip())
    rubric = [a for a in answers if a.method == "rubric_ai"]
    pairs = [(round(a.proposed_points), round(a.approved_points)) for a in rubric]
    within = sum(1 for p, t in pairs if abs(p - t) <= 1)
    subs = list(session.scalars(select(Submission).join(Assignment, Assignment.id == Submission.assignment_id)
                                .where(Submission.tenant_id == tenant_id, Submission.approved_at.is_not(None),
                                       Assignment.baseline_minutes.is_not(None))))
    baseline = defaultdict(float)
    actual = defaultdict(float)
    for s in subs:
        a = session.get(Assignment, s.assignment_id)
        baseline[a.id] = a.baseline_minutes * 60  # per paper
        actual[a.id] += s.review_seconds
    per_assignment = []
    for aid, b in baseline.items():
        n = sum(1 for s in subs if s.assignment_id == aid)
        per_assignment.append(1 - actual[aid] / (b * n) if b and n else None)
    savings = [x for x in per_assignment if x is not None]
    verdicts = [q.get("verdict") for g in session.scalars(select(GenerationRequest).where(GenerationRequest.tenant_id == tenant_id))
                for q in g.questions or [] if q.get("verdict") in ("accepted", "edited", "rejected")]
    accepted = sum(1 for v in verdicts if v in ("accepted", "edited"))
    sat = session.execute(select(func.avg(Feedback.score), func.count(Feedback.id)).where(Feedback.tenant_id == tenant_id)).one()
    improvement = _improvement(session, tenant_id)

    def rate(ok, n):
        return {"value": round(ok / n, 4) if n else None, "n": n}

    return {
        "objective_accuracy": {**rate(obj_ok, len(objective)), "target": TARGETS["objective_accuracy"]},
        "extraction_accuracy": {**rate(ext_ok, len(extracted)), "target": TARGETS["extraction_accuracy"]},
        "rubric_agreement": {"exact": rate(sum(1 for p, t in pairs if p == t), len(pairs))["value"],
                             "within_one": rate(within, len(pairs))["value"], "weighted_kappa": _qwk(pairs), "n": len(pairs),
                             "target": "agreement with independent teacher grading"},
        "time_savings": {"value": round(sum(savings) / len(savings), 3) if savings else None, "n": len(savings),
                         "target": "0.50-0.70", "how": "review time logged in the dashboard vs the teacher's baseline minutes per paper"},
        "assessment_acceptance": {**rate(accepted, len(verdicts)), "target": TARGETS["assessment_acceptance"]},
        "teacher_satisfaction": {"value": round(float(sat[0]), 2) if sat[0] is not None else None, "n": sat[1],
                                 "target": TARGETS["satisfaction"]},
        "uptime": {"value": None, "target": 0.999, "how": "measured by CloudWatch alarms on the load balancer and services"},
        "student_improvement": improvement,
    }


def _improvement(session: Session, tenant_id: str) -> dict:
    """Topic estimate change over 30 days: students who completed targeted practice on the topic vs. those who did not."""
    now = utcnow()
    since = now - timedelta(days=30)
    practiced = set()
    for a in session.scalars(select(Assignment).where(Assignment.tenant_id == tenant_id, Assignment.source == "generated")):
        for s in session.scalars(select(Submission).where(Submission.assignment_id == a.id, Submission.approved_at.is_not(None))):
            practiced.add(s.student_id)
    groups = {"practiced": [], "comparison": []}
    by_student_topic = defaultdict(list)
    for e in session.scalars(select(LearningEvidence).where(LearningEvidence.tenant_id == tenant_id, LearningEvidence.observed_at >= since)):
        by_student_topic[(e.student_id, e.topic)].append(e)
    for (sid, _), items in by_student_topic.items():
        items.sort(key=lambda e: e.observed_at)
        if len(items) < 4:
            continue
        half = len(items) // 2
        first = sum(e.earned for e in items[:half]) / max(1e-9, sum(e.possible for e in items[:half]))
        last = sum(e.earned for e in items[half:]) / max(1e-9, sum(e.possible for e in items[half:]))
        groups["practiced" if sid in practiced else "comparison"].append(last - first)
    return {k: {"mean_change": round(sum(v) / len(v), 3) if v else None, "n": len(v)} for k, v in groups.items()} | {
        "note": "Observational, not a controlled study; compare with the teacher's usual instruction before drawing conclusions."}


def launch_gates(session: Session, tenant, settings) -> dict:
    m = metrics(session, tenant.id)
    agreements = set(session.scalars(select(DataAgreement.kind).where(DataAgreement.tenant_id == tenant.id)))
    open_incidents = session.scalar(select(func.count(Incident.id)).where(Incident.tenant_id == tenant.id,
                                                                          Incident.status != "resolved")) or 0
    review = (tenant.settings or {}).get("launch_review", {})

    def met(metric, key="value"):
        v = m[metric].get(key)
        return v is not None and v >= TARGETS.get(metric, 0)

    gates = [
        {"gate": "objective_grading_99", "ok": met("objective_accuracy") and m["objective_accuracy"]["n"] >= 100,
         "detail": m["objective_accuracy"]},
        {"gate": "answer_extraction_95", "ok": met("extraction_accuracy") and m["extraction_accuracy"]["n"] >= 100,
         "detail": m["extraction_accuracy"]},
        {"gate": "rubric_agreement", "ok": (m["rubric_agreement"]["within_one"] or 0) >= TARGETS["rubric_within_one"],
         "detail": m["rubric_agreement"]},
        {"gate": "time_savings_50", "ok": (m["time_savings"]["value"] or 0) >= TARGETS["time_savings"], "detail": m["time_savings"]},
        {"gate": "assessment_acceptance_95", "ok": met("assessment_acceptance"), "detail": m["assessment_acceptance"]},
        {"gate": "teacher_satisfaction_4_5", "ok": met("teacher_satisfaction"), "detail": m["teacher_satisfaction"]},
        {"gate": "privacy_agreements", "ok": tenant.kind == "individual" or bool({"dpa", "district_contract"} & agreements),
         "detail": sorted(agreements)},
        {"gate": "no_open_incidents", "ok": open_incidents == 0, "detail": {"open": open_incidents}},
        {"gate": "privacy_security_review", "ok": bool(review.get("privacy_security")), "detail": review.get("privacy_security")},
        {"gate": "accessibility_review", "ok": bool(review.get("accessibility")), "detail": review.get("accessibility")},
        {"gate": "legal_review", "ok": bool(review.get("legal")), "detail": review.get("legal")},
    ]
    return {"ready": all(g["ok"] for g in gates), "gates": gates,
            "note": "Pilot with 5-10 teachers first. Gates show measured evidence and recorded reviews, not guarantees."}
