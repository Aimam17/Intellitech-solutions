"""Append-only audit log. Secrets are stripped (security.redact) before anything is written."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from clipflow.shared.models import AuditLog
from clipflow.shared.security import redact


def record(session: Session, actor: str, action: str, ref_type: str | None = None, ref_id: str | None = None,
           **detail: Any) -> AuditLog:
    row = AuditLog(actor=actor, action=action, ref_type=ref_type, ref_id=ref_id, detail=redact(detail))
    session.add(row)
    return row
