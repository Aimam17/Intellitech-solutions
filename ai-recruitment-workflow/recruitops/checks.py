"""Startup and readiness checks.

In production the services refuse to start with a setting that would put candidate data at risk or make the
governance controls meaningless: stand-in providers, SQLite, the shared API key, no malware scanner, or no
model-provider key. Development keeps every convenience.
"""

from __future__ import annotations

import logging
import re
import socket

from sqlalchemy import inspect, text

from recruitops.config import Settings
from recruitops.db import get_engine

log = logging.getLogger("recruitops.checks")


class UnsafeConfiguration(RuntimeError):
    pass


def problems(settings: Settings) -> list[str]:
    """Configuration problems that block a production start. Empty in development."""
    if not settings.is_production:
        return []
    p: list[str] = []
    if not settings.database_url.startswith("postgresql"):
        p.append("RECRUITOPS_DATABASE_URL must be PostgreSQL in production")
    if settings.auth_mode != "alb":
        p.append("RECRUITOPS_AUTH_MODE must be 'alb' (load-balancer OIDC sign-in) in production")
    if settings.auth_mode == "alb" and not re.match(r"^arn:aws[\w-]*:elasticloadbalancing:", settings.alb_arn or ""):
        p.append("RECRUITOPS_ALB_ARN must be the load balancer's ARN (signer of the sign-in token)")
    if len(settings.portal_secret) < 32 or settings.portal_secret.startswith("dev-only"):
        p.append("RECRUITOPS_PORTAL_SECRET must be a random value of at least 32 characters")
    if not settings.public_base_url.startswith("https://"):
        p.append("RECRUITOPS_PUBLIC_BASE_URL must be https:// (portal links go to candidates)")
    if settings.mail_provider == "fake" or settings.calendar_provider == "fake":
        p.append("mail and calendar providers must be real (google), not the stand-ins")
    if settings.llm_provider != "claude":
        p.append("RECRUITOPS_LLM_PROVIDER must be 'claude' in production")
    elif not settings.anthropic_api_key:
        p.append("RECRUITOPS_ANTHROPIC_API_KEY is required")
    if settings.sms_provider == "fake":
        p.append("RECRUITOPS_SMS_PROVIDER must be 'twilio' or 'off' in production (the stand-in sends nothing)")
    if settings.sms_provider == "twilio" and not (settings.twilio_account_sid and settings.twilio_auth_token
                                                  and settings.twilio_from_number):
        p.append("Twilio needs RECRUITOPS_TWILIO_ACCOUNT_SID, RECRUITOPS_TWILIO_AUTH_TOKEN and RECRUITOPS_TWILIO_FROM_NUMBER")
    if settings.billing_provider == "stripe" and not (settings.stripe_api_key and settings.stripe_webhook_secret):
        p.append("Stripe needs RECRUITOPS_STRIPE_API_KEY and RECRUITOPS_STRIPE_WEBHOOK_SECRET")
    if settings.malware_scanner not in ("clamav", "guardduty"):
        p.append("RECRUITOPS_MALWARE_SCANNER must be 'guardduty' (S3) or 'clamav' in production")
    if settings.malware_scanner == "guardduty" and settings.document_store != "s3":
        p.append("GuardDuty malware scanning needs RECRUITOPS_DOCUMENT_STORE=s3")
    if settings.document_store == "s3" and not (settings.s3_bucket and settings.s3_kms_key_id):
        p.append("S3 document storage needs RECRUITOPS_S3_BUCKET and RECRUITOPS_S3_KMS_KEY_ID")
    if not settings.platform_admin_emails:
        p.append("RECRUITOPS_PLATFORM_ADMINS must name at least one administrator")
    if settings.metrics_token is not None and len(settings.metrics_token) < 24:
        p.append("RECRUITOPS_METRICS_TOKEN must be at least 24 characters (or unset to turn /metrics off)")
    if settings.embedding_provider == "fake":
        p.append("RECRUITOPS_EMBEDDING_PROVIDER must be 'voyage' or 'none' in production")
    if settings.embedding_provider == "voyage" and not settings.voyage_api_key:
        p.append("RECRUITOPS_VOYAGE_API_KEY is required for semantic search")
    if not settings.fee_percent_min <= settings.fee_percent_max:
        p.append("RECRUITOPS_FEE_PERCENT_MIN must not exceed RECRUITOPS_FEE_PERCENT_MAX")
    placeholders = [f"RECRUITOPS_{name.upper()}" for name, value in settings.model_dump().items()
                    if isinstance(value, str) and value.strip().lower() in ("set-me", "changeme", "change-me")]
    if placeholders:
        p.append("still placeholders (put the real values in Secrets Manager): " + ", ".join(sorted(placeholders)))
    return p


def enforce(settings: Settings) -> None:
    found = problems(settings)
    if found:
        raise UnsafeConfiguration("refusing to start in production:\n  - " + "\n  - ".join(found))
    if settings.is_production and settings.transactional_auto_send_enabled:
        log.info("templated messages to engaged candidates are sent automatically; first contact is always reviewed")


def migration_state() -> tuple[str | None, str | None]:
    """(database revision, code head revision)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from recruitops.migrate import alembic_config

    cfg: Config = alembic_config()
    head = ScriptDirectory.from_config(cfg).get_current_head()
    engine = get_engine()
    if not inspect(engine).has_table("alembic_version"):
        return None, head
    with engine.connect() as c:
        current = c.execute(text("select version_num from alembic_version")).scalar()
    return current, head


def require_migrated() -> None:
    current, head = migration_state()
    if current != head:
        raise UnsafeConfiguration(f"database schema is at {current or 'nothing'}, code expects {head}: "
                                  "run `recruitops-migrate` before starting the services")


def clamav_ping(settings: Settings, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((settings.clamav_host, settings.clamav_port), timeout=timeout) as sock:
            sock.sendall(b"zPING\0")
            return sock.recv(16).startswith(b"PONG")
    except OSError:
        return False


def readiness(settings: Settings) -> list[str]:
    found: list[str] = []
    try:
        with get_engine().connect() as c:
            c.execute(text("select 1"))
    except Exception as e:  # noqa: BLE001 - report any database failure as not ready
        return [f"database unavailable: {type(e).__name__}"]
    if settings.is_production:
        try:
            require_migrated()
        except UnsafeConfiguration as e:
            found.append(str(e))
        if settings.malware_scanner == "clamav" and not clamav_ping(settings):
            found.append("ClamAV is not answering")
    return found
