"""Builds the adapters each tenant uses, according to settings."""

from __future__ import annotations

from intellitech.config import Settings
from intellitech.integrations.accounting import LedgerAdapter, StagingOnlyLedger
from intellitech.integrations.calendar import CalendarProvider, FakeCalendarProvider
from intellitech.integrations.llm import LLM, ClaudeLLM, RuleBasedLLM, UsageHook
from intellitech.integrations.mail import FakeMailProvider, MailProvider
from intellitech.storage import DocumentStore, LocalDocumentStore

# Fakes keep state in memory per tenant so local runs and tests behave like a real mailbox/calendar.
_fake_mail: dict[str, FakeMailProvider] = {}
_fake_calendar: dict[str, FakeCalendarProvider] = {}


def _token_file(settings: Settings, tenant_id: str) -> str:
    return settings.google_token_file.replace("{tenant}", tenant_id)


def mail_for(tenant_id: str, settings: Settings) -> MailProvider:
    if settings.mail_provider == "google":
        from intellitech.integrations.mail import GmailProvider

        return GmailProvider(settings.google_credentials_file, _token_file(settings, tenant_id),
                             settings.google_delegated_user)
    if tenant_id not in _fake_mail:
        path = f"{settings.fake_state_dir}/mail_{tenant_id}.json" if settings.fake_state_dir else None
        _fake_mail[tenant_id] = FakeMailProvider(path)
    return _fake_mail[tenant_id]


def calendar_for(tenant_id: str, settings: Settings) -> CalendarProvider:
    if settings.calendar_provider == "google":
        from intellitech.integrations.calendar import GoogleCalendarProvider

        return GoogleCalendarProvider(_token_file(settings, tenant_id))
    if tenant_id not in _fake_calendar:
        path = f"{settings.fake_state_dir}/calendar_{tenant_id}.json" if settings.fake_state_dir else None
        _fake_calendar[tenant_id] = FakeCalendarProvider(path)
    return _fake_calendar[tenant_id]


def llm_for(settings: Settings, bot: str, on_usage: UsageHook | None = None) -> LLM:
    if settings.llm_provider == "claude":
        if not settings.anthropic_api_key:
            raise RuntimeError("INTELLITECH_ANTHROPIC_API_KEY is required when llm_provider=claude")
        return ClaudeLLM(settings.anthropic_api_key, settings.anthropic_model, on_usage=on_usage, bot=bot)
    return RuleBasedLLM(on_usage)


def ledger_for(tenant_id: str, settings: Settings) -> LedgerAdapter:
    return StagingOnlyLedger()


def store_for(settings: Settings) -> DocumentStore:
    if settings.document_store == "s3":
        from intellitech.storage import S3DocumentStore

        if not settings.s3_bucket or not settings.s3_kms_key_id:
            raise RuntimeError("INTELLITECH_S3_BUCKET and INTELLITECH_S3_KMS_KEY_ID are required for s3 storage")
        return S3DocumentStore(settings.s3_bucket, settings.s3_kms_key_id)
    return LocalDocumentStore(settings.document_store_path)


def reset_fakes() -> None:
    _fake_mail.clear()
    _fake_calendar.clear()
