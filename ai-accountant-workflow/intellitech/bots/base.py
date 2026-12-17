"""Shared runtime for the six workers: handler registry and the context each handler receives."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import cached_property
from typing import Any

from sqlalchemy.orm import Session

from intellitech import audit, policy, providers
from intellitech import queue as q
from intellitech.config import Settings
from intellitech.integrations.llm import Usage
from intellitech.models import Approval, ApprovalStatus, Client, FollowUpTask, Job, LlmUsage

Handler = Callable[["BotContext"], dict | None]


@dataclass
class HandlerSpec:
    job_type: str
    bot: str
    fn: Handler


REGISTRY: dict[str, HandlerSpec] = {}


def handles(job_type: str, bot: str):
    def deco(fn: Handler) -> Handler:
        if job_type in REGISTRY:
            raise RuntimeError(f"duplicate handler for {job_type}")
        REGISTRY[job_type] = HandlerSpec(job_type, bot, fn)
        return fn

    return deco


class NotAuthorized(q.PermanentError):
    """Raised when a bot tries an action policy does not allow. The worker records it in the audit log
    after rolling back the handler's writes, so blocked attempts are never lost."""

    def __init__(self, action: str, reason: str):
        super().__init__(f"{action}: {reason}")
        self.action = action
        self.reason = reason


class BotContext:
    def __init__(self, session: Session, settings: Settings, job: Job):
        self.session = session
        self.settings = settings
        self.job = job
        self.tenant_id = job.tenant_id
        self.payload: dict[str, Any] = job.payload or {}
        self.bot = job.bot

    # ---- adapters ---------------------------------------------------------------------------
    @cached_property
    def mail(self):
        return providers.mail_for(self.tenant_id, self.settings)

    @cached_property
    def calendar(self):
        return providers.calendar_for(self.tenant_id, self.settings)

    @cached_property
    def llm(self):
        return providers.llm_for(self.settings, self.bot, on_usage=self._record_usage)

    @cached_property
    def ledger(self):
        return providers.ledger_for(self.tenant_id, self.settings)

    @cached_property
    def store(self):
        return providers.store_for(self.settings)

    def _record_usage(self, bot: str, purpose: str, usage: Usage) -> None:
        cost = (Decimal(usage.input_tokens) * Decimal(str(self.settings.llm_input_cost_per_mtok))
                + Decimal(usage.output_tokens) * Decimal(str(self.settings.llm_output_cost_per_mtok))) / Decimal(1_000_000)
        self.session.add(LlmUsage(tenant_id=self.tenant_id, bot=bot, purpose=purpose, model=usage.model,
                                  input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                                  cost_usd=cost.quantize(Decimal("0.00001"))))

    # ---- helpers ----------------------------------------------------------------------------
    def client(self, client_id: str | None) -> Client | None:
        if not client_id:
            return None
        c = self.session.get(Client, client_id)
        if c is None or c.tenant_id != self.tenant_id:  # tenant isolation guard
            return None
        return c

    def enqueue(self, type: str, bot: str, payload: dict | None = None, *, key: str | None = None,
                client_id: str | None = None, priority: int | None = None, delay_seconds: float = 0,
                correlation_id: str | None = None) -> Job:
        return q.enqueue(
            self.session,
            tenant_id=self.tenant_id,
            type=type,
            bot=bot,
            payload=payload,
            idempotency_key=key,
            correlation_id=correlation_id or self.job.correlation_id,
            parent_id=self.job.id,
            client_id=client_id if client_id is not None else self.job.client_id,
            priority=priority if priority is not None else self.job.priority,
            delay_seconds=delay_seconds,
        )

    def audit(self, action: str, entity_type: str | None = None, entity_id: str | None = None, **detail) -> None:
        audit.record(self.session, self.tenant_id, f"bot:{self.bot}", action, entity_type, entity_id,
                     self.job.correlation_id, **detail)

    def decide(self, action: str, **kwargs) -> policy.Decision:
        d = policy.decide(action, self.settings, **kwargs)
        self.audit("policy.decision", detail_action=action, mode=d.mode.value, reason=d.reason)
        return d

    def request_approval(self, action: str, summary: str, *, payload: dict | None = None,
                         on_approve: dict | None = None, on_reject: dict | None = None,
                         required_role: str = "accountant", key: str | None = None) -> Approval:
        """Put an item in the human review queue. ``on_approve`` is a job spec {type, bot, payload}
        that runs only after a person approves; it receives ``approval_id`` in its payload."""
        if key:
            existing = (self.session.query(Approval)
                        .filter(Approval.tenant_id == self.tenant_id, Approval.dedupe_key == key)
                        .first())
            if existing:
                return existing
        appr = Approval(
            tenant_id=self.tenant_id,
            job_id=self.job.id,
            action=action,
            dedupe_key=key,
            summary=summary,
            payload={**(payload or {}), "on_approve": on_approve, "on_reject": on_reject,
                     "correlation_id": self.job.correlation_id, "client_id": self.job.client_id},
            requested_by=self.bot,
            required_role=required_role,
        )
        self.session.add(appr)
        self.session.flush()
        self.audit("approval.requested", "approval", appr.id, approval_action=action)
        return appr

    def require_authorization(self, action: str, **policy_kwargs) -> policy.Decision:
        """Block execution unless policy allows it outright or a matching approval was granted.

        This is the unauthorized-action guard: a job that sends, posts or changes records calls this
        first, so even a forged or replayed job cannot act without a recorded human approval."""
        d = policy.decide(action, self.settings, **policy_kwargs)
        if d.bot_may_execute:
            return d
        if d.mode in (policy.Mode.FORBIDDEN, policy.Mode.PROFESSIONAL_ONLY):
            raise NotAuthorized(action, f"{d.mode.value}: {d.reason}")
        approval_id = self.payload.get("approval_id")
        appr = self.session.get(Approval, approval_id) if approval_id else None
        if (appr is None or appr.tenant_id != self.tenant_id or appr.status != ApprovalStatus.approved
                or appr.action != action):
            raise NotAuthorized(action, "requires an approved request; none found")
        return d

    def create_task(self, kind: str, title: str, *, client_id: str | None = None, assignee: str | None = None,
                    due: date | None = None, detail: dict | None = None) -> FollowUpTask:
        task = FollowUpTask(tenant_id=self.tenant_id, client_id=client_id or self.job.client_id, kind=kind,
                            title=title, assignee=assignee, due_date=due, detail=detail or {})
        self.session.add(task)
        self.session.flush()
        self.audit("task.created", "task", task.id, kind=kind)
        return task
