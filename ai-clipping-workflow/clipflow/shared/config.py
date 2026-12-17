"""Settings from environment variables (prefix ``CLIPFLOW_``) or a .env file."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CLIPFLOW_", env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./clipflow.db"
    # "celery" sends jobs to Valkey/Redis workers; "inline" leaves them in the database for drain() (tests, demo).
    queue_mode: str = "inline"
    broker_url: str = "redis://localhost:6379/0"

    # Media storage: "local" or "s3" (S3 or Cloudflare R2 via endpoint_url)
    storage_backend: str = "local"
    storage_path: str = "./data/media"
    s3_bucket: str | None = None
    s3_endpoint_url: str | None = None
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    caption_font: str = "DejaVu Sans"

    # Models: "claude" for the Anthropic API, "fake" for deterministic local runs.
    llm_provider: str = "fake"
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-haiku-5-5"  # small model for candidate ranking
    anthropic_review_model: str = "claude-sonnet-5-5"  # larger model only for complex review / weekly strategy
    llm_input_cost_per_mtok: float = 1.0
    llm_output_cost_per_mtok: float = 5.0
    transcriber: str = "provided"  # "provided" (creator/partner transcript), "faster_whisper"

    # Publishing: "fake" or "google" for YouTube. TikTok and Instagram start as manual queues.
    youtube_provider: str = "fake"
    google_token_dir: str = "./data/tokens"

    # Twitch EventSub
    twitch_eventsub_secret: str | None = None

    # Budget (proposal section 11): monthly technology ceiling with alerts at 50/80/100%.
    monthly_tech_budget_usd: float = 300.0
    # Allocation of compute cost per minute of media processed/rendered (tune to your VPS/GPU bill).
    processing_cost_per_source_min: float = 0.002
    render_cost_per_output_min: float = 0.01
    # Expected qualifying views and approval probability used before there is history.
    default_expected_views: int = 20000
    default_p_approval: float = 0.6
    contribution_target_usd: float = 10.0

    # Scoring thresholds (proposal section 05) -- unvalidated, tune on pilot data.
    score_high: float = 80.0
    score_review: float = 65.0
    explore_share: float = 0.20
    daily_clip_capacity: int = 9

    # Retention (proposal section 09), days
    retain_raw_days: int = 7
    retain_intermediate_days: int = 2
    retain_output_days: int = 90

    max_job_attempts: int = 5
    retry_base_seconds: float = 5.0
    api_key: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
