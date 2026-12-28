"""Settings, read from EDUFLOW_* environment variables (or .env)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EDUFLOW_", env_file=".env", extra="ignore")

    # "development" allows stand-ins and header-based identity; "production" refuses unsafe settings (checks.py).
    environment: str = "development"
    database_url: str = "sqlite:///./data/eduflow.db"
    public_base_url: str = "http://localhost:8000"  # links in emails and printed login cards

    # ---- identity ------------------------------------------------------------------------------
    # "alb": teachers and administrators sign in through the load balancer (Cognito with MFA, or the school's SSO
    #        through OIDC); the API verifies the load balancer's signed x-amzn-oidc-data token.
    # "dev": the caller names themselves with X-User-Email (development only).
    auth_mode: str = "dev"
    alb_arn: str = ""
    aws_region: str = "us-east-1"
    platform_admins: str = ""  # emails allowed to create organizations and use the management API (comma separated)
    portal_link_days: int = 120  # student and parent access links last a semester by default
    portal_secret: str = "dev-only-portal-secret-change-me"  # HMAC key for access tokens (32+ chars in production)

    # ---- AI ------------------------------------------------------------------------------------
    llm_provider: str = "fake"  # fake | claude
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    llm_monthly_budget_usd: float = 200.0  # per organization; per-agent caps live in AgentControl
    llm_input_cost_per_mtok: float = 3.0
    llm_output_cost_per_mtok: float = 15.0
    # Approved AI vendors (contracts in place: no training on student records, no advertising). Anything else is
    # refused at start-up in production.
    approved_ai_vendors: str = "anthropic,aws-textract,voyage"

    # ---- documents and OCR -----------------------------------------------------------------------
    document_store: str = "local"  # local | s3
    document_store_path: str = "./data/documents"
    s3_bucket: str | None = None
    s3_kms_key_id: str | None = None
    malware_scanner: str = "basic"  # basic (development) | clamav | guardduty
    clamav_host: str = "clamav"
    clamav_port: int = 3310
    max_upload_mb: int = 25
    ocr_provider: str = "fake"  # fake | textract | claude (multimodal) | paddle (optional extra)
    ocr_min_confidence: float = 0.80  # below this an extracted answer goes to the teacher
    omr_fill_threshold: float = 0.45  # share of dark pixels for a bubble to count as filled
    omr_ambiguity_margin: float = 0.15  # two bubbles this close: ambiguous, teacher reviews

    # ---- grading -------------------------------------------------------------------------------
    # A proposal counts as "high confidence" at or above this calibrated score; it still needs the teacher's
    # approval, but can be approved in bulk. Calibration (services/calibration.py) may raise it per question type.
    high_confidence_threshold: float = 0.90
    calibration_target_accuracy: float = 0.99  # pilot target for objective grading
    calibration_min_samples: int = 30
    code_runner: str = "local"  # local (development) | ecs (isolated one-shot task) | off
    code_timeout_seconds: int = 5
    code_memory_mb: int = 256
    sandbox_cluster: str = ""
    sandbox_task_definition: str = ""
    sandbox_subnets: str = ""
    sandbox_security_group: str = ""

    # ---- learning ------------------------------------------------------------------------------
    mastery_window_days: int = 60  # mastery estimates use recent evidence only (no permanent labels)
    mastery_min_evidence: int = 3
    grade_drop_points: float = 10.0
    persistent_difficulty_assessments: int = 3
    class_difficulty_share: float = 0.4  # share of a class below 60% on a topic: recommend classroom review
    improvement_points: float = 10.0
    mastery_level: float = 0.85

    # ---- providers -----------------------------------------------------------------------------
    mail_provider: str = "fake"  # fake | ses
    mail_from: str = "noreply@example.com"
    billing_provider: str = "fake"  # fake | stripe
    stripe_api_key: str | None = None
    stripe_webhook_secret: str | None = None
    stripe_price_teacher_pro: str | None = None  # Stripe price ids for self-serve teacher plans
    stripe_price_premium: str | None = None
    lms_provider: str = "fake"  # fake | live (Google Classroom, Canvas, Microsoft Education, Clever, ClassLink)
    canvas_base_url: str = ""
    embedding_provider: str = "fake"  # none | fake | voyage
    voyage_api_key: str | None = None
    voyage_model: str = "voyage-4"
    fake_state_dir: str = "./data/fake"
    apps_dir: str = ""  # teacher/student/parent/manage pages; default: the repository's apps/ folder

    # ---- operations ----------------------------------------------------------------------------
    teams_webhook_url: str | None = None
    approval_escalation_hours: int = 48
    metrics_token: str | None = None
    otel_exporter_endpoint: str | None = None  # e.g. https://us.cloud.langfuse.com/api/public/otel
    otel_exporter_headers: str | None = None
    service_name: str = "eduflow"
    management_token: str | None = None  # second factor for the management API (agent controls), with platform admin

    # ---- privacy -------------------------------------------------------------------------------
    student_retention_days_after_contract: int = 60  # delete student records this long after a contract ends
    coppa_age: int = 13
    small_cell_suppression: int = 10  # district analytics hide groups smaller than this

    # ---- runtime -------------------------------------------------------------------------------
    job_max_attempts: int = 5
    job_backoff_base_seconds: float = 30.0
    job_lease_seconds: int = 900
    rate_limit_per_minute: int = 600
    timezone: str = "America/New_York"
    weekly_report_day: int = 4  # Friday (Monday = 0)
    semester_report_dates: str = "01-15,06-01"  # MM-DD, semester progress reports for teacher approval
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
