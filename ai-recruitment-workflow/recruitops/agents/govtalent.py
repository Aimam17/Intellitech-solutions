"""GovTalent agent (Scale, or the GovTalent add-on): screen the talent pool against a labour category.

It applies the deterministic LCAT checklist (recruitops/govcon.py) to every candidate with recorded facts: only
recruiter-confirmed facts count, a stated clearance is "unverified", and clearance is never inferred. Results are
listed in neutral order (by name) for a recruiter to review, never ranked.
"""

from __future__ import annotations

from sqlalchemy import select

from recruitops import govcon
from recruitops.agents.base import AgentContext, handles
from recruitops.models import Candidate, CandidateFact, Lcat


@handles("govcon.screen_pool", "govtalent")
def screen_pool(ctx: AgentContext) -> dict:
    lcat = ctx.owned(Lcat, ctx.payload["lcat_id"])
    if lcat is None:
        return {"skipped": "labour category not found"}
    ids = set(ctx.session.scalars(select(CandidateFact.candidate_id).where(CandidateFact.tenant_id == ctx.tenant_id)))
    rows = []
    for c in ctx.session.scalars(select(Candidate).where(Candidate.id.in_(ids), Candidate.anonymized_at.is_(None))
                                 .order_by(Candidate.last_name, Candidate.first_name)):
        out = govcon.qualify(ctx.session, c, lcat)
        rows.append({"candidate_id": c.id, "overall": out["overall"], "checks": out["checks"]})
    ctx.audit("govcon.pool_screened", "lcat", lcat.id, candidates=len(rows))
    return {"lcat": lcat.code, "order": "by name, not ranked", "candidates": rows,
            "counts": {k: sum(1 for r in rows if r["overall"] == k) for k in ("qualified", "pending_verification", "not_qualified")}}
