"""Startup and readiness checks.

In production the services refuse to start with a setting that would put student data at risk or make the
governance controls meaningless: stand-in providers, SQLite, development sign-in, no malware scanner, unsandboxed
code execution, or an AI vendor without an approved contract. Development keeps every convenience.
"""

from __future__ import annotations

import logging
import re
import socket

from sqlalchemy import inspect, text

from eduflow.config import Settings
from eduflow.db import get_engine

log = logging.getLogger("eduflow.checks")


class UnsafeConfiguration(RuntimeError):
    pass


def problems(settings: Settings) -> list[str]:
    """Configuration problems that block a production start. Empty in development."""
    if not settings.is_production:
        return []
    p: list[str] = []
    if not settings.database_url.startswith("postgresql"):
        p.append("EDUFLOW_DATABASE_URL must be PostgreSQL in production")
    if settings.auth_mode != "alb":
        p.append("EDUFLOW_AUTH_MODE must be 'alb' (load-balancer sign-in: Cognito or school SSO) in production")
    if settings.auth_mode == "alb" and not re.match(r"^arn:aws[\w-]*:elasticloadbalancing:", settings.alb_arn or ""):
        p.append("EDUFLOW_ALB_ARN must be the load balancer's ARN (signer of the sign-in token)")
    if len(settings.portal_secret) < 32 or settings.portal_secret.startswith("dev-only"):
        p.append("EDUFLOW_PORTAL_SECRET must be a random value of at least 32 characters")
    if not settings.public_base_url.startswith("https://"):
        p.append("EDUFLOW_PUBLIC_BASE_URL must be https:// (access links go to students and parents)")
    if settings.mail_provider == "fake":
        p.append("EDUFLOW_MAIL_PROVIDER must be 'ses' in production")
    if settings.ocr_provider == "fake":
        p.append("EDUFLOW_OCR_PROVIDER must be textract, claude or paddle in production")
    if settings.code_runner == "local":
        p.append("EDUFLOW_CODE_RUNNER must be 'ecs' (isolated task) or 'off' in production; never run student code in the worker")
    if settings.code_runner == "ecs" and not (settings.sandbox_cluster and settings.sandbox_task_definition
                                              and settings.sandbox_subnets and settings.sandbox_security_group):
        p.append("the ECS code sandbox needs EDUFLOW_SANDBOX_CLUSTER, _TASK_DEFINITION, _SUBNETS and _SECURITY_GROUP")
    if settings.lms_provider == "fake":
        p.append("EDUFLOW_LMS_PROVIDER must be 'live' in production")
    vendors = settings.ai_vendors
    for needed, used in (("anthropic", settings.llm_provider == "claude" or settings.ocr_provider == "claude"),
                         ("aws-textract", settings.ocr_provider == "textract"),
                         ("voyage", settings.embedding_provider == "voyage")):
        if used and needed not in vendors:
            p.append(f"{needed} is in use but not in EDUFLOW_APPROVED_AI_VENDORS (needs a contract: no training on student data)")
    if settings.management_token is not None and len(settings.management_token) < 32:
        p.append("EDUFLOW_MANAGEMENT_TOKEN must be at least 32 characters")
    if settings.llm_provider != "claude":
        p.append("EDUFLOW_LLM_PROVIDER must be 'claude' in production")
    elif not settings.anthropic_api_key:
        p.append("EDUFLOW_ANTHROPIC_API_KEY is required")
    if settings.billing_provider == "stripe" and not (settings.stripe_api_key and settings.stripe_webhook_secret):
        p.append("Stripe needs EDUFLOW_STRIPE_API_KEY and EDUFLOW_STRIPE_WEBHOOK_SECRET")
    if settings.malware_scanner not in ("clamav", "guardduty"):
        p.append("EDUFLOW_MALWARE_SCANNER must be 'guardduty' (S3) or 'clamav' in production")
    if settings.malware_scanner == "guardduty" and settings.document_store != "s3":
        p.append("GuardDuty malware scanning needs EDUFLOW_DOCUMENT_STORE=s3")
    if settings.document_store == "s3" and not (settings.s3_bucket and settings.s3_kms_key_id):
        p.append("S3 document storage needs EDUFLOW_S3_BUCKET and EDUFLOW_S3_KMS_KEY_ID")
    if not settings.platform_admin_emails:
        p.append("EDUFLOW_PLATFORM_ADMINS must name at least one administrator")
    if settings.metrics_token is not None and len(settings.metrics_token) < 24:
        p.append("EDUFLOW_METRICS_TOKEN must be at least 24 characters (or unset to turn /metrics off)")
    if settings.embedding_provider == "fake":
        p.append("EDUFLOW_EMBEDDING_PROVIDER must be 'voyage' or 'none' in production")
    if settings.embedding_provider == "voyage" and not settings.voyage_api_key:
        p.append("EDUFLOW_VOYAGE_API_KEY is required for curriculum retrieval")
    placeholders = [f"EDUFLOW_{name.upper()}" for name, value in settings.model_dump().items()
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

    from eduflow.migrate import alembic_config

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
                                  "run `eduflow-migrate` before starting the services")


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
