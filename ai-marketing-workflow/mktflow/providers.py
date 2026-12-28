"""Builds the adapters a business uses, according to settings."""

from __future__ import annotations

from mktflow.config import Settings
from mktflow.integrations.alerts import Alerts
from mktflow.integrations.billing import Billing, FakeBilling, StripeBilling
from mktflow.integrations.llm import LLM, ClaudeLLM, FakeLLM, UsageHook
from mktflow.integrations.mail import FakeMailProvider, MailProvider
from mktflow.storage import DocumentStore, LocalDocumentStore

_fake_mail: dict[str, FakeMailProvider] = {}
_fake_billing = FakeBilling()


def mail_for(tenant_id: str, settings: Settings) -> MailProvider:
    if settings.mail_provider == "ses":
        from mktflow.integrations.mail import SesMailProvider

        return SesMailProvider(settings.mail_from, settings.aws_region)
    key = settings.fake_state_dir or "memory"
    if key not in _fake_mail:
        _fake_mail[key] = FakeMailProvider(f"{settings.fake_state_dir}/mail.json" if settings.fake_state_dir else None)
    return _fake_mail[key]


def llm_for(settings: Settings, on_usage: UsageHook | None = None) -> LLM:
    if settings.llm_provider == "claude":
        if not settings.anthropic_api_key:
            raise RuntimeError("MKTFLOW_ANTHROPIC_API_KEY is required when llm_provider=claude")
        return ClaudeLLM(settings.anthropic_api_key, settings.anthropic_model, on_usage=on_usage)
    return FakeLLM(on_usage)


def lead_data_for(settings: Settings):
    from mktflow.integrations.leaddata import ApolloLeadData, FakeLeadData, NoLeadData

    if settings.lead_data_provider == "apollo":
        return ApolloLeadData(settings.apollo_api_key or "")
    if settings.lead_data_provider == "fake":
        return FakeLeadData()
    return NoLeadData()


def billing_for(settings: Settings) -> Billing:
    if settings.billing_provider == "stripe":
        if not settings.stripe_api_key:
            raise RuntimeError("MKTFLOW_STRIPE_API_KEY is required when billing_provider=stripe")
        return StripeBilling(settings.stripe_api_key)
    return _fake_billing


def alerts_for(settings: Settings) -> Alerts:
    return Alerts(settings.teams_webhook_url)


def store_for(settings: Settings) -> DocumentStore:
    if settings.document_store == "s3":
        from mktflow.storage import S3DocumentStore

        if not settings.s3_bucket or not settings.s3_kms_key_id:
            raise RuntimeError("MKTFLOW_S3_BUCKET and MKTFLOW_S3_KMS_KEY_ID are required for s3 storage")
        return S3DocumentStore(settings.s3_bucket, settings.s3_kms_key_id)
    return LocalDocumentStore(settings.document_store_path)


def reset_fakes() -> None:
    """Tests: forget in-memory fake state between cases."""
    global _fake_billing
    _fake_mail.clear()
    _fake_billing = FakeBilling()
