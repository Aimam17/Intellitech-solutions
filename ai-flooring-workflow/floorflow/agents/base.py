"""Shared runtime for the agents: handler registry and the context each handler receives."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import cached_property
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from floorflow import audit, policy, providers, telemetry, workforce
from floorflow import queue as q
from floorflow.config import Settings
from floorflow.integrations.llm import Usage
from floorflow.models import (
    AgentControl,
    Approval,
    ApprovalStatus,
    Job,
    LlmUsage,
    Notification,
    Project,
    Tenant,
    utcnow,
)

Handler = Callable[["AgentContext"], dict | None]
log = logging.getLogger("floorflow.agents")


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


class BudgetExceeded(q.Reschedule):
    """The company's monthly AI budget is used up: model work waits (preparation only, nothing breaks)."""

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
    def segmenter(self):
        return providers.segmenter_for(self.settings)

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
    def tenant(self) -> Tenant:
        return self.session.get(Tenant, self.tenant_id)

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
        if self.month_spend() >= Decimal(str(self.settings.llm_monthly_budget_usd)):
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

    # ---- tenant-safe lookups ---------------------------------------------------------------------
    def owned(self, model, id_: str | None):
        if not id_:
            return None
        row = self.session.get(model, id_)
        if row is None or getattr(row, "tenant_id", None) != self.tenant_id:  # tenant isolation guard
            return None
        return row

    def project(self, pid: str | None = None) -> Project | None:
        """The job's project. Jobs run in the tenant that owns the project, or in the company's tenant for a
        shared homeowner project (checked against the share)."""
        from floorflow.auth import has_scope

        row = self.session.get(Project, pid or self.payload.get("project_id") or self.job.project_id)
        if row is None:
            return None
        if row.tenant_id == self.tenant_id or has_scope(self.session, self.tenant_id, row, "design"):
            return row
        return None

    def in_project(self, model, id_: str | None):
        """A project-scoped row (room model, capture, design) of a project this job may work on, whichever tenant
        created it; None otherwise."""
        if not id_:
            return None
        row = self.session.get(model, id_)
        if row is None or self.project(row.project_id) is None:
            return None
        return row

    # ---- actions ---------------------------------------------------------------------------------
    def enqueue(self, type: str, agent: str, payload: dict | None = None, *, key: str | None = None,
                project_id: str | None = None, priority: int | None = None, delay_seconds: float = 0) -> Job:
        return q.enqueue(self.session, tenant_id=self.tenant_id, type=type, bot=agent, payload=payload,
                         idempotency_key=key, correlation_id=self.job.correlation_id, parent_id=self.job.id,
                         project_id=project_id if project_id is not None else self.job.project_id,
                         priority=priority if priority is not None else self.job.priority, delay_seconds=delay_seconds)

    def audit(self, action: str, entity_type: str | None = None, entity_id: str | None = None, **detail) -> None:
        audit.record(self.session, self.tenant_id, f"agent:{self.agent}", action, entity_type, entity_id,
                     self.job.correlation_id, **detail)

    def decide(self, action: str, **kwargs) -> policy.Decision:
        d = policy.decide(action, self.settings)
        self.audit("policy.decision", detail_action=action, mode=d.mode.value, reason=d.reason)
        return d

    def request_approval(self, action: str, summary: str, *, payload: dict | None = None,
                         on_approve: dict | None = None, on_reject: dict | None = None,
                         required_role: str = "manager", key: str | None = None,
                         project_id: str | None = None) -> Approval:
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
                                 "correlation_id": self.job.correlation_id, "project_id": self.job.project_id},
                        requested_by=self.agent, required_role=required_role,
                        project_id=project_id or self.job.project_id)
        self.session.add(appr)
        self.session.flush()
        self.audit("approval.requested", "approval", appr.id, approval_action=action)
        return appr

    def require_authorization(self, action: str) -> policy.Decision:
        """Unless policy allows the action outright, it must carry an approved request for exactly this action.
        A forged or replayed job cannot send a proposal or message a customer without a recorded approval."""
        d = policy.decide(action, self.settings)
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

    def notify(self, rule: str, audience: str, title: str, *, key: str, project_id: str | None = None,
               homeowner_id: str | None = None, detail: dict | None = None) -> Notification | None:
        """Record a notification once (dedupe key). Company alerts appear in the command center."""
        existing = self.session.scalar(select(Notification).where(Notification.tenant_id == self.tenant_id,
                                                                  Notification.dedupe_key == key))
        if existing is not None:
            return None
        n = Notification(tenant_id=self.tenant_id, rule=rule, audience=audience, title=title[:300], dedupe_key=key,
                         project_id=project_id, homeowner_id=homeowner_id, detail=detail or {})
        self.session.add(n)
        self.session.flush()
        self.audit("notification.created", "notification", n.id, rule=rule, audience=audience)
        return n

    def now(self) -> datetime:
        return utcnow()
