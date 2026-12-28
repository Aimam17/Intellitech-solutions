"""Helpers shared by the staff, insight, portal and management APIs."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.orm import Session

from eduflow import audit, policy
from eduflow import queue as q
from eduflow.auth import Principal, member
from eduflow.config import get_settings
from eduflow.models import Approval, ApprovalStatus, Job, Tenant, utcnow

TEACHER, SCHOOL_ADMIN, DISTRICT_ADMIN, OWNER = (member(r) for r in ("teacher", "school_admin", "district_admin", "owner"))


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


def enqueue(s: Session, tenant_id: str, type_: str, agent: str, key: str | None = None, student_id: str | None = None,
            priority: int | None = None, **payload) -> Job:
    return q.enqueue(s, tenant_id=tenant_id, type=type_, bot=agent, payload=payload, idempotency_key=key, student_id=student_id,
                     **({"priority": priority} if priority is not None else {}))


def human_approval(s: Session, tenant_id: str, action: str, summary: str, p: Principal, payload: dict,
                   classroom_id: str | None = None) -> Approval:
    """A staff action that is itself the approval (a teacher releasing grades they reviewed): recorded as an approved
    request so the agent's authorization guard sees a human decision, attributed to that person."""
    a = Approval(tenant_id=tenant_id, action=action, summary=summary[:500], payload=payload, status=ApprovalStatus.approved,
                 requested_by="staff", required_role=policy.decide(action, get_settings()).required_role,
                 decided_by=p.email, decided_at=utcnow(), classroom_id=classroom_id)
    s.add(a)
    s.flush()
    audit.record(s, tenant_id, p.actor, "approval.approved", "approval", a.id, None, approval_action=action)
    return a
