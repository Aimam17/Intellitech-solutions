"""Builds adapters from settings. Fakes are shared per process so tests and the demo can inspect them."""

from __future__ import annotations

from ebookflow.config import Settings
from ebookflow.integrations.commerce import (
    Alerts,
    FakeMailer,
    FakePrinter,
    FakeShop,
    LuluPrinter,
    Mailer,
    Printer,
    SesMailer,
    Shop,
    ShopifyAdmin,
)
from ebookflow.integrations.llm import LLM, ClaudeLLM, FakeLLM, UsageHook
from ebookflow.integrations.media import ElevenLabsTTS, FakeImages, FakeTTS, ImageProvider, OpenAIImages, TTSProvider
from ebookflow.storage import DocumentStore, LocalDocumentStore

_shopify: ShopifyAdmin | None = None


def _require(value: str | None, name: str) -> str:
    if not value:
        raise RuntimeError(f"EBOOKFLOW_{name} is required for this provider")
    return value


def llm_for(settings: Settings, on_usage: UsageHook | None = None) -> LLM:
    if settings.llm_provider == "claude":
        return ClaudeLLM(_require(settings.anthropic_api_key, "ANTHROPIC_API_KEY"), settings.anthropic_model, on_usage)
    return FakeLLM(on_usage)


def images_for(settings: Settings) -> ImageProvider:
    if settings.image_provider == "openai":
        return OpenAIImages(_require(settings.openai_api_key, "OPENAI_API_KEY"), settings.openai_image_model,
                            settings.image_cost_usd)
    return FakeImages()


def tts_for(settings: Settings) -> TTSProvider:
    if settings.tts_provider == "elevenlabs":
        return ElevenLabsTTS(_require(settings.elevenlabs_api_key, "ELEVENLABS_API_KEY"), settings.elevenlabs_voice_id,
                             settings.elevenlabs_model, settings.tts_cost_per_1k_chars)
    return FakeTTS()


def shopify_for(settings: Settings) -> Shop:
    global _shopify
    if settings.shopify_provider == "shopify":
        if _shopify is None:  # keep the token cache across jobs
            _shopify = ShopifyAdmin(settings.shopify_shop, _require(settings.shopify_client_id, "SHOPIFY_CLIENT_ID"),
                                    _require(settings.shopify_client_secret, "SHOPIFY_CLIENT_SECRET"),
                                    settings.shopify_api_version)
        return _shopify
    return FakeShop()


def printer_for(settings: Settings) -> Printer:
    if settings.print_provider == "lulu":
        return LuluPrinter(_require(settings.lulu_client_key, "LULU_CLIENT_KEY"),
                           _require(settings.lulu_client_secret, "LULU_CLIENT_SECRET"), settings.lulu_api_base)
    return FakePrinter()


def mailer_for(settings: Settings) -> Mailer:
    if settings.mail_provider == "ses":
        return SesMailer(settings.mail_from, settings.aws_region)
    return FakeMailer()


def alerts_for(settings: Settings) -> Alerts:
    return Alerts(settings.alert_webhook_url)


def store_for(settings: Settings) -> DocumentStore:
    if settings.document_store == "s3":
        from ebookflow.storage import S3DocumentStore

        return S3DocumentStore(_require(settings.s3_bucket, "S3_BUCKET"), _require(settings.s3_kms_key_id, "S3_KMS_KEY_ID"))
    return LocalDocumentStore(settings.document_store_path)


def reset_fakes() -> None:
    global _shopify
    _shopify = None
    FakeShop.reset()
    FakePrinter.reset()
    FakeMailer.reset()
    Alerts.sent = []
