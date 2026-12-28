"""Identity and authorization.

Staff of each business: in production the Application Load Balancer signs people in (a Cognito user pool with MFA,
or an OIDC identity provider) and adds ``x-amzn-oidc-data``: a JWT signed by the load balancer (ES256). The API
verifies the signature with the public key AWS publishes, checks that the signer is *our* load balancer and that the
token has not expired.

Roles per business, ranked: viewer < marketer < manager < owner. A member flagged ``compliance_reviewer`` signs off
content for regulated businesses (health). Platform administrators create businesses and see the portfolio.

Public links (unsubscribe, booking confirmations) carry signed, expiring tokens; event ingestion uses a per-business
HMAC key that is stored only as a hash.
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

from mktflow.config import Settings, get_settings
from mktflow.db import get_session
from mktflow.models import Membership, utcnow

ROLES = ["viewer", "marketer", "manager", "owner"]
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
            raise HTTPException(401, "sign in through your organization's sign-in page")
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
        raise HTTPException(404, "business not found")  # same answer as a missing business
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


def platform_admin(principal: Principal = Depends(current_principal)) -> Principal:
    if not principal.platform_admin:
        raise HTTPException(403, "only platform administrators can do this")
    return principal


def is_compliance_reviewer(session: Session, tenant_id: str, principal: Principal) -> bool:
    m = membership(session, tenant_id, principal)
    return bool(m and m.compliance_reviewer)


# ------------------------------------------------------------------------------------------ signed links
def _enc(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _dec(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _mac(message: str) -> str:
    return _enc(hmac.new(get_settings().link_secret.encode(), message.encode(), hashlib.sha256).digest())


def sign_link(kind: str, tenant_id: str, subject_id: str, days: int = 365) -> str:
    """A stateless, expiring token for a public link (unsubscribe, meeting). Nothing secret is inside it."""
    body = _enc(json.dumps({"k": kind, "t": tenant_id, "s": subject_id, "e": int(time.time()) + days * 86400},
                           separators=(",", ":")).encode())
    return f"{body}.{_mac(body)}"


def read_link(token: str, kind: str) -> tuple[str, str]:
    """Returns (tenant_id, subject_id) or raises 401."""
    try:
        body, sig = token.split(".", 1)
        if not hmac.compare_digest(sig, _mac(body)):
            raise ValueError("signature")
        data = json.loads(_dec(body))
    except (ValueError, json.JSONDecodeError) as e:
        raise HTTPException(401, "this link is not valid") from e
    if data.get("k") != kind or data.get("e", 0) < time.time():
        raise HTTPException(401, "this link has expired")
    return data["t"], data["s"]


def ingest_secret(tenant_id: str, key_id: str) -> str:
    """The signing secret for a business's product events. Derived from the server's link secret and a key id the
    business can rotate, so the secret itself is never stored."""
    return "mk_" + _mac(f"ingest:{tenant_id}:{key_id}")


def new_ingest_key_id() -> str:
    return secrets.token_hex(8)


def verify_ingest(tenant_id: str, key_id: str | None, body: bytes, signature: str) -> bool:
    """Events are signed ``X-Signature: sha256=<hex HMAC-SHA256(secret, raw body)>``."""
    if not key_id or not signature:
        return False
    expected = hmac.new(ingest_secret(tenant_id, key_id).encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.removeprefix("sha256="))
