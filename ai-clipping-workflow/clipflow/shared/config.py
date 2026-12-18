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

    # ---- AI model routing (proposal section 07) ----
    # First pass on every event: "ollama" (local Qwen/Llama) or "rules" (no model; tests and offline runs).
    first_pass_provider: str = "rules"
    ollama_url: str = "http://ollama:11434"
    ollama_model: str = "qwen3:8b"
    # Difficult highlight review and titles: "gemini", "openai", "claude" or "none" (first pass decides alone).
    review_provider: str = "none"
    # Weekly strategy memo with a higher-capability model, only once there is enough data. "none" disables it.
    strategy_provider: str = "none"
    strategy_model: str | None = None
    strategy_min_publications: int = 20
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.8-flash"
    gemini_input_cost_per_mtok: float = 1.50  # set to your current rate card
    gemini_output_cost_per_mtok: float = 7.50
    openai_api_key: str | None = None
    openai_model: str = "gpt-5.4-mini"
    openai_input_cost_per_mtok: float = 0.75
    openai_output_cost_per_mtok: float = 4.50
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-haiku-5-5"
    anthropic_input_cost_per_mtok: float = 1.0
    anthropic_output_cost_per_mtok: float = 5.0
    llm_timeout_s: float = 60.0
    transcriber: str = "provided"  # "provided" (creator/partner transcript), "faster_whisper"
    whisper_model: str = "large-v3-turbo"
    mediapipe_face_model: str = "/opt/models/blaze_face_short_range.tflite"

    # ---- production worker (GPU) ----
    # "cpu": the main worker renders; "agent": a GPU agent you run (local GPU); "runpod": agent on a RunPod pod
    # that is started when GPU work is waiting and stopped after it has been idle.
    gpu_backend: str = "cpu"
    gpu_agent_token: str | None = None
    gpu_task_lease_s: int = 1800
    runpod_api_key: str | None = None
    runpod_pod_id: str | None = None
    runpod_api_url: str = "https://api.runpod.io/v2"
    runpod_idle_minutes: int = 10
    runpod_max_session_minutes: int = 240
    video_encoder: str = "libx264"  # h264_nvenc on an NVIDIA GPU

    # Publishing: "fake" or "google" for YouTube. TikTok and Instagram start as manual queues.
    youtube_provider: str = "fake"
    youtube_privacy: str = "private"  # keep uploads private until the pilot sign-off; then "public"
    google_token_dir: str = "./data/tokens"
    instagram_provider: str = "fake"  # "graph" for the Instagram Graph API (verified Meta access required)
    instagram_graph_version: str = "v24.0"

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

    # Schema: tests and local runs create tables directly; deployments run Alembic migrations instead.
    auto_create_schema: bool = True
    public_base_url: str | None = None  # https URL Caddy serves (Twitch webhook, GPU agents)

    max_job_attempts: int = 5
    retry_base_seconds: float = 5.0
    api_key: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
