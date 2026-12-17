"""Audit trail. Records references and decisions only: no email bodies, account numbers or SSNs."""

import re
from typing import Any

from sqlalchemy.orm import Session

from intellitech.models import AuditEvent

_SENSITIVE_KEYS = {"body", "text", "content", "ssn", "tin", "account_number", "routing_number", "password", "token"}
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_LONG_DIGITS = re.compile(r"\b\d{9,17}\b")


def redact(value: Any) -> Any:
    """Strip sensitive keys and mask SSN-like or account-like numbers before anything is logged."""
    if isinstance(value, dict):
        return {k: ("[redacted]" if k.lower() in _SENSITIVE_KEYS else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        value = _SSN.sub("***-**-****", value)
        return _LONG_DIGITS.sub(lambda m: "*" * (len(m.group()) - 4) + m.group()[-4:], value)
    return value


def record(
    session: Session,
    tenant_id: str,
    actor: str,
    action: str,
    entity_type: str | None = None,
    entity_id: str | None = None,
    correlation_id: str | None = None,
    **detail: Any,
) -> AuditEvent:
    event = AuditEvent(
        tenant_id=tenant_id,
        actor=actor,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        correlation_id=correlation_id,
        detail=redact(detail),
    )
    session.add(event)
    return event
