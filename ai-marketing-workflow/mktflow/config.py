"""Settings, read from MKTFLOW_* environment variables (or .env)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MKTFLOW_", env_file=".env", extra="ignore")

    # "development" allows stand-ins and header-based identity; "production" refuses unsafe settings (checks.py).
    environment: str = "development"
    database_url: str = "sqlite:///./data/mktflow.db"
    public_base_url: str = "http://localhost:8000"  # links in emails, landing pages, booking and unsubscribe pages

    # ---- identity ------------------------------------------------------------------------------
    # "alb": staff sign in through the load balancer (Cognito with MFA, or an OIDC provider); the API verifies the
    #        load balancer's signed x-amzn-oidc-data token.
    # "dev": the caller names themselves with X-User-Email (development only).
    auth_mode: str = "dev"
    alb_arn: str = ""
    aws_region: str = "us-east-1"
    platform_admins: str = ""  # emails allowed to create businesses and use the management API (comma separated)
    link_secret: str = "dev-only-link-secret-change-me"  # HMAC key for unsubscribe and meeting links and event-signing secrets

    # ---- AI ------------------------------------------------------------------------------------
    llm_provider: str = "fake"  # fake | claude
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    llm_monthly_budget_usd: float = 200.0  # per business; per-agent caps live in AgentControl
    llm_input_cost_per_mtok: float = 3.0
    llm_output_cost_per_mtok: float = 15.0
    approved_ai_vendors: str = "anthropic"

    # ---- documents -----------------------------------------------------------------------------
    document_store: str = "local"  # local | s3
    document_store_path: str = "./data/documents"
    s3_bucket: str | None = None
    s3_kms_key_id: str | None = None
    malware_scanner: str = "basic"  # basic (development) | clamav | guardduty
    clamav_host: str = "clamav"
    clamav_port: int = 3310
    max_upload_mb: int = 25

    # ---- outreach guardrails (businesses can only tighten these) ---------------------------------
    email_daily_limit: int = 200  # outbound sequence emails per business per day
    email_hourly_limit: int = 40
    sequence_max_steps: int = 5
    attribution_window_days: int = 30
    min_sample_leads: int = 30  # below this, channel comparisons are labelled "too early to tell"
    min_sample_customers: int = 5

    # ---- providers -----------------------------------------------------------------------------
    mail_provider: str = "fake"  # fake | ses
    mail_from: str = "noreply@example.com"  # platform mail (sign-in, alerts); outreach uses each business's identity
    billing_provider: str = "fake"  # fake | stripe
    stripe_api_key: str | None = None
    stripe_webhook_secret: str | None = None
    lead_data_provider: str = "none"  # none | fake | apollo (needs MKTFLOW_APOLLO_API_KEY and a contract)
    apollo_api_key: str | None = None
    fake_state_dir: str = "./data/fake"
    apps_dir: str = ""  # dashboard, portal, studio, sales and manage pages; default: the repository's apps/ folder
    business_configs_dir: str = ""  # business-configs/*.json; default: the repository's business-configs/ folder

    # ---- operations ----------------------------------------------------------------------------
    teams_webhook_url: str | None = None
    approval_escalation_hours: int = 48
    lead_response_hours: int = 24  # a new inbound lead not worked by then: remind the owner
    metrics_token: str | None = None
    otel_exporter_endpoint: str | None = None  # e.g. https://us.cloud.langfuse.com/api/public/otel
    otel_exporter_headers: str | None = None
    service_name: str = "mktflow"
    management_token: str | None = None  # second factor for the management API (agent controls), with platform admin

    # ---- privacy -------------------------------------------------------------------------------
    contact_retention_days: int = 730  # contacts with no activity and no customer relationship are deleted after this
    message_retention_days: int = 400

    # ---- runtime -------------------------------------------------------------------------------
    job_max_attempts: int = 5
    job_backoff_base_seconds: float = 30.0
    job_lease_seconds: int = 900
    rate_limit_per_minute: int = 600
    timezone: str = "America/New_York"
    daily_check_at: str = "06:30"

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def platform_admin_emails(self) -> set[str]:
        return {e.strip().lower() for e in self.platform_admins.split(",") if e.strip()}

    @property
    def ai_vendors(self) -> set[str]:
        return {v.strip() for v in self.approved_ai_vendors.split(",") if v.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
