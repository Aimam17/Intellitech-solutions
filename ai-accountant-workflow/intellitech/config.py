"""Runtime settings, read from environment variables (prefix ``INTELLITECH_``) or a .env file."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INTELLITECH_", env_file=".env", extra="ignore")

    # Storage
    database_url: str = "sqlite:///./intellitech.db"
    document_store: str = "local"  # "local" or "s3"
    document_store_path: str = "./data/documents"
    s3_bucket: str | None = None
    s3_kms_key_id: str | None = None

    # Model provider: "claude" for the Anthropic API, "fake" for deterministic local runs and tests.
    llm_provider: str = "fake"
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    llm_monthly_budget_usd: float = 40.0
    # USD per million tokens, for cost tracking. Set these to your contracted rates.
    llm_input_cost_per_mtok: float = 3.0
    llm_output_cost_per_mtok: float = 15.0

    # Integrations: "google" for the real Gmail / Calendar APIs, "fake" for in-memory stand-ins.
    mail_provider: str = "fake"
    calendar_provider: str = "fake"
    # Where the stand-in mailbox/calendar keep state so the API and workers share it. Empty = in memory.
    fake_state_dir: str = "./data/fake"
    google_credentials_file: str | None = None  # OAuth client secrets JSON
    google_token_file: str = "./data/google_token.json"
    google_delegated_user: str = "me"

    # Governance switches. Everything starts in the safest mode the proposal describes.
    email_auto_send_enabled: bool = False  # draft-only until accuracy is established
    reminder_auto_send_enabled: bool = False  # "Automatic after pilot validation"
    classification_confidence_threshold: float = 0.80

    # Firm profile used by the secretary
    firm_timezone: str = "America/New_York"
    business_hours_start: int = 9
    business_hours_end: int = 17
    meeting_length_minutes: int = 60

    # Queue
    max_job_attempts: int = 5
    retry_base_seconds: float = 2.0
    api_key: str | None = None  # when set, the API requires header X-API-Key


@lru_cache
def get_settings() -> Settings:
    return Settings()
