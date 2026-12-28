"""Builds the adapters an organization uses, according to settings."""

from __future__ import annotations

import json
import os

from eduflow.config import Settings
from eduflow.integrations.alerts import Alerts
from eduflow.integrations.billing import Billing, FakeBilling, StripeBilling
from eduflow.integrations.embeddings import Embeddings, FakeEmbeddings, VoyageEmbeddings
from eduflow.integrations.llm import LLM, ClaudeLLM, FakeLLM, UsageHook
from eduflow.integrations.lms import ADAPTERS, FakeLms, LmsAdapter
from eduflow.integrations.mail import FakeMailProvider, MailProvider
from eduflow.services.ocr import OCR, ClaudeVisionOCR, FakeOCR, TextractOCR
from eduflow.services.sandbox import EcsRunner, LocalRunner, OffRunner
from eduflow.storage import DocumentStore, LocalDocumentStore

_fake_mail: dict[str, FakeMailProvider] = {}
_fake_lms: dict[str, FakeLms] = {}
_fake_billing = FakeBilling()


def mail_for(tenant_id: str, settings: Settings) -> MailProvider:
    if settings.mail_provider == "ses":
        from eduflow.integrations.mail import SesMailProvider

        return SesMailProvider(settings.mail_from, settings.aws_region)
    key = settings.fake_state_dir or "memory"
    if key not in _fake_mail:
        _fake_mail[key] = FakeMailProvider(f"{settings.fake_state_dir}/mail.json" if settings.fake_state_dir else None)
    return _fake_mail[key]


def llm_for(settings: Settings, on_usage: UsageHook | None = None) -> LLM:
    if settings.llm_provider == "claude":
        if not settings.anthropic_api_key:
            raise RuntimeError("EDUFLOW_ANTHROPIC_API_KEY is required when llm_provider=claude")
        return ClaudeLLM(settings.anthropic_api_key, settings.anthropic_model, on_usage=on_usage)
    return FakeLLM(on_usage)


def ocr_for(settings: Settings, on_usage: UsageHook | None = None) -> OCR:
    if settings.ocr_provider == "textract":
        return TextractOCR(settings.aws_region)
    if settings.ocr_provider == "claude":
        return ClaudeVisionOCR(llm_for(settings, on_usage))
    if settings.ocr_provider == "paddle":  # pragma: no cover - optional extra
        from eduflow.services.ocr import PaddleOCRProvider

        return PaddleOCRProvider()
    return FakeOCR()


def code_runner_for(settings: Settings):
    if settings.code_runner == "ecs":
        return EcsRunner(settings)
    if settings.code_runner == "off":
        return OffRunner()
    return LocalRunner(settings.code_timeout_seconds, settings.code_memory_mb)


def lms_for(settings: Settings, connection=None) -> LmsAdapter:
    """The adapter for one organization's connection; fake unless ``lms_provider=live``."""
    provider = connection.provider if connection is not None else "fake"
    if settings.lms_provider != "live" or connection is None:
        key = f"{getattr(connection, 'tenant_id', '-')}:{provider}"
        if key not in _fake_lms:
            path = f"{settings.fake_state_dir}/lms_{key.replace(':', '_')}.json" if settings.fake_state_dir else None
            _fake_lms[key] = FakeLms(provider, path)
        return _fake_lms[key]
    creds = json.loads(os.environ.get("EDUFLOW_LMS_CREDENTIALS", "{}")).get(connection.id)
    if not creds or not creds.get("access_token"):
        raise RuntimeError(f"no {provider} credentials stored for connection {connection.id} (EDUFLOW_LMS_CREDENTIALS)")
    base = creds.get("base_url") or (settings.canvas_base_url if provider == "canvas" else None)
    return ADAPTERS[provider](creds["access_token"], base=base)


def billing_for(settings: Settings) -> Billing:
    if settings.billing_provider == "stripe":
        if not settings.stripe_api_key:
            raise RuntimeError("EDUFLOW_STRIPE_API_KEY is required when billing_provider=stripe")
        return StripeBilling(settings.stripe_api_key)
    return _fake_billing


def alerts_for(settings: Settings) -> Alerts:
    return Alerts(settings.teams_webhook_url)


def embeddings_for(settings: Settings) -> Embeddings | None:
    if settings.embedding_provider == "voyage":
        if not settings.voyage_api_key:
            raise RuntimeError("EDUFLOW_VOYAGE_API_KEY is required when embedding_provider=voyage")
        return VoyageEmbeddings(settings.voyage_api_key, settings.voyage_model)
    if settings.embedding_provider == "fake":
        return FakeEmbeddings()
    return None


def store_for(settings: Settings) -> DocumentStore:
    if settings.document_store == "s3":
        from eduflow.storage import S3DocumentStore

        if not settings.s3_bucket or not settings.s3_kms_key_id:
            raise RuntimeError("EDUFLOW_S3_BUCKET and EDUFLOW_S3_KMS_KEY_ID are required for s3 storage")
        return S3DocumentStore(settings.s3_bucket, settings.s3_kms_key_id)
    return LocalDocumentStore(settings.document_store_path)


def reset_fakes() -> None:
    """Tests: forget in-memory fake state between cases."""
    global _fake_billing
    _fake_mail.clear()
    _fake_lms.clear()
    _fake_billing = FakeBilling()
    FakeOCR.script = {}
