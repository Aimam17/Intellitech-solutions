"""The nine-agent workforce from the workflow overview: one master orchestrator and eight specialized workers.

Every job in the queue belongs to exactly one of these agents (``agent_for``), so per-agent controls, budgets,
metrics and the command center all use the same names. The orchestrator itself is the queue, the policy table and
the approval flow (queue.py, policy.py, approvals.py, pipeline.py); the jobs it owns directly are the ones that
move money or terms once a person has approved them.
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
          "Delegation, workflow state, budgets, permissions, retries, approvals and reporting."),
    Agent("discovery", "Business discovery",
          "Find hiring companies and open requisitions; prioritize prospects using documented hiring signals.",
          ("orchestrator",)),
    Agent("sourcing", "Candidate sourcing",
          "Search authorized sources, parse profiles, deduplicate records and capture preferences.", ("orchestrator",)),
    Agent("qualification", "Qualification",
          "Map job requirements to documented skills and experience; surface evidence and gaps.", ("sourcing",)),
    Agent("assessment", "Technical assessment",
          "Coordinate accessible job-relevant tests and summarize results for reviewers.", ("qualification",)),
    Agent("verification", "Verification",
          "Coordinate consent-based credential, employment and background checks; flag discrepancies for review.",
          ("qualification",)),
    Agent("communication", "Communication",
          "Prepare approved outreach, follow-ups, updates and opt-out management.", ("orchestrator",)),
    Agent("interview", "Interview coordination",
          "Calendar scheduling, invitations, rescheduling and authorized feedback summaries.", ("assessment",)),
    Agent("monitoring", "Monitoring & analytics",
          "Track workflow health, cost, funnel conversion, placements, revenue and fairness indicators.",
          ("orchestrator",)),
)}

# Job-type prefix (or exact type) -> agent. Most specific match wins.
_ROUTES: dict[str, str] = {
    "discovery.": "discovery",
    "sourcing.": "sourcing",
    "document.": "sourcing",  # parsing profiles and résumés
    "requisition.draft_criteria": "qualification",  # mapping a job's requirements
    "qualification.": "qualification",
    "assessment.": "assessment",
    "verification.": "verification",
    "communication.": "communication",
    "submission.": "communication",  # delivering approved profiles to the employer
    "compliance.ai_notice": "communication",
    "compliance.adverse_explanation": "communication",
    "followup.": "communication",
    "careerai.": "communication",  # advice to CareerAI subscribers, kept apart from recruiting
    "interview.": "interview",
    "monitoring.": "monitoring",
    "compliance.": "monitoring",  # retention sweep, fairness monitoring
    "placement.": "orchestrator",
    "employer.": "orchestrator",
    "billing.": "orchestrator",
    "orchestrator.": "orchestrator",
}


def agent_for(job_type: str, fallback: str | None = None) -> str:
    """The agent that owns a job type. Unknown types go to the orchestrator (or the caller's fallback if it names
    one of the nine agents)."""
    if job_type in _ROUTES:
        return _ROUTES[job_type]
    best = max((p for p in _ROUTES if p.endswith(".") and job_type.startswith(p)), key=len, default=None)
    if best:
        return _ROUTES[best]
    return fallback if fallback in AGENTS else "orchestrator"
