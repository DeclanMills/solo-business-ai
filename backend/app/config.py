"""Application configuration loaded from environment variables.

All secrets are wrapped in ``SecretStr`` so they never appear in ``repr``,
logs or error messages. Nothing in Milestone 1 requires a paid external
service: every external credential is optional.
"""

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from app.db.safety import is_safe_test_database_url

# solo-business-ai/.env (one level above backend/)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"

MIN_JWT_SECRET_LENGTH = 32

_OPTIONAL_FIELDS = (
    "auth_jwt_secret",
    "auth_jwks_url",
    "auth_jwt_issuer",
    "owner_user_id",
    "supabase_url",
    "supabase_service_role_key",
    "openai_api_key",
    "openai_model_portfolio_manager",
    "openai_model_research",
    "openai_model_product",
    "openai_model_marketing",
    "openai_model_growth",
    "openai_model_website",
    "openai_model_image",
    "langfuse_public_key",
    "langfuse_secret_key",
    "langfuse_host",
    "stripe_secret_key",
    "stripe_webhook_secret",
    "resend_api_key",
    "email_from",
    "email_reply_to",
    "public_base_url",
    "site_cname_target",
)

STRIPE_KEY_PREFIXES = ("sk_test_", "sk_live_", "rk_test_", "rk_live_")


def parse_fx_rates(value: str) -> dict[str, Decimal]:
    """Parse ``"GBP:1.27,EUR:1.08"`` into exact Decimal rates (1 unit -> USD)."""
    rates: dict[str, Decimal] = {"USD": Decimal("1")}
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        code, sep, raw = part.partition(":")
        code = code.strip().upper()
        if not sep or len(code) != 3 or not code.isalpha():
            raise ValueError(f"FINANCE_FX_RATES_TO_USD entry '{part}' must look like 'GBP:1.27'")
        try:
            rate = Decimal(raw.strip())
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"FINANCE_FX_RATES_TO_USD rate for {code} is not a number") from exc
        if not rate.is_finite() or rate <= 0 or rate > 100000:
            raise ValueError(f"FINANCE_FX_RATES_TO_USD rate for {code} must be positive")
        rates[code] = rate
    return rates


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        # Never echo rejected values (which may be secrets) in error messages.
        hide_input_in_errors=True,
    )

    # --- Application -------------------------------------------------------
    app_name: str = "Solo Business AI"
    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"

    # --- Database ----------------------------------------------------------
    # Local development defaults to a SQLite file so no external service is
    # needed. Production must use PostgreSQL (Supabase).
    database_url: str = "sqlite:///./local_dev.db"
    db_echo: bool = False

    # --- Owner authentication (Supabase-compatible HS256 or JWKS JWTs) -----
    auth_jwt_secret: SecretStr | None = None
    auth_jwks_url: str | None = None
    auth_jwt_audience: str = "authenticated"
    auth_jwt_issuer: str | None = None
    owner_user_id: UUID | None = None

    # --- Supabase (backend only; not used in Milestone 1) ------------------
    supabase_url: str | None = None
    supabase_service_role_key: SecretStr | None = None

    # --- Agent provider & OpenAI (no model name is hardcoded) --------------
    # Default is "mock" (offline, zero cost, no API key needed).
    # Switch to "openai" in .env only when ready to run live OpenAI calls.
    agent_provider: Literal["mock", "openai"] = "mock"
    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model_portfolio_manager: str | None = None
    openai_model_research: str | None = None
    openai_model_product: str | None = None
    openai_model_marketing: str | None = None
    openai_model_growth: str | None = None
    openai_model_website: str | None = None
    openai_web_search_enabled: bool = True
    openai_web_search_cost_per_call_usd: Decimal = Field(
        Decimal("0.025000"), ge=0, le=5
    )
    openai_timeout_seconds: float = Field(240.0, ge=10.0, le=600.0)
    openai_input_cost_per_1m_usd: Decimal = Field(Decimal("2.50"), ge=0, le=500)
    openai_output_cost_per_1m_usd: Decimal = Field(Decimal("10.00"), ge=0, le=500)

    # --- Optional OpenAI Image API for Marketing preview images (Milestone 8)
    # Off by default: preview images are rendered locally with Pillow at zero
    # cost. When enabled (and AGENT_PROVIDER=openai) each image call is tracked
    # in ai_usage_costs and counted against task/daily/monthly limits.
    openai_image_generation_enabled: bool = False
    openai_model_image: str | None = None
    openai_image_cost_per_image_usd: Decimal = Field(Decimal("0.040000"), ge=0, le=5)

    # --- Langfuse (not used in Milestone 1) --------------------------------
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str | None = None

    # --- Deliverables storage (Milestone 7) --------------------------------
    deliverables_storage_dir: str = "./deliverables_storage"

    # Where deliverable files live. "local" = DELIVERABLES_STORAGE_DIR on disk
    # (local testing). "supabase" = a PRIVATE Supabase Storage bucket, required
    # on Railway where the API and worker containers do not share a disk.
    storage_backend: Literal["local", "supabase"] = "local"
    supabase_storage_bucket: str = Field("deliverables", min_length=3, max_length=63)

    # --- Storefront, payments and delivery (Milestone 10) -----------------
    # Public URL of the API (storefront pages, Stripe redirects, download links),
    # e.g. http://localhost:8000 locally or https://<api>.up.railway.app
    public_base_url: str | None = None
    stripe_secret_key: SecretStr | None = None
    stripe_webhook_secret: SecretStr | None = None
    stripe_api_base: str = "https://api.stripe.com"
    # Live keys (sk_live_/rk_live_) are refused unless APP_ENV=production AND
    # this is true. Test-mode keys work everywhere and never move real money.
    stripe_live_mode_enabled: bool = False
    stripe_webhook_tolerance_seconds: int = Field(300, ge=30, le=3600)
    # "console" logs delivery emails (with the download link) instead of
    # sending them: for local testing. "resend" sends real email via Resend.
    email_provider: Literal["console", "resend"] = "console"
    resend_api_key: SecretStr | None = None
    resend_api_base: str = "https://api.resend.com"
    email_from: str | None = None
    email_reply_to: str | None = None
    # Buyer download links: how long they last and how many file downloads.
    download_link_ttl_hours: int = Field(72, ge=1, le=24 * 365)
    download_link_max_downloads: int = Field(10, ge=1, le=1000)
    # Lifetime of each Supabase Storage signed URL handed to a buyer.
    signed_url_ttl_seconds: int = Field(120, ge=10, le=3600)

    # --- Business websites & custom domains (Milestone 11) ----------------
    # The DNS target the owner points a custom domain at (the CNAME target
    # Railway shows after adding the domain to the API service). Optional: used
    # in the dashboard's DNS instructions and the domain status check.
    site_cname_target: str | None = None
    # Loop prevention for Website Agent tasks (initial build + redesigns).
    max_website_tasks_per_business_per_day: int = Field(3, ge=1, le=50)

    # --- Default agent task limits (enforced from Milestone 4) -------------
    default_task_cost_limit_usd: Decimal = Field(Decimal("0.50"), gt=0, le=100)
    default_task_max_turns: int = Field(10, ge=1, le=100)
    default_task_timeout_seconds: int = Field(300, ge=10, le=3600)
    default_task_retry_limit: int = Field(2, ge=0, le=10)

    # --- Portfolio-wide AI spending caps & orchestration (Milestone 8) -----
    # Estimated AI usage across ALL businesses (ai_usage_costs, UTC windows).
    # The worker refuses to start a task whose cost limit would push the
    # estimated spend past an active cap. 0 disables the daily cap.
    daily_ai_cost_limit_usd: Decimal = Field(Decimal("0"), ge=0, le=1000)
    monthly_ai_cost_limit_usd: Decimal = Field(Decimal("20.00"), gt=0, le=10000)
    # Loop prevention: maximum hand-over chain length from the root task, and
    # maximum agent-created tasks per business per UTC day.
    max_workflow_depth: int = Field(4, ge=1, le=10)
    max_agent_tasks_per_business_per_day: int = Field(20, ge=1, le=500)
    max_assignments_per_decision: int = Field(5, ge=1, le=20)
    worker_poll_interval_seconds: int = Field(15, ge=1, le=3600)
    # Extra grace period added on top of a task's timeout_seconds before a
    # claimed/running task is treated as abandoned by a crashed worker.
    stuck_task_grace_seconds: int = Field(60, ge=0, le=3600)
    # Standing permission: when true, the Portfolio Manager's internal task
    # assignments are queued immediately. When false (default) every
    # assignment plan waits in the Approval Inbox first. External publishing
    # and spending ALWAYS require approval regardless of this flag.
    standing_auto_handover_enabled: bool = False

    # --- Finance Agent (Milestone 9, deterministic, no LLM) ---------------
    # Owner-supplied fixed conversion rates to USD, used ONLY to compare
    # estimated AI spend (USD) with actual revenue in other currencies, e.g.
    # "GBP:1.27,EUR:1.08". Empty means the ratio is reported as unavailable
    # for non-USD revenue. No live FX service is ever called.
    finance_fx_rates_to_usd: str = ""
    # Budget alert thresholds as a percentage of a business's monthly AI budget.
    finance_budget_warning_pct: Decimal = Field(Decimal("80"), gt=0, le=100)
    # Warn when estimated AI spend exceeds this share of actual revenue.
    finance_ai_spend_ratio_warning_pct: Decimal = Field(Decimal("25"), gt=0, le=1000)

    # --- Capability locks --------------------------------------------------
    # Both default to False. Agent execution can be opted-in from Milestone 4.
    # External actions (Milestone 10: publish to Stripe, send delivery email)
    # can be unlocked only when payments/delivery are fully configured, and are
    # still gated by the emergency stop, business pause and the Approval Inbox.
    agent_execution_enabled: bool = False
    external_actions_enabled: bool = False

    @field_validator(*_OPTIONAL_FIELDS, mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @field_validator("database_url")
    @classmethod
    def _normalise_database_url(cls, value: str) -> str:
        # Supabase and Railway hand out postgres:// or postgresql:// URLs;
        # SQLAlchemy needs the psycopg driver named explicitly.
        if value.startswith("postgres://"):
            value = "postgresql+psycopg://" + value[len("postgres://") :]
        elif value.startswith("postgresql://"):
            value = "postgresql+psycopg://" + value[len("postgresql://") :]
        make_url(value)  # raises on malformed URLs
        return value

    @field_validator("auth_jwt_secret")
    @classmethod
    def _check_jwt_secret_length(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and value.get_secret_value().startswith("replace-with"):
            raise ValueError("AUTH_JWT_SECRET still contains the .env.example placeholder")
        if value is not None and len(value.get_secret_value()) < MIN_JWT_SECRET_LENGTH:
            raise ValueError(
                f"AUTH_JWT_SECRET must be at least {MIN_JWT_SECRET_LENGTH} characters"
            )
        return value

    @field_validator("public_base_url")
    @classmethod
    def _check_public_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("PUBLIC_BASE_URL must start with http:// or https://")
        return value

    @field_validator("stripe_secret_key")
    @classmethod
    def _check_stripe_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().startswith(STRIPE_KEY_PREFIXES):
            raise ValueError("STRIPE_SECRET_KEY must be a Stripe secret or restricted key")
        return value

    @property
    def stripe_live_key(self) -> bool:
        return self.stripe_secret_key is not None and self.stripe_secret_key.get_secret_value()[
            :8
        ] in ("sk_live_", "rk_live_")

    def external_actions_problems(self) -> list[str]:
        """Everything that must be configured before external actions may be enabled."""
        problems: list[str] = []
        if self.stripe_secret_key is None:
            problems.append("STRIPE_SECRET_KEY")
        if self.stripe_webhook_secret is None:
            problems.append("STRIPE_WEBHOOK_SECRET")
        if self.public_base_url is None:
            problems.append("PUBLIC_BASE_URL")
        if self.email_provider == "resend" and (
            self.resend_api_key is None or self.email_from is None
        ):
            problems.append("RESEND_API_KEY and EMAIL_FROM (EMAIL_PROVIDER=resend)")
        if self.storage_backend == "supabase" and (
            self.supabase_url is None or self.supabase_service_role_key is None
        ):
            problems.append("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (STORAGE_BACKEND=supabase)")
        if self.app_env == "production":
            if self.email_provider != "resend":
                problems.append("EMAIL_PROVIDER=resend (production)")
            if self.storage_backend != "supabase":
                problems.append("STORAGE_BACKEND=supabase (production)")
            if self.public_base_url is not None and not self.public_base_url.startswith("https://"):
                problems.append("PUBLIC_BASE_URL must use https:// (production)")
        return problems

    @model_validator(mode="after")
    def _environment_rules(self) -> "Settings":
        backend = make_url(self.database_url).get_backend_name()

        if self.app_env == "test" and not is_safe_test_database_url(self.database_url):
            raise ValueError(
                "APP_ENV=test requires a SQLite database or a local PostgreSQL "
                "database whose name contains 'test'"
            )

        if self.app_env == "production":
            missing = []
            if backend != "postgresql":
                missing.append("DATABASE_URL (PostgreSQL)")
            if self.auth_jwt_secret is None and self.auth_jwks_url is None:
                missing.append("AUTH_JWT_SECRET")
            if self.owner_user_id is None:
                missing.append("OWNER_USER_ID")
            if missing:
                raise ValueError("Production requires: " + ", ".join(missing))
        if self.stripe_live_key and not (
            self.app_env == "production" and self.stripe_live_mode_enabled
        ):
            raise ValueError(
                "Live Stripe keys need APP_ENV=production and STRIPE_LIVE_MODE_ENABLED=true; "
                "use a sk_test_ key for local testing"
            )
        if self.external_actions_enabled:
            problems = self.external_actions_problems()
            if problems:
                raise ValueError(
                    "EXTERNAL_ACTIONS_ENABLED=true requires: " + ", ".join(problems)
                )
        if self.storage_backend == "supabase" and (
            self.supabase_url is None or self.supabase_service_role_key is None
        ):
            raise ValueError("STORAGE_BACKEND=supabase requires SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY")
        if self.daily_ai_cost_limit_usd > self.monthly_ai_cost_limit_usd:
            raise ValueError(
                "DAILY_AI_COST_LIMIT_USD cannot exceed MONTHLY_AI_COST_LIMIT_USD"
            )
        return self

    @field_validator("finance_fx_rates_to_usd")
    @classmethod
    def _check_fx_rates(cls, value: str) -> str:
        parse_fx_rates(value)  # raises ValueError on malformed input
        return value.strip()

    @property
    def fx_rates_to_usd(self) -> dict[str, Decimal]:
        return parse_fx_rates(self.finance_fx_rates_to_usd)

    @property
    def is_sqlite(self) -> bool:
        return make_url(self.database_url).get_backend_name() == "sqlite"

    @property
    def owner_auth_configured(self) -> bool:
        has_verifier = self.auth_jwt_secret is not None or self.auth_jwks_url is not None
        return has_verifier and self.owner_user_id is not None


@lru_cache
def get_settings() -> Settings:
    return Settings()
