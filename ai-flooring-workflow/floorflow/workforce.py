"""The overview's AI flooring workforce: one master orchestrator and nine workers (section 02B).

Every job in the queue belongs to exactly one agent (``agent_for``), so per-agent controls, budgets, metrics and
the command center share the same names. Workers run concurrently when their dependencies permit. Measurement,
geometry and pricing are deterministic services; agents coordinate, interpret images and draft text.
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
          "Workflow routing, job state, permissions, budgets, approvals and retries; moves projects through stages."),
    Agent("space_analysis", "Space analysis",
          "Floor masks, walls, furniture, doors and room boundaries from photos (OpenCV, SAM 2, vision hints).",
          ("orchestrator",)),
    Agent("measurement", "Measurement",
          "Scale from calibrated plans and scans; room dimensions and installation area; flags missing measurements.",
          ("space_analysis",)),
    Agent("modeling", "3D modeling",
          "Editable room geometry and 3D models (glTF) from scans or scaled plans.", ("measurement",)),
    Agent("design", "Design",
          "Applies materials, colors, patterns and direction to photos and the 3D room while preserving the layout.",
          ("space_analysis", "materials")),
    Agent("materials", "Materials",
          "SKU catalog, real dimensions, carton coverage, availability, supplier prices and texture authorization.",
          ("orchestrator",)),
    Agent("cost_estimation", "Cost estimation",
          "Area, waste, cartons, labor, preparation, overhead, markup and tax from the contractor's rate card.",
          ("measurement", "materials")),
    Agent("proposal", "Proposal",
          "Branded proposals with visuals, floor plan, itemized cost, assumptions, exclusions and terms.",
          ("cost_estimation", "design")),
    Agent("contractor_matching", "Contractor matching",
          "Suggests contractors; routes homeowner-authorized requests; records leads, communication and status.",
          ("orchestrator",)),
    Agent("monitoring", "Monitoring",
          "Worker activity, failures, costs, accuracy, lead conversion and project profitability.", ("orchestrator",)),
)}

_ROUTES: dict[str, str] = {
    "capture.": "space_analysis",
    "plan.": "measurement",
    "scan.": "measurement",
    "measurement.": "measurement",
    "model.": "modeling",
    "design.": "design",
    "catalog.": "materials",
    "estimate.": "cost_estimation",
    "proposal.": "proposal",
    "lead.": "contractor_matching",
    "message.": "contractor_matching",
    "notify.": "contractor_matching",
    "project.": "orchestrator",
    "orchestrator.": "orchestrator",
    "monitoring.": "monitoring",
    "privacy.": "monitoring",
    "kpi.": "monitoring",
}


def agent_for(job_type: str, fallback: str | None = None) -> str:
    if job_type in _ROUTES:
        return _ROUTES[job_type]
    best = max((p for p in _ROUTES if p.endswith(".") and job_type.startswith(p)), key=len, default=None)
    if best:
        return _ROUTES[best]
    return fallback if fallback in AGENTS else "orchestrator"
