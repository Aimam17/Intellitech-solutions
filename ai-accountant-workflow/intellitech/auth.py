"""Who is calling, and what may they do for this firm.

Identity comes from single sign-on. In production, oauth2-proxy sits in front of the API, enforces the firm's
Google Workspace or Entra ID login (with MFA required by the identity provider) and forwards the verified email
in ``X-Forwarded-Email``. The proxy also sends ``X-Proxy-Secret``, a value only it and the API know, so a
request that reaches the API any other way cannot claim an identity.

Authorization comes from ``memberships``: each email has one role per firm. Roles are ranked, and a person
may do anything a lower role may do. Approvals record the signed-in person, never a name typed into a form,
and need at least the role that the policy names for that action.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from intellitech.config import Settings, get_settings
from intellitech.db import get_session
from intellitech.models import Membership

ROLES = ["viewer", "staff", "accountant", "cpa", "owner"]
_RANK = {r: i for i, r in enumerate(ROLES)}
# Policy roles that are not membership roles ("none" = no human needed).
_POLICY_ROLE_ALIASES = {"none": "viewer"}


def rank(role: str) -> int:
    role = _POLICY_ROLE_ALIASES.get(role, role)
    if role not in _RANK:
        return len(ROLES)  # unknown role: nobody qualifies (fail closed)
    return _RANK[role]


@dataclass(frozen=True)
class Principal:
    email: str
    platform_admin: bool = False
    via: str = "proxy"

    @property
    def actor(self) -> str:
        return f"user:{self.email}"


def _same(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def principal_from_request(request: Request, settings: Settings) -> Principal:
    mode = settings.auth_mode.lower()
    if mode == "proxy":
        if not _same(request.headers.get("X-Proxy-Secret"), settings.proxy_secret):
            raise HTTPException(401, "sign in through the firm's single sign-on")
        email = (request.headers.get(settings.proxy_email_header) or "").strip().lower()
        if "@" not in email:
            raise HTTPException(401, "single sign-on did not provide a verified email")
        return Principal(email, email in settings.platform_admin_emails, "proxy")
    if mode == "api_key":
        if settings.is_production:
            raise HTTPException(503, "shared API key access is disabled in production")
        if settings.api_key and not _same(request.headers.get("X-API-Key"), settings.api_key):
            raise HTTPException(401, "invalid API key")
        # Development only: the caller names themselves; every development caller is a platform admin.
        email = (request.headers.get("X-User-Email") or "developer@localhost").strip().lower()
        return Principal(email, True, "api_key")
    raise HTTPException(500, f"unknown auth mode {settings.auth_mode!r}")


def current_principal(request: Request) -> Principal:
    p = principal_from_request(request, get_settings())
    request.state.principal = p
    return p


def role_in(session: Session, tenant_id: str, principal: Principal) -> str | None:
    if principal.platform_admin:
        return "owner"
    m = session.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == principal.email))
    return m.role if m else None


def check_role(session: Session, tenant_id: str, principal: Principal, minimum: str) -> str:
    role = role_in(session, tenant_id, principal)
    if role is None:
        # Same answer as a missing firm, so membership of other firms is not revealed.
        raise HTTPException(404, "tenant not found")
    if rank(role) < rank(minimum):
        raise HTTPException(403, f"requires role {minimum} or higher (you are {role})")
    return role


def member(minimum: str):
    """Route dependency: the caller must hold at least ``minimum`` in the path's tenant."""

    def dep(tenant_id: str, principal: Principal = Depends(current_principal),
            s: Session = Depends(get_session)) -> Principal:
        check_role(s, tenant_id, principal, minimum)
        return principal

    return dep


def platform_admin(principal: Principal = Depends(current_principal)) -> Principal:
    if not principal.platform_admin:
        raise HTTPException(403, "only platform administrators can do this")
    return principal
