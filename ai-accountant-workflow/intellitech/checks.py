"""Startup and readiness checks.

In production the services refuse to start with a setting that would put taxpayer data at risk or make the
governance controls meaningless: stand-in providers, SQLite, the shared API key, no malware scanner, or no
model-provider key. Development keeps every convenience.
"""

from __future__ import annotations

import logging
import socket

from sqlalchemy import inspect, text

from intellitech.config import Settings
from intellitech.db import get_engine

log = logging.getLogger("intellitech.checks")


class UnsafeConfiguration(RuntimeError):
    pass


def problems(settings: Settings) -> list[str]:
    """Configuration problems that block a production start. Empty in development."""
    if not settings.is_production:
        return []
    p: list[str] = []
    if not settings.database_url.startswith("postgresql"):
        p.append("INTELLITECH_DATABASE_URL must be PostgreSQL in production")
    if settings.auth_mode != "proxy":
        p.append("INTELLITECH_AUTH_MODE must be 'proxy' (SSO + MFA at oauth2-proxy) in production")
    if settings.auth_mode == "proxy" and len(settings.proxy_secret or "") < 32:
        p.append("INTELLITECH_PROXY_SECRET must be set to a random value of at least 32 characters")
    if settings.mail_provider == "fake" or settings.calendar_provider == "fake":
        p.append("mail and calendar providers must be real (google), not the stand-ins")
    if settings.llm_provider == "claude" and not settings.anthropic_api_key:
        p.append("INTELLITECH_ANTHROPIC_API_KEY is required when the Claude provider is used")
    if settings.llm_provider not in ("claude",):
        p.append("INTELLITECH_LLM_PROVIDER must be 'claude' in production")
    if settings.malware_scanner != "clamav":
        p.append("INTELLITECH_MALWARE_SCANNER must be 'clamav' in production")
    if settings.document_store == "s3" and not (settings.s3_bucket and settings.s3_kms_key_id):
        p.append("S3 document storage needs INTELLITECH_S3_BUCKET and INTELLITECH_S3_KMS_KEY_ID")
    if not settings.platform_admin_emails:
        p.append("INTELLITECH_PLATFORM_ADMINS must name at least one administrator")
    return p


def enforce(settings: Settings) -> None:
    found = problems(settings)
    if found:
        raise UnsafeConfiguration("refusing to start in production:\n  - " + "\n  - ".join(found))
    if settings.is_production and settings.email_auto_send_enabled:
        log.warning("EMAIL_AUTO_SEND_ENABLED is on: routine replies leave without review (pilot sign-off required)")


def migration_state() -> tuple[str | None, str | None]:
    """(database revision, code head revision)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from intellitech.migrate import alembic_config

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
                                  "run `intellitech-migrate` before starting the services")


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
