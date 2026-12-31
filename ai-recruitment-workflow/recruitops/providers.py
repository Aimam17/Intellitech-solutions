"""Builds the adapters each agency uses, according to settings."""

from __future__ import annotations

import json
import os
from pathlib import Path

from recruitops.config import Settings
from recruitops.integrations.alerts import Alerts
from recruitops.integrations.ats import ATS, BullhornATS, FakeATS, FakeGreenhouse, GreenhouseHarvestV3, LeverATS, PortalATS
from recruitops.integrations.billing import Billing, FakeBilling, StripeBilling
from recruitops.integrations.calendar import CalendarProvider, FakeCalendarProvider
from recruitops.integrations.embeddings import Embeddings, FakeEmbeddings, VoyageEmbeddings
from recruitops.integrations.jobboards import FakeJobBoards, JobBoards, LiveJobBoards
from recruitops.integrations.llm import LLM, ClaudeLLM, FakeLLM, UsageHook
from recruitops.integrations.mail import FakeMailProvider, MailProvider
from recruitops.integrations.sms import FakeSMS, SMSProvider, TwilioSMS
from recruitops.integrations.verification import FakeVerification, ManualVerification, VerificationProvider
from recruitops.storage import DocumentStore, LocalDocumentStore

_fake_mail: dict[str, FakeMailProvider] = {}
_fake_calendar: dict[str, FakeCalendarProvider] = {}
_fake_billing = FakeBilling()


def _token_file(settings: Settings, tenant_id: str) -> str:
    """Path of an agency's Google OAuth token. On ECS the tokens arrive as one secret (RECRUITOPS_GOOGLE_TOKENS, a JSON
    object keyed by agency id) and are written to a private temp file, since containers have no persistent disk."""
    tokens = os.environ.get("RECRUITOPS_GOOGLE_TOKENS")
    if tokens:
        entry = json.loads(tokens).get(tenant_id)
        if entry:
            directory = Path(os.environ.get("TMPDIR", "/tmp")) / "recruitops-google"
            directory.mkdir(mode=0o700, exist_ok=True)
            path = directory / f"{tenant_id}.json"
            if not path.exists():
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump(entry, f)
            return str(path)
    return settings.google_token_file.replace("{tenant}", tenant_id)


_demo: dict[str, bool] = {}


def is_demo(tenant_id: str | None) -> bool:
    """A demo agency (``recruitops-admin seed-demo`` (recruitops.demo_agency)) always gets fake mail, calendar and text providers."""
    if not tenant_id:
        return False
    if tenant_id not in _demo:
        from recruitops.db import session_scope
        from recruitops.models import Tenant

        with session_scope() as s:
            t = s.get(Tenant, tenant_id)
            flag = bool(t and (t.settings or {}).get("demo"))
        if not flag:
            return False  # not cached: an agency can be marked demo after its first lookup, never unmarked
        _demo[tenant_id] = True
    return _demo[tenant_id]


def mail_for(tenant_id: str, settings: Settings) -> MailProvider:
    if settings.mail_provider == "google" and not is_demo(tenant_id):
        from recruitops.integrations.mail import GmailProvider

        return GmailProvider(None, _token_file(settings, tenant_id))
    if tenant_id not in _fake_mail:
        path = f"{settings.fake_state_dir}/mail_{tenant_id}.json" if settings.fake_state_dir else None
        _fake_mail[tenant_id] = FakeMailProvider(path)
    return _fake_mail[tenant_id]


def calendar_for(tenant_id: str, settings: Settings) -> CalendarProvider:
    if settings.calendar_provider == "google" and not is_demo(tenant_id):
        from recruitops.integrations.calendar import GoogleCalendarProvider

        return GoogleCalendarProvider(_token_file(settings, tenant_id))
    if tenant_id not in _fake_calendar:
        path = f"{settings.fake_state_dir}/calendar_{tenant_id}.json" if settings.fake_state_dir else None
        _fake_calendar[tenant_id] = FakeCalendarProvider(path)
    return _fake_calendar[tenant_id]


def sms_for(tenant_id: str, settings: Settings) -> SMSProvider | None:
    """None when text reminders are off. Demo agencies always get the stand-in."""
    if settings.sms_provider == "off":
        return None
    if settings.sms_provider == "twilio" and not is_demo(tenant_id):
        if not (settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number):
            return None
        return TwilioSMS(settings.twilio_account_sid, settings.twilio_auth_token, settings.twilio_from_number)
    return FakeSMS()


def llm_for(settings: Settings, on_usage: UsageHook | None = None) -> LLM:
    if settings.llm_provider == "claude":
        if not settings.anthropic_api_key:
            raise RuntimeError("RECRUITOPS_ANTHROPIC_API_KEY is required when llm_provider=claude")
        return ClaudeLLM(settings.anthropic_api_key, settings.anthropic_model, on_usage=on_usage)
    return FakeLLM(on_usage)


def _employer_creds(env: str, employer) -> dict:
    creds = json.loads(os.environ.get(env, "{}")).get(employer.id)
    if not creds:
        raise RuntimeError(f"no {employer.ats} credentials stored for employer {employer.id} ({env})")
    return creds


def ats_for(employer, settings: Settings) -> ATS:
    if employer.ats in ("lever", "bullhorn"):
        if settings.ats_provider != "live":
            return FakeATS(employer.ats)
        if employer.ats == "lever":
            c = _employer_creds("RECRUITOPS_LEVER_CREDENTIALS", employer)
            return LeverATS(api_key=c.get("api_key"), bearer=c.get("access_token"), perform_as=c["perform_as"],
                            api_base=settings.lever_api_base)
        c = _employer_creds("RECRUITOPS_BULLHORN_CREDENTIALS", employer)
        return BullhornATS(client_id=c["client_id"], client_secret=c["client_secret"], refresh_token=c["refresh_token"],
                           token_url=settings.bullhorn_token_url, login_url=settings.bullhorn_login_url)
    if employer.ats != "greenhouse":
        return PortalATS()
    if settings.ats_provider not in ("greenhouse", "live"):
        return FakeGreenhouse()
    creds = json.loads(os.environ.get("RECRUITOPS_GREENHOUSE_CREDENTIALS", "{}")).get(employer.id)
    if not creds:
        raise RuntimeError(f"no Greenhouse Harvest v3 credentials stored for employer {employer.id}")
    return GreenhouseHarvestV3(creds["client_id"], creds["client_secret"], token_url=settings.greenhouse_token_url,
                               api_base=settings.greenhouse_api_base, source_id=employer.ats_config.get("source_id"))


def billing_for(settings: Settings) -> Billing:
    if settings.billing_provider == "stripe":
        if not settings.stripe_api_key:
            raise RuntimeError("RECRUITOPS_STRIPE_API_KEY is required when billing_provider=stripe")
        return StripeBilling(settings.stripe_api_key)
    return _fake_billing


def verifier_for(settings: Settings) -> VerificationProvider:
    if settings.verification_provider == "manual":
        return ManualVerification()
    return FakeVerification()


def job_boards_for(settings: Settings) -> JobBoards:
    return LiveJobBoards() if settings.job_board_fetch == "live" else FakeJobBoards()


def alerts_for(settings: Settings) -> Alerts:
    return Alerts(settings.teams_webhook_url)


def embeddings_for(settings: Settings) -> Embeddings | None:
    if settings.embedding_provider == "voyage":
        if not settings.voyage_api_key:
            raise RuntimeError("RECRUITOPS_VOYAGE_API_KEY is required when embedding_provider=voyage")
        return VoyageEmbeddings(settings.voyage_api_key, settings.voyage_model)
    if settings.embedding_provider == "fake":
        return FakeEmbeddings()
    return None


def store_for(settings: Settings) -> DocumentStore:
    if settings.document_store == "s3":
        from recruitops.storage import S3DocumentStore

        if not settings.s3_bucket or not settings.s3_kms_key_id:
            raise RuntimeError("RECRUITOPS_S3_BUCKET and RECRUITOPS_S3_KMS_KEY_ID are required for s3 storage")
        return S3DocumentStore(settings.s3_bucket, settings.s3_kms_key_id)
    return LocalDocumentStore(settings.document_store_path)


def reset_fakes() -> None:
    global _fake_billing
    _fake_mail.clear()
    _fake_calendar.clear()
    _demo.clear()
    FakeSMS.sent = []
    _fake_billing = FakeBilling()
    FakeGreenhouse.submitted = []
    FakeATS.submitted = []
    Alerts.sent = []
    FakeVerification._requests = {}
    FakeJobBoards.boards = {}
