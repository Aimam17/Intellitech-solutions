"""Security helpers: secret redaction, API-key and bearer-token checks, HMAC signatures."""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Any

from fastapi import Header, HTTPException

from clipflow.shared.config import get_settings

_SECRET_KEYS = {"token", "access_token", "refresh_token", "secret", "password", "api_key", "authorization", "authkey"}
_BEARER = re.compile(r"(?i)bearer\s+[a-z0-9._\-]+")


def redact(value: Any) -> Any:
    """Strip secrets before anything is logged or stored in the audit trail."""
    if isinstance(value, dict):
        return {k: ("[redacted]" if k.lower() in _SECRET_KEYS else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _BEARER.sub("Bearer [redacted]", value)
    return value


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = get_settings().api_key
    if expected and not (x_api_key and hmac.compare_digest(x_api_key, expected)):
        raise HTTPException(401, "invalid API key")


def require_gpu_agent(authorization: str | None = Header(default=None)) -> None:
    """GPU agents authenticate with a bearer token; they never receive database or platform credentials."""
    expected = get_settings().gpu_agent_token
    if not expected:
        raise HTTPException(503, "GPU agent access is not configured")
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "invalid agent token")


def hmac_sha256(secret: str, payload: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def verify_hmac(secret: str, payload: bytes, signature: str) -> bool:
    return hmac.compare_digest(hmac_sha256(secret, payload), signature or "")
