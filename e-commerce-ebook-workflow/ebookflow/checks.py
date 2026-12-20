"""Startup and readiness checks.

In production the services refuse to start with a setting that would put customer data at risk or make the
governance controls meaningless: stand-in providers, SQLite, development sign-in, a weak download-link key, or
placeholder secrets. Development keeps every convenience.
"""

from __future__ import annotations

import logging
import re
import socket

from sqlalchemy import inspect, text

from ebookflow.config import Settings
from ebookflow.db import get_engine

log = logging.getLogger("ebookflow.checks")


class UnsafeConfiguration(RuntimeError):
    pass


def problems(settings: Settings) -> list[str]:
    """Configuration problems that block a production start. Empty in development."""
    if not settings.is_production:
        return []
    p: list[str] = []
    if not settings.database_url.startswith("postgresql"):
        p.append("EBOOKFLOW_DATABASE_URL must be PostgreSQL in production")
    if settings.auth_mode != "alb":
        p.append("EBOOKFLOW_AUTH_MODE must be 'alb' (load-balancer sign-in) in production")
    if settings.auth_mode == "alb" and not re.match(r"^arn:aws[\w-]*:elasticloadbalancing:", settings.alb_arn or ""):
        p.append("EBOOKFLOW_ALB_ARN must be the load balancer's ARN (signer of the sign-in token)")
    if len(settings.download_secret) < 32 or settings.download_secret.startswith("dev-only"):
        p.append("EBOOKFLOW_DOWNLOAD_SECRET must be a random value of at least 32 characters")
    if not settings.public_base_url.startswith("https://"):
        p.append("EBOOKFLOW_PUBLIC_BASE_URL must be https:// (download links go to customers)")
    for name, provider, real in (("LLM_PROVIDER", settings.llm_provider, "claude"),
                                 ("IMAGE_PROVIDER", settings.image_provider, "openai"),
                                 ("TTS_PROVIDER", settings.tts_provider, "elevenlabs"),
                                 ("SHOPIFY_PROVIDER", settings.shopify_provider, "shopify"),
                                 ("MAIL_PROVIDER", settings.mail_provider, "ses")):
        if provider != real:
            p.append(f"EBOOKFLOW_{name} must be '{real}' in production (not the stand-in)")
    if settings.llm_provider == "claude" and not settings.anthropic_api_key:
        p.append("EBOOKFLOW_ANTHROPIC_API_KEY is required")
    if settings.image_provider == "openai" and not settings.openai_api_key:
        p.append("EBOOKFLOW_OPENAI_API_KEY is required")
    if settings.tts_provider == "elevenlabs" and not (settings.elevenlabs_api_key and settings.elevenlabs_voice_id):
        p.append("ElevenLabs needs EBOOKFLOW_ELEVENLABS_API_KEY and EBOOKFLOW_ELEVENLABS_VOICE_ID")
    if settings.shopify_provider == "shopify" and not (settings.shopify_shop and settings.shopify_client_id
                                                       and settings.shopify_client_secret and settings.shopify_webhook_secret):
        p.append("Shopify needs EBOOKFLOW_SHOPIFY_SHOP, _CLIENT_ID, _CLIENT_SECRET and _WEBHOOK_SECRET")
    if settings.print_provider == "lulu" and not (settings.lulu_client_key and settings.lulu_client_secret):
        p.append("Lulu needs EBOOKFLOW_LULU_CLIENT_KEY and EBOOKFLOW_LULU_CLIENT_SECRET")
    if settings.document_store != "s3" or not (settings.s3_bucket and settings.s3_kms_key_id):
        p.append("production assets go to S3: EBOOKFLOW_DOCUMENT_STORE=s3 with EBOOKFLOW_S3_BUCKET and _S3_KMS_KEY_ID")
    if settings.malware_scanner not in ("clamav", "guardduty"):
        p.append("EBOOKFLOW_MALWARE_SCANNER must be 'guardduty' (S3) or 'clamav' in production")
    if not settings.platform_admin_emails:
        p.append("EBOOKFLOW_PLATFORM_ADMINS must name at least one administrator")
    placeholders = [f"EBOOKFLOW_{name.upper()}" for name, value in settings.model_dump().items()
                    if isinstance(value, str) and value.strip().lower() in ("set-me", "changeme", "change-me")]
    if placeholders:
        p.append("still placeholders (put the real values in Secrets Manager): " + ", ".join(sorted(placeholders)))
    return p


def enforce(settings: Settings) -> None:
    found = problems(settings)
    if found:
        raise UnsafeConfiguration("refusing to start in production:\n  - " + "\n  - ".join(found))


def migration_state() -> tuple[str | None, str | None]:
    """(database revision, code head revision)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from ebookflow.migrate import alembic_config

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
                                  "run `ebookflow-migrate` before starting the services")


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
