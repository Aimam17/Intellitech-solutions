"""Append-only audit log. Tokens and secrets are stripped before anything is written."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from clipflow.shared.models import AuditLog

_SECRET_KEYS = {"token", "access_token", "refresh_token", "secret", "password", "api_key", "authorization"}
_BEARER = re.compile(r"(?i)bearer\s+[a-z0-9._\-]+")


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("[redacted]" if k.lower() in _SECRET_KEYS else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _BEARER.sub("Bearer [redacted]", value)
    return value


def record(session: Session, actor: str, action: str, ref_type: str | None = None, ref_id: str | None = None,
           **detail: Any) -> AuditLog:
    row = AuditLog(actor=actor, action=action, ref_type=ref_type, ref_id=ref_id, detail=redact(detail))
    session.add(row)
    return row
