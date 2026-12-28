"""Identity and authorization.

Contractor, retailer and designer staff: in production the Application Load Balancer signs people in (a Cognito
user pool with MFA, or the company's own identity provider through OIDC) and adds ``x-amzn-oidc-data``: a JWT
signed by the load balancer (ES256). The API verifies the signature with the public key AWS publishes, checks that
the signer is *our* load balancer and that the token has not expired.

Roles per company, ranked: installer < estimator < manager < owner.

Homeowners sign in with an emailed link (``PortalToken``): a random token, stored only as a keyed hash, valid for a
limited time. A company sees a homeowner's project only through an active ``ProjectShare``, within its scopes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.request
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from floorflow.config import Settings, get_settings
from floorflow.db import get_session
from floorflow.models import Homeowner, Membership, PortalToken, Project, ProjectShare, Proposal, utcnow

ROLES = ["installer", "estimator", "manager", "owner"]
_RANK = {r: i for i, r in enumerate(ROLES)}
_ALIASES: dict[str, str] = {}


def rank(role: str) -> int:
    role = _ALIASES.get(role, role)
    return _RANK.get(role, len(ROLES))  # unknown role: nobody qualifies (fail closed)


@dataclass(frozen=True)
class Principal:
    email: str
    platform_admin: bool = False
    via: str = "alb"

    @property
    def actor(self) -> str:
        return f"user:{self.email}"


# ------------------------------------------------------------------------------------------ ALB OIDC JWT
class InvalidToken(Exception):
    pass


def _b64(part: str) -> bytes:
    part = part.strip().rstrip("=")  # the load balancer may emit padded base64url
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


@lru_cache(maxsize=32)
def _alb_public_key(region: str, kid: str) -> bytes:
    if not kid or "/" in kid or ".." in kid:
        raise InvalidToken("bad key id")
    url = f"https://public-keys.auth.elb.{region}.amazonaws.com/{kid}"
    with urllib.request.urlopen(url, timeout=5) as r:  # noqa: S310 - fixed AWS host
        return r.read()


def verify_alb_token(token: str, *, region: str, expected_signer: str, key_loader=_alb_public_key,
                     now: float | None = None) -> dict:
    """Verify an ``x-amzn-oidc-data`` JWT and return its claims."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    try:
        head_b64, body_b64, sig_b64 = token.split(".")
        header = json.loads(_b64(head_b64))
        claims = json.loads(_b64(body_b64))
        signature = _b64(sig_b64)
    except (ValueError, json.JSONDecodeError) as e:
        raise InvalidToken("malformed token") from e
    if header.get("alg") != "ES256":
        raise InvalidToken("unexpected algorithm")
    if not expected_signer or not hmac.compare_digest(str(header.get("signer", "")), expected_signer):
        raise InvalidToken("token was not signed by this load balancer")
    exp = header.get("exp") or claims.get("exp")
    if not exp or float(exp) < (now or time.time()):
        raise InvalidToken("token expired")
    if len(signature) != 64:
        raise InvalidToken("bad signature length")
    key = serialization.load_pem_public_key(key_loader(region, header.get("kid", "")))
    if not isinstance(key, ec.EllipticCurvePublicKey):
        raise InvalidToken("unexpected key type")
    der = encode_dss_signature(int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big"))
    try:
        key.verify(der, f"{head_b64}.{body_b64}".encode(), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as e:
        raise InvalidToken("bad signature") from e
    return claims


def principal_from_request(request: Request, settings: Settings) -> Principal:
    mode = settings.auth_mode.lower()
    if mode == "alb":
        token = request.headers.get("x-amzn-oidc-data")
        if not token:
            raise HTTPException(401, "sign in through your company's sign-in page")
        try:
            claims = verify_alb_token(token, region=settings.aws_region, expected_signer=settings.alb_arn)
        except InvalidToken as e:
            raise HTTPException(401, f"invalid sign-in token: {e}") from e
        except OSError as e:
            raise HTTPException(503, "could not fetch the sign-in verification key") from e
        email = str(claims.get("email", "")).strip().lower()
        if "@" not in email or claims.get("email_verified") is False:
            raise HTTPException(401, "single sign-on did not provide a verified email")
        return Principal(email, email in settings.platform_admin_emails, "alb")
    if mode == "dev":
        if settings.is_production:
            raise HTTPException(503, "development sign-in is disabled in production")
        email = (request.headers.get("X-User-Email") or "developer@localhost").strip().lower()
        # Only listed admins (or the anonymous local developer when none are listed) get platform rights;
        # everyone else goes through the same membership and role checks as production.
        admins = settings.platform_admin_emails
        return Principal(email, email in admins or (not admins and email == "developer@localhost"), "dev")
    raise HTTPException(500, f"unknown auth mode {settings.auth_mode!r}")


def current_principal(request: Request) -> Principal:
    p = principal_from_request(request, get_settings())
    request.state.principal = p
    return p


def membership(session: Session, tenant_id: str, principal: Principal) -> Membership | None:
    return session.scalar(select(Membership).where(Membership.tenant_id == tenant_id, Membership.email == principal.email))


def role_in(session: Session, tenant_id: str, principal: Principal) -> str | None:
    if principal.platform_admin:
        return "owner"
    m = membership(session, tenant_id, principal)
    return m.role if m else None


def check_role(session: Session, tenant_id: str, principal: Principal, minimum: str) -> str:
    role = role_in(session, tenant_id, principal)
    if role is None:
        raise HTTPException(404, "company not found")  # same answer as a missing organization
    if rank(role) < rank(minimum):
        raise HTTPException(403, f"requires role {minimum} or higher (you are {role})")
    return role


def member(minimum: str):
    def dep(tenant_id: str, principal: Principal = Depends(current_principal),
            s: Session = Depends(get_session)) -> Principal:
        check_role(s, tenant_id, principal, minimum)
        m = membership(s, tenant_id, principal)
        if m is not None and (m.last_seen_at is None or m.last_seen_at < utcnow() - timedelta(minutes=15)):
            m.last_seen_at = utcnow()  # for access reviews (who still uses their access)
        return principal

    return dep


SCOPES = {"design", "photos", "plans", "contact", "address"}


def company_access(session: Session, principal: Principal, tenant_id: str, project: Project | None,
                   scope: str = "design") -> ProjectShare | None:
    """Raise 404 unless the company may see this project: its own project, or a homeowner's project shared with
    it (active share that includes ``scope``). Returns the share for shared projects."""
    if project is None:
        raise HTTPException(404, "project not found")
    if project.tenant_id == tenant_id:
        return None
    share = session.scalar(select(ProjectShare).where(ProjectShare.project_id == project.id, ProjectShare.company_id == tenant_id,
                                                      ProjectShare.revoked_at.is_(None)))
    if share is None or scope not in (share.scopes or []):
        raise HTTPException(404, "project not found")  # same answer whether it exists or not
    return share


def require_project(session: Session, principal: Principal, tenant_id: str, project_id: str, scope: str = "design") -> Project:
    project = session.get(Project, project_id)
    company_access(session, principal, tenant_id, project, scope)
    return project


def has_scope(session: Session, tenant_id: str, project: Project, scope: str) -> bool:
    if project.tenant_id == tenant_id:
        return True
    share = session.scalar(select(ProjectShare).where(ProjectShare.project_id == project.id, ProjectShare.company_id == tenant_id,
                                                      ProjectShare.revoked_at.is_(None)))
    return bool(share and scope in (share.scopes or []))


def platform_admin(principal: Principal = Depends(current_principal)) -> Principal:
    if not principal.platform_admin:
        raise HTTPException(403, "only platform administrators can do this")
    return principal


# ------------------------------------------------------------------------------------------ homeowner links
def _hash(token: str) -> str:
    return hmac.new(get_settings().portal_secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def issue_homeowner_link(session: Session, homeowner: Homeowner, days: int | None = None) -> str:
    """A sign-in link. The token travels in the URL fragment, so it never reaches server logs."""
    token = secrets.token_urlsafe(32)
    session.add(PortalToken(tenant_id=homeowner.tenant_id, subject_type="homeowner", subject_id=homeowner.id,
                            token_hash=_hash(token),
                            expires_at=utcnow() + timedelta(days=days or get_settings().portal_link_days)))
    session.flush()
    return f"{get_settings().public_base_url.rstrip('/')}/home#t={token}"


def homeowner_portal(request: Request, s: Session = Depends(get_session)) -> Homeowner:
    token = request.headers.get("X-Portal-Token", "")
    if len(token) < 20:
        raise HTTPException(401, "sign in with the link we emailed you")
    row = s.scalar(select(PortalToken).where(PortalToken.token_hash == _hash(token)))
    if row is None or row.revoked or row.expires_at < utcnow() or row.subject_type != "homeowner":
        raise HTTPException(401, "this link has expired; request a new one")
    h = s.get(Homeowner, row.subject_id)
    if h is None or h.deleted_at is not None:
        raise HTTPException(401, "this link is no longer valid")
    row.last_used_at = h.last_active_at = utcnow()
    request.state.portal = h
    return h


def revoke_links(session: Session, subject_id: str) -> int:
    n = 0
    for t in session.scalars(select(PortalToken).where(PortalToken.subject_id == subject_id, PortalToken.revoked.is_(False))):
        t.revoked = True
        n += 1
    return n


def issue_proposal_link(session: Session, proposal: Proposal, days: int | None = None) -> str:
    """A view-and-accept link for the customer of a contractor's own project (no homeowner account needed)."""
    token = secrets.token_urlsafe(32)
    session.add(PortalToken(tenant_id=proposal.tenant_id, subject_type="proposal", subject_id=proposal.id, token_hash=_hash(token),
                            expires_at=utcnow() + timedelta(days=days or get_settings().proposal_valid_days + 14)))
    session.flush()
    return f"{get_settings().public_base_url.rstrip('/')}/p#t={token}"


def proposal_link(request: Request, s: Session = Depends(get_session)) -> Proposal:
    token = request.headers.get("X-Portal-Token", "")
    row = s.scalar(select(PortalToken).where(PortalToken.token_hash == _hash(token))) if len(token) >= 20 else None
    if row is None or row.revoked or row.expires_at < utcnow() or row.subject_type != "proposal":
        raise HTTPException(401, "this link has expired; ask the contractor for a new one")
    prop = s.get(Proposal, row.subject_id)
    if prop is None:
        raise HTTPException(401, "this link is no longer valid")
    row.last_used_at = utcnow()
    return prop
