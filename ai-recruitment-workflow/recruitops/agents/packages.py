"""Orchestrator's daily package housekeeping: end expired trials and apply downgrades that are due."""

from __future__ import annotations

from recruitops.agents.base import AgentContext, handles


@handles("orchestrator.plan_sweep", "orchestrator")
def plan_sweep(ctx: AgentContext) -> dict:
    from recruitops.saas import apply_due_changes

    return apply_due_changes(ctx.session, ctx.tenant)
