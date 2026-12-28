"""Settings, read from FLOORFLOW_* environment variables (or .env)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FLOORFLOW_", env_file=".env", extra="ignore")

    # "development" allows stand-ins and header-based identity; "production" refuses unsafe settings (checks.py).
    environment: str = "development"
    database_url: str = "sqlite:///./data/floorflow.db"
    public_base_url: str = "http://localhost:8000"  # links in emails and proposals

    # ---- identity ------------------------------------------------------------------------------
    # "alb": contractor staff sign in through the load balancer (Cognito with MFA, or the company's OIDC provider);
    #        the API verifies the load balancer's signed x-amzn-oidc-data token.
    # "dev": the caller names themselves with X-User-Email (development only).
    auth_mode: str = "dev"
    alb_arn: str = ""
    aws_region: str = "us-east-1"
    platform_admins: str = ""  # emails allowed to create companies and use the management API (comma separated)
    portal_link_days: int = 30  # homeowner sign-in links
    portal_secret: str = "dev-only-portal-secret-change-me"  # HMAC key for access tokens (32+ chars in production)

    # ---- AI ------------------------------------------------------------------------------------
    llm_provider: str = "fake"  # fake | claude
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    llm_monthly_budget_usd: float = 150.0  # per company; per-agent caps live in AgentControl
    llm_input_cost_per_mtok: float = 3.0
    llm_output_cost_per_mtok: float = 15.0
    # Floor segmentation: "classic" (OpenCV GrabCut seeded from the lower image, development and fallback) or
    # "sam2" (a SAM 2 inference endpoint: SageMaker or any HTTP service returning a mask).
    segmenter: str = "classic"
    sam2_endpoint: str = ""
    approved_ai_vendors: str = "anthropic,sam2-self-hosted"

    # ---- documents -----------------------------------------------------------------------------
    document_store: str = "local"  # local | s3
    document_store_path: str = "./data/documents"
    s3_bucket: str | None = None
    s3_kms_key_id: str | None = None
    malware_scanner: str = "basic"  # basic (development) | clamav | guardduty
    clamav_host: str = "clamav"
    clamav_port: int = 3310
    max_upload_mb: int = 60  # room scans and short guided videos
    max_image_side: int = 2400  # photos are downscaled for processing (originals kept)

    # ---- estimating defaults (contractors override every one) -----------------------------------------
    pattern_extra_waste: str = "straight:0,diagonal:0.05,herringbone:0.10,chevron:0.12,brick:0.02"
    measurement_tolerance: float = 0.05  # verified vs. estimated area: beyond 5% a final proposal needs re-review
    proposal_valid_days: int = 30

    # ---- providers -----------------------------------------------------------------------------
    mail_provider: str = "fake"  # fake | ses
    mail_from: str = "noreply@example.com"
    billing_provider: str = "fake"  # fake | stripe
    stripe_api_key: str | None = None
    stripe_webhook_secret: str | None = None
    stripe_prices: str = ""  # module=price_id,... for self-serve checkout (measure, estimate, crm, white_label)
    fake_state_dir: str = "./data/fake"
    apps_dir: str = ""  # contractor/homeowner/visualizer/manage pages; default: the repository's apps/ folder

    # ---- operations ----------------------------------------------------------------------------
    teams_webhook_url: str | None = None
    approval_escalation_hours: int = 48
    lead_response_hours: int = 24  # a new authorized request not answered by then: remind the contractor
    metrics_token: str | None = None
    otel_exporter_endpoint: str | None = None  # e.g. https://us.cloud.langfuse.com/api/public/otel
    otel_exporter_headers: str | None = None
    service_name: str = "floorflow"
    management_token: str | None = None  # second factor for the management API (agent controls), with platform admin

    # ---- privacy -------------------------------------------------------------------------------
    homeowner_retention_days: int = 730  # inactive homeowner projects and images are deleted after this
    strip_image_metadata: bool = True  # remove EXIF (GPS, device) from uploaded photos before storing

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

    @property
    def pattern_waste(self) -> dict[str, float]:
        out = {}
        for part in self.pattern_extra_waste.split(","):
            if ":" in part:
                k, v = part.split(":", 1)
                out[k.strip()] = float(v)
        return out

    @property
    def stripe_price_ids(self) -> dict[str, str]:
        return dict(p.split("=", 1) for p in self.stripe_prices.split(",") if "=" in p)


@lru_cache
def get_settings() -> Settings:
    return Settings()
