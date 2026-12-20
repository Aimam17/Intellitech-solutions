"""Identity and authorization.

Staff: in production the Application Load Balancer signs people in (Amazon Cognito user pool with MFA, or the
studio's own OIDC identity provider) before any request reaches the API, and adds ``x-amzn-oidc-data``: a JWT
signed by the load balancer (ES256). The API verifies the signature with the public key AWS publishes for that key
id, checks that the signer is *our* load balancer and that the token has not expired.

Each person has one role per studio, ranked: viewer < producer < editor < publisher < owner.
  producer  runs research and production, drafts listings, campaigns and support replies
  editor    approves ideas, manuscripts, characters and final books/videos (editorial and child-safety sign-off)
  publisher publishes to stores, sets prices, approves campaigns, refunds and purchase orders
  owner     manages members, budgets and settings

Customers never sign in: they get signed, expiring download links (downloads.py).
"""

from __future__ import annotations

import base64
import hmac
import json
import time
import urllib.request
from dataclasses import dataclass
from functools import lru_cache

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ebookflow.config import Settings, get_settings
from ebookflow.db import get_session
from ebookflow.models import Membership

ROLES = ["viewer", "producer", "editor", "publisher", "owner"]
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
            raise HTTPException(401, "sign in through the studio's single sign-on")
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
        raise HTTPException(404, "studio not found")  # same answer as a missing studio
    if rank(role) < rank(minimum):
        raise HTTPException(403, f"requires role {minimum} or higher (you are {role})")
    return role


def member(minimum: str):
    def dep(tenant_id: str, principal: Principal = Depends(current_principal),
            s: Session = Depends(get_session)) -> Principal:
        check_role(s, tenant_id, principal, minimum)
        return principal

    return dep


def platform_admin(principal: Principal = Depends(current_principal)) -> Principal:
    if not principal.platform_admin:
        raise HTTPException(403, "only platform administrators can do this")
    return principal
