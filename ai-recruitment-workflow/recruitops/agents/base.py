"""Shared runtime for the agents: handler registry and the context each handler receives."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import cached_property
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from recruitops import audit, policy, providers, telemetry, workforce
from recruitops import queue as q
from recruitops.config import Settings
from recruitops.integrations.llm import Usage
from recruitops.models import (
    AgentControl,
    Application,
    Approval,
    ApprovalStatus,
    Candidate,
    Job,
    LlmUsage,
    Requisition,
    Task,
    Tenant,
    utcnow,
)

Handler = Callable[["AgentContext"], dict | None]
log = logging.getLogger("recruitops.agents")


@dataclass
class HandlerSpec:
    job_type: str
    agent: str
    fn: Handler


REGISTRY: dict[str, HandlerSpec] = {}


def handles(job_type: str, agent: str):
    def deco(fn: Handler) -> Handler:
        if job_type in REGISTRY:
            raise RuntimeError(f"duplicate handler for {job_type}")
        REGISTRY[job_type] = HandlerSpec(job_type, workforce.agent_for(job_type, agent), fn)
        return fn

    return deco


class NotAuthorized(q.PermanentError):
    """An agent tried an action policy does not allow. Recorded in the audit log after rollback."""

    def __init__(self, action: str, reason: str):
        super().__init__(f"{action}: {reason}")
        self.action = action
        self.reason = reason


class PackageBlocked(q.PermanentError):
    """The agency's package does not include the agent that owns this job. Nothing runs; the job is closed."""

    def __init__(self, agent: str, plan: str):
        from recruitops import plans

        need = plans.cheapest_with(agent)
        super().__init__(f"package: the {agent} agent is not in the {plans.package(plan)['title']} package"
                         + (f" (included from {plans.PACKAGES[need]['title']})" if need else ""))
        self.agent = agent


class BudgetExceeded(q.Reschedule):
    """The agency's monthly AI budget is used up: model work waits (preparation only, nothing breaks)."""

    def __init__(self, reason: str = "monthly AI budget reached"):
        super().__init__(3600, reason)


class AgentContext:
    def __init__(self, session: Session, settings: Settings, job: Job):
        self.session = session
        self.settings = settings
        self.job = job
        self.tenant_id = job.tenant_id
        self.payload: dict[str, Any] = job.payload or {}
        self.agent = job.bot

    # ---- adapters ---------------------------------------------------------------------------------
    @cached_property
    def mail(self):
        return providers.mail_for(self.tenant_id, self.settings)

    @cached_property
    def calendar(self):
        return providers.calendar_for(self.tenant_id, self.settings)

    @cached_property
    def llm(self):
        self._check_budget()
        return providers.llm_for(self.settings, on_usage=self._record_usage)

    @cached_property
    def store(self):
        return providers.store_for(self.settings)

    @cached_property
    def billing(self):
        return providers.billing_for(self.settings)

    @cached_property
    def verifier(self):
        return providers.verifier_for(self.settings)

    @cached_property
    def tenant(self) -> Tenant:
        return self.session.get(Tenant, self.tenant_id)

    def ai_budget(self) -> Decimal:
        from recruitops import plans

        return plans.ai_budget(self.tenant, self.settings.llm_monthly_budget_usd)

    def month_spend(self) -> Decimal:
        start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        total = self.session.scalar(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0))
                                    .where(LlmUsage.tenant_id == self.tenant_id, LlmUsage.created_at >= start))
        return Decimal(str(total or 0))

    def month_spend_for_agent(self, agent: str) -> Decimal:
        start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        total = self.session.scalar(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0))
                                    .where(LlmUsage.tenant_id == self.tenant_id, LlmUsage.bot == agent,
                                           LlmUsage.created_at >= start))
        return Decimal(str(total or 0))

    def _check_budget(self) -> None:
        if self.month_spend() >= self.ai_budget():
            # Logged, not audited: the job's writes roll back when it is rescheduled.
            log.warning("tenant %s reached its monthly AI budget (%s USD); model work paused", self.tenant_id,
                        self.month_spend())
            raise BudgetExceeded()
        control = self.session.scalar(select(AgentControl).where(AgentControl.tenant_id == self.tenant_id,
                                                                 AgentControl.agent == self.agent))
        if control is not None and control.monthly_budget_usd is not None \
                and self.month_spend_for_agent(self.agent) >= control.monthly_budget_usd:
            log.warning("tenant %s: agent %s reached its monthly AI cap", self.tenant_id, self.agent)
            raise BudgetExceeded(f"{self.agent} agent's monthly AI cap reached")

    def _record_usage(self, provider: str, purpose: str, usage: Usage) -> None:
        cost = (Decimal(usage.input_tokens) * Decimal(str(self.settings.llm_input_cost_per_mtok))
                + Decimal(usage.output_tokens) * Decimal(str(self.settings.llm_output_cost_per_mtok))) / Decimal(1_000_000)
        self.session.add(LlmUsage(tenant_id=self.tenant_id, bot=self.agent, purpose=purpose, model=usage.model,
                                  input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                                  cost_usd=cost.quantize(Decimal("0.00001"))))
        telemetry.llm_used(self.agent, purpose, usage.model, usage.input_tokens, usage.output_tokens, float(cost))
        self._warn_at_80_percent()

    def _warn_at_80_percent(self) -> None:
        """Tell the owner once a month when 80% of the AI budget is used; at 100% model work waits."""
        self.session.flush()
        budget = self.ai_budget()
        if budget <= 0 or self.month_spend() < budget * Decimal("0.8"):
            return
        title = f"AI budget 80% used ({date.today():%Y-%m})"
        exists = self.session.scalar(select(Task.id).where(Task.tenant_id == self.tenant_id, Task.kind == "ai_budget",
                                                           Task.title == title))
        if exists is None:
            self.session.add(Task(tenant_id=self.tenant_id, kind="ai_budget", title=title,
                                  detail={"budget_usd": str(budget), "spent_usd": str(self.month_spend())}))

    # ---- tenant-safe lookups ---------------------------------------------------------------------
    def owned(self, model, id_: str | None):
        if not id_:
            return None
        row = self.session.get(model, id_)
        if row is None or getattr(row, "tenant_id", None) != self.tenant_id:  # tenant isolation guard
            return None
        return row

    def candidate(self, cid: str | None = None) -> Candidate | None:
        return self.owned(Candidate, cid or self.payload.get("candidate_id") or self.job.candidate_id)

    def application(self, aid: str | None = None) -> Application | None:
        return self.owned(Application, aid or self.payload.get("application_id"))

    def requisition(self, rid: str | None) -> Requisition | None:
        return self.owned(Requisition, rid)

    # ---- actions ---------------------------------------------------------------------------------
    def enqueue(self, type: str, agent: str, payload: dict | None = None, *, key: str | None = None,
                candidate_id: str | None = None, priority: int | None = None, delay_seconds: float = 0) -> Job:
        return q.enqueue(self.session, tenant_id=self.tenant_id, type=type, bot=agent, payload=payload,
                         idempotency_key=key, correlation_id=self.job.correlation_id, parent_id=self.job.id,
                         candidate_id=candidate_id if candidate_id is not None else self.job.candidate_id,
                         priority=priority if priority is not None else self.job.priority, delay_seconds=delay_seconds)

    def audit(self, action: str, entity_type: str | None = None, entity_id: str | None = None, **detail) -> None:
        audit.record(self.session, self.tenant_id, f"agent:{self.agent}", action, entity_type, entity_id,
                     self.job.correlation_id, **detail)

    def decide(self, action: str, **kwargs) -> policy.Decision:
        d = policy.decide(action, self.settings, **kwargs)
        self.audit("policy.decision", detail_action=action, mode=d.mode.value, reason=d.reason)
        return d

    def request_approval(self, action: str, summary: str, *, payload: dict | None = None,
                         on_approve: dict | None = None, on_reject: dict | None = None,
                         required_role: str = "recruiter", key: str | None = None) -> Approval:
        """Queue an item for a person. ``on_approve`` {type, agent, payload} runs only after approval and gets
        ``approval_id`` in its payload."""
        if key:
            existing = self.session.scalar(select(Approval).where(Approval.tenant_id == self.tenant_id,
                                                                  Approval.dedupe_key == key))
            if existing:
                return existing
        spec = lambda s: s and {"type": s["type"], "bot": s["agent"], "payload": s.get("payload", {})}  # noqa: E731
        appr = Approval(tenant_id=self.tenant_id, job_id=self.job.id, action=action, dedupe_key=key, summary=summary,
                        payload={**(payload or {}), "on_approve": spec(on_approve), "on_reject": spec(on_reject),
                                 "correlation_id": self.job.correlation_id, "candidate_id": self.job.candidate_id},
                        requested_by=self.agent, required_role=required_role)
        self.session.add(appr)
        self.session.flush()
        self.audit("approval.requested", "approval", appr.id, approval_action=action)
        return appr

    def require_authorization(self, action: str, **policy_kwargs) -> policy.Decision:
        """Unless policy allows the action outright, it must carry an approved request for exactly this action.
        A forged or replayed job cannot send, submit or bill anything without a recorded human approval."""
        d = policy.decide(action, self.settings, **policy_kwargs)
        if d.agent_may_execute:
            return d
        if d.mode in (policy.Mode.FORBIDDEN, policy.Mode.HUMAN_ONLY):
            raise NotAuthorized(action, f"{d.mode.value}: {d.reason}")
        approval_id = self.payload.get("approval_id")
        appr = self.session.get(Approval, approval_id) if approval_id else None
        if (appr is None or appr.tenant_id != self.tenant_id or appr.status != ApprovalStatus.approved
                or appr.action != action):
            raise NotAuthorized(action, "requires an approved request; none found")
        return d

    def create_task(self, kind: str, title: str, *, candidate_id: str | None = None, application_id: str | None = None,
                    assignee: str | None = None, due: date | None = None, detail: dict | None = None) -> Task:
        task = Task(tenant_id=self.tenant_id, candidate_id=candidate_id or self.job.candidate_id,
                    application_id=application_id, kind=kind, title=title[:300], assignee=assignee, due_date=due,
                    detail=detail or {})
        self.session.add(task)
        self.session.flush()
        self.audit("task.created", "task", task.id, kind=kind)
        return task

    def now(self) -> datetime:
        return utcnow()
