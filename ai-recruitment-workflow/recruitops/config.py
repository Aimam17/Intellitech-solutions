"""Settings, read from RECRUITOPS_* environment variables (or .env)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RECRUITOPS_", env_file=".env", extra="ignore")

    # "development" allows stand-ins and header-based identity; "production" refuses unsafe settings
    # (recruitops/checks.py).
    environment: str = "development"
    database_url: str = "sqlite:///./data/recruitops.db"
    public_base_url: str = "http://localhost:8000"  # links in candidate/employer emails

    # ---- identity ------------------------------------------------------------------------------
    # "alb": staff sign in through the AWS load balancer's OIDC action (Google Workspace / Entra ID with MFA);
    #        the API verifies the load balancer's signed x-amzn-oidc-data token.
    # "dev": the caller names themselves with X-User-Email (development only).
    auth_mode: str = "dev"
    alb_arn: str = ""  # the token's "signer" must equal this load balancer
    aws_region: str = "us-east-1"
    platform_admins: str = ""  # emails allowed to create agencies (comma separated)
    portal_link_days: int = 14  # candidate / employer magic links expire after this
    portal_secret: str = "dev-only-portal-secret-change-me"  # HMAC key for portal tokens (32+ chars in production)

    # ---- AI ------------------------------------------------------------------------------------
    llm_provider: str = "fake"  # fake | claude
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    llm_monthly_budget_usd: float = 150.0
    # Optional platform-wide ceiling on any one agency's monthly AI spend, whatever its package (agent-check --live).
    llm_budget_ceiling_usd: float | None = None
    llm_input_cost_per_mtok: float = 3.0
    llm_output_cost_per_mtok: float = 15.0

    # ---- providers -----------------------------------------------------------------------------
    mail_provider: str = "fake"  # fake | google
    calendar_provider: str = "fake"  # fake | google
    google_token_file: str = "./data/google_token_{tenant}.json"
    fake_state_dir: str = "./data/fake"
    ats_provider: str = "portal"  # portal (fakes for external ATSs) | live (call Greenhouse/Lever/Bullhorn); per employer: Employer.ats
    greenhouse_token_url: str = "https://auth.greenhouse.io/token"
    greenhouse_api_base: str = "https://harvest.greenhouse.io/v3"
    billing_provider: str = "fake"  # fake | stripe
    stripe_api_key: str | None = None
    stripe_webhook_secret: str | None = None
    verification_provider: str = "fake"  # fake | manual
    # Opt-in interview reminders by text. "off" (default) hides the opt-in; "fake" records texts in memory (local
    # runs, tests); "twilio" needs the three secrets below.
    sms_provider: str = "off"  # off | fake | twilio
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_from_number: str | None = None
    sms_reminder_hours: int = 24  # how long before an interview the reminder goes out
    job_board_fetch: str = "fake"  # fake | live (public Greenhouse/Lever job-board APIs)

    # Lever and Bullhorn credentials arrive as JSON secrets keyed by employer id (RECRUITOPS_LEVER_CREDENTIALS,
    # RECRUITOPS_BULLHORN_CREDENTIALS); these are the endpoints.
    lever_api_base: str = "https://api.lever.co/v1"
    bullhorn_token_url: str = "https://auth.bullhornstaffing.com/oauth/token"
    bullhorn_login_url: str = "https://rest.bullhornstaffing.com/rest-services/login"
    # Semantic talent-pool search (pgvector). "none" keeps keyword search only.
    embedding_provider: str = "none"  # none | fake | voyage
    voyage_api_key: str | None = None
    voyage_model: str = "voyage-4"
    semantic_min_similarity: float = 0.55

    # ---- operations ----------------------------------------------------------------------------
    teams_webhook_url: str | None = None  # Teams Workflows webhook for operator alerts (Secrets Manager)
    approval_escalation_hours: int = 24  # pending approvals older than this are escalated
    metrics_token: str | None = None  # bearer token for /metrics (Prometheus); unset = /metrics is off
    otel_exporter_endpoint: str | None = None  # OTLP/HTTP traces, e.g. https://us.cloud.langfuse.com/api/public/otel
    otel_exporter_headers: str | None = None  # "Authorization=Basic …" (Langfuse keys), from Secrets Manager
    service_name: str = "recruitops"

    # ---- documents -----------------------------------------------------------------------------
    document_store: str = "local"  # local | s3
    document_store_path: str = "./data/documents"
    s3_bucket: str | None = None
    s3_kms_key_id: str | None = None
    # basic (development), clamav (clamd), guardduty (S3 objects tagged by GuardDuty Malware Protection)
    malware_scanner: str = "basic"
    document_parser: str = "pypdf"  # pypdf | docling (optional extra; better tables and layouts)
    clamav_host: str = "clamav"
    clamav_port: int = 3310
    max_upload_mb: int = 15

    # ---- governance switches -------------------------------------------------------------------
    # First contact with a person is always reviewed. Templated messages to engaged candidates
    # (scheduling, assessment links) may go out automatically when this is on.
    transactional_auto_send_enabled: bool = True
    outreach_daily_limit: int = 80  # per agency, first-contact emails
    # Jurisdictions whose AI-in-hiring rules the workflow applies (see docs/compliance.md).
    aedt_notice_business_days: int = 10  # NYC Local Law 144: notice at least 10 business days before use
    adverse_explanation_days: int = 30  # Colorado SB 26-189: explanation within 30 days of an adverse outcome
    fcra_pre_adverse_wait_business_days: int = 5
    impact_ratio_alert_threshold: float = 0.8  # four-fifths rule of thumb for monitoring alerts
    fee_percent_min: float = 12.0  # direct-hire fee range an agreement may use (percent of base salary)
    fee_percent_max: float = 20.0
    outreach_follow_up_days: int = 5  # one follow-up after a first contact with no reply (still reviewed)
    interview_max_reschedules: int = 2  # candidate self-service; after this a coordinator takes over
    access_review_days: int = 90
    careerai_counsel_signed_off: bool = False  # live Stripe charges to candidates stay off until counsel signs off
    careerai_enabled: bool = False  # candidate subscriptions: off until counsel has reviewed (docs/commercial.md)
    candidate_retention_days: int = 730  # inactive candidates are anonymized after this
    record_retention_years: int = 4  # California ADS records: 4 years; Colorado: 3

    # ---- runtime -------------------------------------------------------------------------------
    job_max_attempts: int = 5
    job_backoff_base_seconds: float = 30.0
    job_lease_seconds: int = 900
    rate_limit_per_minute: int = 300
    firm_timezone: str = "America/New_York"
    business_hours_start: int = 9
    business_hours_end: int = 17
    daily_report_at: str = "17:00"
    poll_mail_minutes: int = 5
    job_board_scan_hours: int = 24

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def platform_admin_emails(self) -> set[str]:
        return {e.strip().lower() for e in self.platform_admins.split(",") if e.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
