"""Settings, read from EBOOKFLOW_* environment variables (or .env)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EBOOKFLOW_", env_file=".env", extra="ignore")

    # ---- deployment ------------------------------------------------------------------------------
    environment: str = "development"
    app_version: str = "dev"
    database_url: str = "sqlite:///./data/ebookflow.db"
    public_base_url: str = "http://localhost:8000"

    # ---- staff sign-in ---------------------------------------------------------------------------
    auth_mode: str = "dev"  # dev | alb (load balancer OIDC / Cognito, verified ES256 header)
    alb_arn: str = ""
    aws_region: str = "us-east-1"
    platform_admins: str = ""  # emails allowed to create studios (comma separated)
    download_secret: str = "dev-only-download-secret-change-me"  # HMAC key for customer download links
    download_link_days: int = 30
    download_limit: int = 10  # downloads per order line

    # ---- AI providers ----------------------------------------------------------------------------
    llm_provider: str = "fake"  # fake | claude
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    llm_input_cost_per_mtok: float = 3.0
    llm_output_cost_per_mtok: float = 15.0
    image_provider: str = "fake"  # fake | openai
    openai_api_key: str | None = None
    openai_image_model: str = "gpt-image-2"
    image_cost_usd: float = 0.07  # per generated illustration (medium quality, square); for production costing
    tts_provider: str = "fake"  # fake | elevenlabs
    elevenlabs_api_key: str | None = None
    elevenlabs_voice_id: str = ""
    elevenlabs_model: str = "eleven_multilingual_v2"
    tts_cost_per_1k_chars: float = 0.10

    # ---- commerce --------------------------------------------------------------------------------
    shopify_provider: str = "fake"  # fake | shopify
    shopify_shop: str = ""  # your-store.myshopify.com
    shopify_client_id: str | None = None  # Dev Dashboard app (client credentials grant)
    shopify_client_secret: str | None = None
    shopify_api_version: str = "2026-10"
    shopify_webhook_secret: str | None = None  # the app's client secret signs webhooks
    print_provider: str = "fake"  # fake | lulu
    lulu_client_key: str | None = None
    lulu_client_secret: str | None = None
    lulu_api_base: str = "https://api.lulu.com"
    lulu_pod_package_id: str = "0850X0850FCPRESS080CW444GXX"  # 8.5x8.5 full colour paperback (confirm in Lulu's calculator)
    mail_provider: str = "fake"  # fake | ses (customer download emails)
    mail_from: str = "Studio <books@example.com>"
    alert_webhook_url: str | None = None  # Microsoft Teams Workflows webhook (from Secrets Manager)

    # ---- storage ---------------------------------------------------------------------------------
    document_store: str = "local"  # local | s3
    document_store_path: str = "./data/assets"
    s3_bucket: str | None = None
    s3_kms_key_id: str | None = None
    max_upload_mb: int = 25
    malware_scanner: str = "basic"  # basic | clamav | guardduty (uploaded reports and reference art)
    clamav_host: str = "clamav"
    clamav_port: int = 3310
    fake_state_dir: str = "./data/fake"

    # ---- budgets and guardrails ------------------------------------------------------------------
    # Monthly spend caps per agent in USD (JSON); work pauses (does not fail) when an agent's cap is reached.
    agent_budgets_usd: str = ('{"trend": 20, "writer": 60, "illustrator": 160, "video": 260, "qa": 20, '
                              '"marketing": 20, "book": 5}')
    story_budget_usd: float = 105.0  # hard cap per story package (proposal: $22-$105, target $50)
    ad_daily_cap_usd: float = 50.0  # no campaign may exceed this daily budget
    ad_monthly_cap_usd: float = 500.0  # all campaigns together, per month
    ad_approval_threshold_usd: float = 0.0  # any spend needs approval (raise to auto-approve tiny tests)
    po_approval_always: bool = True  # purchase orders always need a person
    refund_auto_limit_usd: float = 0.0  # refunds up to this amount may be auto-drafted for one-click approval

    # ---- production ------------------------------------------------------------------------------
    trim_inches: float = 8.5  # square picture book
    bleed_inches: float = 0.125
    print_dpi: int = 300
    video_width: int = 1920
    video_height: int = 1080
    promo_seconds: int = 20

    # ---- runtime ---------------------------------------------------------------------------------
    job_max_attempts: int = 5
    job_backoff_base_seconds: float = 30.0
    job_lease_seconds: int = 1800  # rendering can be slow
    rate_limit_per_minute: int = 300
    studio_timezone: str = "America/New_York"
    weekly_report_day: int = 0  # Monday
    trend_report_at: str = "07:00"
    reconcile_at: str = "06:00"

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def platform_admin_emails(self) -> set[str]:
        return {e.strip().lower() for e in self.platform_admins.split(",") if e.strip()}

    def agent_budget(self, agent: str) -> float | None:
        import json

        return json.loads(self.agent_budgets_usd or "{}").get(agent)


@lru_cache
def get_settings() -> Settings:
    return Settings()
