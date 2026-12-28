"""The plan's AI education workforce: one master orchestrator and eight specialized agents (section 01B).

Every job in the queue belongs to exactly one agent (``agent_for``), so per-agent controls, budgets, metrics and
the command center share the same names. Deterministic services do calculations and objective grading; agents
coordinate, draft and explain. Consequential grades stay with the teacher.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Agent:
    name: str
    title: str
    responsibilities: str
    depends_on: tuple[str, ...] = ()


AGENTS: dict[str, Agent] = {a.name: a for a in (
    Agent("orchestrator", "Master orchestrator",
          "Task routing, budgets, execution state, retry policies and approval gates; grade release and LMS sync."),
    Agent("document_processing", "Document processing",
          "PDFs, photos, scans and digital work: extract answers, match student records, flag unreadable content; "
          "ingest approved curriculum.", ("orchestrator",)),
    Agent("grading", "Grading",
          "Answer keys, symbolic math, sandboxed tests and rubric-based drafts: proposed grades and feedback.",
          ("document_processing",)),
    Agent("grading_qa", "Grading QA",
          "Check extraction, marks, partial credit and rubric consistency; send uncertain cases to the teacher; "
          "calibrate confidence against teacher grading.", ("grading",)),
    Agent("analytics", "Performance analytics",
          "Topic mastery evidence, recurring errors, completion and progress.", ("grading_qa",)),
    Agent("assessment_generation", "Assessment generation",
          "Curriculum-aligned practice, answer keys, explanations and rubrics at the teacher's difficulty.",
          ("analytics",)),
    Agent("tutoring", "AI tutoring",
          "Supervised hints, worked examples and practice; restricted during graded work.", ("assessment_generation",)),
    Agent("communication", "Communication",
          "Teacher-approved weekly reports, missing-work reminders, parent messages and milestone notices.",
          ("analytics",)),
    Agent("monitoring", "Monitoring & compliance",
          "Jobs, costs, latency, grading quality, access, retention and incidents.", ("orchestrator",)),
)}

_ROUTES: dict[str, str] = {
    "submission.process": "document_processing",
    "curriculum.": "document_processing",
    "submission.grade": "grading",
    "grading.": "grading",
    "submission.qa": "grading_qa",
    "calibration.": "grading_qa",
    "analytics.": "analytics",
    "assessment.": "assessment_generation",
    "tutor.": "tutoring",
    "notify.": "communication",
    "report.": "communication",
    "message.": "communication",
    "grades.": "orchestrator",
    "lms.": "orchestrator",
    "orchestrator.": "orchestrator",
    "monitoring.": "monitoring",
    "privacy.": "monitoring",
}


def agent_for(job_type: str, fallback: str | None = None) -> str:
    if job_type in _ROUTES:
        return _ROUTES[job_type]
    best = max((p for p in _ROUTES if p.endswith(".") and job_type.startswith(p)), key=len, default=None)
    if best:
        return _ROUTES[best]
    return fallback if fallback in AGENTS else "orchestrator"
