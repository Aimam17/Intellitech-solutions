"""Shared runtime for the agents: handler registry and the context each handler receives.

The master publishing director is this runtime plus the worker and scheduler: it routes jobs to agents, enforces
policy and budgets, deduplicates with idempotency keys, retries with backoff, dead-letters what keeps failing and
raises approvals and tasks for people.
"""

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

from ebookflow import audit, policy, providers
from ebookflow import queue as q
from ebookflow.config import Settings
from ebookflow.models import Approval, ApprovalStatus, Job, Spend, Story, Task, Tenant, utcnow

Handler = Callable[["AgentContext"], dict | None]
log = logging.getLogger("ebookflow.agents")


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
        REGISTRY[job_type] = HandlerSpec(job_type, agent, fn)
        return fn

    return deco


class NotAuthorized(q.PermanentError):
    def __init__(self, action: str, reason: str):
        super().__init__(f"{action}: {reason}")
        self.action = action
        self.reason = reason


class BudgetExceeded(q.Reschedule):
    """A spending cap was reached: paid work waits (nothing breaks) until the cap resets or a person raises it."""

    def __init__(self, what: str):
        super().__init__(3600, f"budget reached: {what}")


class StoryBudgetExceeded(q.PermanentError):
    """The story package would cost more than its cap: stop and ask a person rather than keep spending."""


def month_start() -> datetime:
    return utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def agent_month_spend(session: Session, tenant_id: str, agent: str) -> Decimal:
    total = session.scalar(select(func.coalesce(func.sum(Spend.cost_usd), 0)).where(
        Spend.tenant_id == tenant_id, Spend.agent == agent, Spend.created_at >= month_start()))
    return Decimal(str(total or 0))


def story_spend(session: Session, story_id: str) -> Decimal:
    total = session.scalar(select(func.coalesce(func.sum(Spend.cost_usd), 0)).where(Spend.story_id == story_id))
    return Decimal(str(total or 0))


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
    def llm(self):
        self.check_budget()
        return providers.llm_for(self.settings, on_usage=self._record_llm)

    @cached_property
    def images(self):
        self.check_budget()
        return providers.images_for(self.settings)

    @cached_property
    def tts(self):
        self.check_budget()
        return providers.tts_for(self.settings)

    @cached_property
    def store(self):
        return providers.store_for(self.settings)

    @cached_property
    def shopify(self):
        return providers.shopify_for(self.settings)

    @cached_property
    def printer(self):
        return providers.printer_for(self.settings)

    @cached_property
    def mailer(self):
        return providers.mailer_for(self.settings)

    @cached_property
    def tenant(self) -> Tenant:
        return self.session.get(Tenant, self.tenant_id)

    # ---- budgets ---------------------------------------------------------------------------------
    def check_budget(self, upcoming_usd: Decimal | float = 0) -> None:
        cap = self.settings.agent_budget(self.agent)
        if cap is not None and agent_month_spend(self.session, self.tenant_id, self.agent) + Decimal(str(upcoming_usd)) > Decimal(str(cap)):
            log.warning("agent %s reached its monthly budget (%s USD) for tenant %s", self.agent, cap, self.tenant_id)
            raise BudgetExceeded(f"{self.agent} monthly cap {cap} USD")
        story = self.story()
        if story is not None:
            limit = min(Decimal(str(story.budget_usd)), Decimal(str(self.settings.story_budget_usd)))
            if story_spend(self.session, story.id) + Decimal(str(upcoming_usd)) > limit:
                raise StoryBudgetExceeded(f"story {story.slug} would exceed its {limit} USD budget")

    def spend(self, provider: str, purpose: str, cost_usd: Decimal | float, units: float = 0,
              story_id: str | None = None) -> None:
        self.session.add(Spend(tenant_id=self.tenant_id, agent=self.agent, story_id=story_id or self.job.story_id,
                               provider=provider, purpose=purpose, units=units,
                               cost_usd=Decimal(str(cost_usd)).quantize(Decimal("0.00001"))))
        self.session.flush()

    def _record_llm(self, provider: str, purpose: str, usage) -> None:
        cost = (Decimal(usage.input_tokens) * Decimal(str(self.settings.llm_input_cost_per_mtok))
                + Decimal(usage.output_tokens) * Decimal(str(self.settings.llm_output_cost_per_mtok))) / Decimal(1_000_000)
        self.spend(provider, purpose, cost, usage.input_tokens + usage.output_tokens)

    # ---- tenant-safe lookups ---------------------------------------------------------------------
    def owned(self, model, id_: str | None):
        if not id_:
            return None
        row = self.session.get(model, id_)
        if row is None or getattr(row, "tenant_id", None) != self.tenant_id:
            return None
        return row

    def story(self, sid: str | None = None) -> Story | None:
        return self.owned(Story, sid or self.payload.get("story_id") or self.job.story_id)

    # ---- actions ---------------------------------------------------------------------------------
    def enqueue(self, type: str, agent: str, payload: dict | None = None, *, key: str | None = None,
                story_id: str | None = None, priority: int | None = None, delay_seconds: float = 0) -> Job:
        return q.enqueue(self.session, tenant_id=self.tenant_id, type=type, bot=agent, payload=payload,
                         idempotency_key=key, correlation_id=self.job.correlation_id, parent_id=self.job.id,
                         story_id=story_id if story_id is not None else self.job.story_id,
                         priority=priority if priority is not None else self.job.priority, delay_seconds=delay_seconds)

    def audit(self, action: str, entity_type: str | None = None, entity_id: str | None = None, **detail) -> None:
        audit.record(self.session, self.tenant_id, f"agent:{self.agent}", action, entity_type, entity_id,
                     self.job.correlation_id, **detail)

    def request_approval(self, action: str, summary: str, *, payload: dict | None = None,
                         on_approve: dict | None = None, amount_usd: Decimal | None = None,
                         required_role: str | None = None, key: str | None = None) -> Approval:
        """Queue an item for a person. ``on_approve`` {type, agent, payload} runs only after approval."""
        if key:
            existing = self.session.scalar(select(Approval).where(Approval.tenant_id == self.tenant_id,
                                                                  Approval.dedupe_key == key))
            if existing:
                return existing
        role = required_role or policy.decide(action, self.settings).required_role
        spec = on_approve and {"type": on_approve["type"], "bot": on_approve["agent"],
                               "payload": on_approve.get("payload", {})}
        appr = Approval(tenant_id=self.tenant_id, job_id=self.job.id, action=action, dedupe_key=key, summary=summary,
                        payload={**(payload or {}), "on_approve": spec, "correlation_id": self.job.correlation_id,
                                 "story_id": self.job.story_id},
                        amount_usd=amount_usd, requested_by=f"agent:{self.agent}", required_role=role)
        self.session.add(appr)
        self.session.flush()
        self.audit("approval.requested", "approval", appr.id, approval_action=action)
        return appr

    def require_authorization(self, action: str, **policy_kwargs) -> policy.Decision:
        """Unless policy allows the action outright, the job must carry an approved request for exactly this action."""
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

    def create_task(self, kind: str, title: str, *, story_id: str | None = None, assignee: str | None = None,
                    due: date | None = None, detail: dict | None = None) -> Task:
        task = Task(tenant_id=self.tenant_id, story_id=story_id or self.job.story_id, kind=kind, title=title[:300],
                    assignee=assignee, due_date=due, detail=detail or {})
        self.session.add(task)
        self.session.flush()
        self.audit("task.created", "task", task.id, kind=kind)
        return task

    def now(self) -> datetime:
        return utcnow()
