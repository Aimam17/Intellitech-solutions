"""Identity and authorization.

Staff: in production the Application Load Balancer runs the OIDC sign-in (Google Workspace or Microsoft Entra ID,
with MFA enforced by the identity provider) before any request reaches the API, and adds ``x-amzn-oidc-data``: a
JWT signed by the load balancer (ES256). The API verifies the signature with the public key AWS publishes for that
key id, checks that the signer is *our* load balancer and that the token has not expired. A request that reaches
the API without a valid token gets 401, so a misrouted request cannot claim an identity.

Each person has one role per agency, ranked: viewer < coordinator < recruiter < lead < owner. Compliance officers
(a separate flag) additionally see demographic statistics and bias reports.

Candidates and employer contacts use magic links (``PortalToken``): a random token sent by email, stored only as a
keyed hash, valid for a limited time and for one person.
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

from recruitops.config import Settings, get_settings
from recruitops.db import bind_tenant, get_session
from recruitops.models import Candidate, EmployerContact, Membership, PortalToken, utcnow

ROLES = ["viewer", "coordinator", "recruiter", "lead", "owner"]
_RANK = {r: i for i, r in enumerate(ROLES)}
_ALIASES = {"none": "viewer"}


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
            raise HTTPException(401, "sign in through the agency's single sign-on")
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
        raise HTTPException(404, "agency not found")  # same answer as a missing agency
    if rank(role) < rank(minimum):
        raise HTTPException(403, f"requires role {minimum} or higher (you are {role})")
    return role


def member(minimum: str):
    def dep(tenant_id: str, principal: Principal = Depends(current_principal),
            s: Session = Depends(get_session)) -> Principal:
        check_role(s, tenant_id, principal, minimum)
        bind_tenant(s, tenant_id)  # from here the database hides every other agency's rows
        m = membership(s, tenant_id, principal)
        if m is not None and (m.last_seen_at is None or m.last_seen_at < utcnow() - timedelta(minutes=15)):
            m.last_seen_at = utcnow()  # for access reviews (who still uses their access)
        return principal

    return dep


def compliance_officer(tenant_id: str, principal: Principal = Depends(current_principal),
                       s: Session = Depends(get_session)) -> Principal:
    check_role(s, tenant_id, principal, "viewer")
    bind_tenant(s, tenant_id)
    m = membership(s, tenant_id, principal)
    if not (principal.platform_admin or (m and m.compliance_officer)):
        raise HTTPException(403, "only compliance officers can see demographic data")
    return principal


def platform_admin(principal: Principal = Depends(current_principal)) -> Principal:
    if not principal.platform_admin:
        raise HTTPException(403, "only platform administrators can do this")
    return principal


# ------------------------------------------------------------------------------------------ portal links
def _hash(token: str) -> str:
    return hmac.new(get_settings().portal_secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def issue_portal_link(session: Session, tenant_id: str, subject_type: str, subject_id: str,
                      days: int | None = None) -> str:
    """Create a magic link. The token travels in the URL fragment, so it never reaches server logs."""
    token = secrets.token_urlsafe(32)
    session.add(PortalToken(tenant_id=tenant_id, subject_type=subject_type, subject_id=subject_id,
                            token_hash=_hash(token),
                            expires_at=utcnow() + timedelta(days=days or get_settings().portal_link_days)))
    session.flush()
    page = "candidate" if subject_type == "candidate" else "employer"
    return f"{get_settings().public_base_url.rstrip('/')}/portal/{page}#t={token}"


@dataclass
class PortalSubject:
    tenant_id: str
    subject_type: str
    candidate: Candidate | None = None
    contact: EmployerContact | None = None

    @property
    def actor(self) -> str:
        if self.candidate is not None:
            return f"candidate:{self.candidate.id}"
        return f"employer_contact:{self.contact.id if self.contact else '?'}"


def portal_subject(request: Request, s: Session = Depends(get_session)) -> PortalSubject:
    token = request.headers.get("X-Portal-Token", "")
    if len(token) < 20:
        raise HTTPException(401, "this link is incomplete; open the latest link from your email")
    row = s.scalar(select(PortalToken).where(PortalToken.token_hash == _hash(token)))
    if row is None or row.revoked or row.expires_at < utcnow():
        raise HTTPException(401, "this link has expired; ask your recruiter for a new one")
    row.last_used_at = utcnow()
    bind_tenant(s, row.tenant_id)
    subject = PortalSubject(row.tenant_id, row.subject_type)
    if row.subject_type == "candidate":
        subject.candidate = s.get(Candidate, row.subject_id)
        if subject.candidate is None or subject.candidate.anonymized_at:
            raise HTTPException(401, "this link is no longer valid")
    else:
        subject.contact = s.get(EmployerContact, row.subject_id)
        if subject.contact is None:
            raise HTTPException(401, "this link is no longer valid")
    request.state.portal = subject
    return subject


def candidate_portal(subject: PortalSubject = Depends(portal_subject)) -> PortalSubject:
    if subject.candidate is None:
        raise HTTPException(403, "candidate link required")
    return subject


def employer_portal(subject: PortalSubject = Depends(portal_subject)) -> PortalSubject:
    if subject.contact is None:
        raise HTTPException(403, "employer link required")
    return subject
