"""Human decisions on review-queue items."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from recruitops import audit
from recruitops import queue as q
from recruitops.models import Approval, ApprovalStatus, utcnow


class ApprovalError(Exception):
    pass


def decide(session: Session, approval: Approval, *, approve: bool, decided_by: str, note: str | None = None,
           overrides: dict[str, Any] | None = None) -> Approval:
    if approval.status != ApprovalStatus.pending:
        raise ApprovalError(f"approval already {approval.status.value}")
    if not decided_by or not decided_by.strip():
        raise ApprovalError("decided_by is required")
    approval.status = ApprovalStatus.approved if approve else ApprovalStatus.rejected
    approval.decided_by = decided_by.strip()
    approval.decided_at = utcnow()
    approval.note = note
    audit.record(session, approval.tenant_id, f"user:{approval.decided_by}",
                 "approval.approved" if approve else "approval.rejected", "approval", approval.id,
                 approval.payload.get("correlation_id"), approval_action=approval.action, note=note)

    spec = approval.payload.get("on_approve" if approve else "on_reject")
    if spec:
        payload = {**spec.get("payload", {}), **(overrides or {}), "approval_id": approval.id}
        q.enqueue(
            session,
            tenant_id=approval.tenant_id,
            type=spec["type"],
            bot=spec["bot"],
            payload=payload,
            idempotency_key=f"approval:{approval.id}:{'yes' if approve else 'no'}",
            correlation_id=approval.payload.get("correlation_id"),
            parent_id=approval.job_id,
            candidate_id=approval.payload.get("candidate_id"),
            priority=3,
        )
    return approval
