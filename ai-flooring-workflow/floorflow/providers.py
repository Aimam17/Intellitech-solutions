"""Builds the adapters a company uses, according to settings."""

from __future__ import annotations

from floorflow.config import Settings
from floorflow.integrations.alerts import Alerts
from floorflow.integrations.billing import Billing, FakeBilling, StripeBilling
from floorflow.integrations.llm import LLM, ClaudeLLM, FakeLLM, UsageHook
from floorflow.integrations.mail import FakeMailProvider, MailProvider
from floorflow.services.vision import ClassicSegmenter, Segmenter
from floorflow.storage import DocumentStore, LocalDocumentStore

_fake_mail: dict[str, FakeMailProvider] = {}
_fake_billing = FakeBilling()


def mail_for(tenant_id: str, settings: Settings) -> MailProvider:
    if settings.mail_provider == "ses":
        from floorflow.integrations.mail import SesMailProvider

        return SesMailProvider(settings.mail_from, settings.aws_region)
    key = settings.fake_state_dir or "memory"
    if key not in _fake_mail:
        _fake_mail[key] = FakeMailProvider(f"{settings.fake_state_dir}/mail.json" if settings.fake_state_dir else None)
    return _fake_mail[key]


def llm_for(settings: Settings, on_usage: UsageHook | None = None) -> LLM:
    if settings.llm_provider == "claude":
        if not settings.anthropic_api_key:
            raise RuntimeError("FLOORFLOW_ANTHROPIC_API_KEY is required when llm_provider=claude")
        return ClaudeLLM(settings.anthropic_api_key, settings.anthropic_model, on_usage=on_usage)
    return FakeLLM(on_usage)


def segmenter_for(settings: Settings) -> Segmenter:
    if settings.segmenter == "sam2":
        from floorflow.services.vision import Sam2Segmenter

        return Sam2Segmenter(settings.sam2_endpoint)
    return ClassicSegmenter()


def billing_for(settings: Settings) -> Billing:
    if settings.billing_provider == "stripe":
        if not settings.stripe_api_key:
            raise RuntimeError("FLOORFLOW_STRIPE_API_KEY is required when billing_provider=stripe")
        return StripeBilling(settings.stripe_api_key)
    return _fake_billing


def alerts_for(settings: Settings) -> Alerts:
    return Alerts(settings.teams_webhook_url)


def store_for(settings: Settings) -> DocumentStore:
    if settings.document_store == "s3":
        from floorflow.storage import S3DocumentStore

        if not settings.s3_bucket or not settings.s3_kms_key_id:
            raise RuntimeError("FLOORFLOW_S3_BUCKET and FLOORFLOW_S3_KMS_KEY_ID are required for s3 storage")
        return S3DocumentStore(settings.s3_bucket, settings.s3_kms_key_id)
    return LocalDocumentStore(settings.document_store_path)


def reset_fakes() -> None:
    """Tests: forget in-memory fake state between cases."""
    global _fake_billing
    _fake_mail.clear()
    _fake_billing = FakeBilling()
