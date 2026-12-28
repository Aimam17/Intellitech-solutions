"""Helpers shared by the staff, insight, portal and management APIs."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.orm import Session

from floorflow import audit, policy
from floorflow import queue as q
from floorflow.auth import Principal, member
from floorflow.config import get_settings
from floorflow.models import Approval, ApprovalStatus, Job, Tenant, utcnow

INSTALLER, ESTIMATOR, MANAGER, OWNER = (member(r) for r in ("installer", "estimator", "manager", "owner"))


def tenant(s: Session, tenant_id: str) -> Tenant:
    t = s.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "organization not found")
    return t


def owned(row, tenant_id: str, what: str):
    if row is None or getattr(row, "tenant_id", None) != tenant_id:
        raise HTTPException(404, f"{what} not found")
    return row


def row_dict(row, *exclude: str) -> dict:
    return {c.name: getattr(row, c.name) for c in row.__table__.columns if c.name not in exclude}


def enqueue(s: Session, tenant_id: str, type_: str, agent: str, key: str | None = None, project_id: str | None = None,
            priority: int | None = None, **payload) -> Job:
    return q.enqueue(s, tenant_id=tenant_id, type=type_, bot=agent, payload=payload, idempotency_key=key, project_id=project_id,
                     **({"priority": priority} if priority is not None else {}))


def human_approval(s: Session, tenant_id: str, action: str, summary: str, p: Principal, payload: dict,
                   project_id: str | None = None) -> Approval:
    """A staff action that is itself the approval (a manager sending a proposal they reviewed): recorded as an approved
    request so the agent's authorization guard sees a human decision, attributed to that person."""
    a = Approval(tenant_id=tenant_id, action=action, summary=summary[:500], payload=payload, status=ApprovalStatus.approved,
                 requested_by="staff", required_role=policy.decide(action, get_settings()).required_role,
                 decided_by=p.email, decided_at=utcnow(), project_id=project_id)
    s.add(a)
    s.flush()
    audit.record(s, tenant_id, p.actor, "approval.approved", "approval", a.id, None, approval_action=action)
    return a


def consumer_tenant(s: Session) -> Tenant:
    """The platform tenant that holds homeowners' own projects (created on first use)."""
    from sqlalchemy import select

    from floorflow.models import CONSUMER_SLUG

    t = s.scalar(select(Tenant).where(Tenant.slug == CONSUMER_SLUG))
    if t is None:
        t = Tenant(name="Homeowners", slug=CONSUMER_SLUG, kind="consumer", modules=[], branding={"display_name": "FloorFlow"})
        s.add(t)
        s.flush()
    return t
