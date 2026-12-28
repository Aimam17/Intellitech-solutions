"""Startup and readiness checks.

In production the services refuse to start with a setting that would put customer data at risk or make the
governance controls meaningless: stand-in providers, SQLite, development sign-in, no malware scanner, a model or
segmentation vendor without approved terms, or photos stored with their location metadata. Development keeps
every convenience.
"""

from __future__ import annotations

import logging
import re
import socket

from sqlalchemy import inspect, text

from floorflow.config import Settings
from floorflow.db import get_engine

log = logging.getLogger("floorflow.checks")


class UnsafeConfiguration(RuntimeError):
    pass


def problems(settings: Settings) -> list[str]:
    """Configuration problems that block a production start. Empty in development."""
    if not settings.is_production:
        return []
    p: list[str] = []
    if not settings.database_url.startswith("postgresql"):
        p.append("FLOORFLOW_DATABASE_URL must be PostgreSQL in production")
    if settings.auth_mode != "alb":
        p.append("FLOORFLOW_AUTH_MODE must be 'alb' (load-balancer sign-in: Cognito or company SSO) in production")
    if settings.auth_mode == "alb" and not re.match(r"^arn:aws[\w-]*:elasticloadbalancing:", settings.alb_arn or ""):
        p.append("FLOORFLOW_ALB_ARN must be the load balancer's ARN (signer of the sign-in token)")
    if len(settings.portal_secret) < 32 or settings.portal_secret.startswith("dev-only"):
        p.append("FLOORFLOW_PORTAL_SECRET must be a random value of at least 32 characters")
    if not settings.public_base_url.startswith("https://"):
        p.append("FLOORFLOW_PUBLIC_BASE_URL must be https:// (sign-in links and proposals go to customers)")
    if settings.mail_provider == "fake":
        p.append("FLOORFLOW_MAIL_PROVIDER must be 'ses' in production")
    if not settings.strip_image_metadata:
        p.append("FLOORFLOW_STRIP_IMAGE_METADATA must stay on: photos must not carry GPS or device data")
    if settings.segmenter == "sam2" and not settings.sam2_endpoint.startswith("https://"):
        p.append("FLOORFLOW_SAM2_ENDPOINT must be an https:// endpoint")
    vendors = settings.ai_vendors
    for needed, used in (("anthropic", settings.llm_provider == "claude"),
                         ("sam2-self-hosted", settings.segmenter == "sam2")):
        if used and needed not in vendors:
            p.append(f"{needed} is in use but not in FLOORFLOW_APPROVED_AI_VENDORS (needs terms: no training on customer images)")
    if settings.management_token is not None and len(settings.management_token) < 32:
        p.append("FLOORFLOW_MANAGEMENT_TOKEN must be at least 32 characters")
    if settings.llm_provider != "claude":
        p.append("FLOORFLOW_LLM_PROVIDER must be 'claude' in production")
    elif not settings.anthropic_api_key:
        p.append("FLOORFLOW_ANTHROPIC_API_KEY is required")
    if settings.billing_provider == "stripe" and not (settings.stripe_api_key and settings.stripe_webhook_secret):
        p.append("Stripe needs FLOORFLOW_STRIPE_API_KEY and FLOORFLOW_STRIPE_WEBHOOK_SECRET")
    if settings.malware_scanner not in ("clamav", "guardduty"):
        p.append("FLOORFLOW_MALWARE_SCANNER must be 'guardduty' (S3) or 'clamav' in production")
    if settings.malware_scanner == "guardduty" and settings.document_store != "s3":
        p.append("GuardDuty malware scanning needs FLOORFLOW_DOCUMENT_STORE=s3")
    if settings.document_store == "s3" and not (settings.s3_bucket and settings.s3_kms_key_id):
        p.append("S3 document storage needs FLOORFLOW_S3_BUCKET and FLOORFLOW_S3_KMS_KEY_ID")
    if not settings.platform_admin_emails:
        p.append("FLOORFLOW_PLATFORM_ADMINS must name at least one administrator")
    if settings.metrics_token is not None and len(settings.metrics_token) < 24:
        p.append("FLOORFLOW_METRICS_TOKEN must be at least 24 characters (or unset to turn /metrics off)")
    placeholders = [f"FLOORFLOW_{name.upper()}" for name, value in settings.model_dump().items()
                    if isinstance(value, str) and value.strip().lower() in ("set-me", "changeme", "change-me")]
    if placeholders:
        p.append("still placeholders (put the real values in Secrets Manager): " + ", ".join(sorted(placeholders)))
    return p


def enforce(settings: Settings) -> None:
    found = problems(settings)
    if found:
        raise UnsafeConfiguration("refusing to start in production:\n  - " + "\n  - ".join(found))
    if settings.is_production:
        log.info("production checks passed; approved AI vendors: %s", ", ".join(sorted(settings.ai_vendors)))


def migration_state() -> tuple[str | None, str | None]:
    """(database revision, code head revision)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from floorflow.migrate import alembic_config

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
                                  "run `floorflow-migrate` before starting the services")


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
