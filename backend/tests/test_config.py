import pytest
from pydantic import ValidationError

from app.config import Settings

SECRET = "s" * 40
OWNER = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (
        "AUTH_JWT_SECRET",
        "AUTH_JWKS_URL",
        "AUTH_JWT_ISSUER",
        "OWNER_USER_ID",
        "DATABASE_URL",
        "OPENAI_API_KEY",
        "SUPABASE_SERVICE_ROLE_KEY",
        "LANGFUSE_SECRET_KEY",
    ):
        monkeypatch.delenv(key, raising=False)


def build(**values) -> Settings:
    return Settings(_env_file=None, **values)


def test_defaults_need_no_external_services():
    s = build(app_env="development", database_url="sqlite:///./x.db")
    assert s.openai_api_key is None
    assert s.supabase_service_role_key is None
    assert s.langfuse_secret_key is None
    assert s.owner_auth_configured is False


def test_no_openai_model_name_is_hardcoded():
    s = build(app_env="development", database_url="sqlite:///./x.db")
    assert s.openai_model_portfolio_manager is None
    assert s.openai_model_research is None
    assert s.openai_model_product is None


def test_capabilities_are_off_by_default():
    s = build(app_env="development", database_url="sqlite:///./x.db")
    assert s.agent_execution_enabled is False
    assert s.external_actions_enabled is False


def test_agent_execution_can_be_opted_in_while_external_actions_stay_locked():
    s = build(
        app_env="development",
        database_url="sqlite:///./x.db",
        agent_execution_enabled=True,
    )
    assert s.agent_execution_enabled is True
    assert s.external_actions_enabled is False

    # External actions cannot be unlocked until payments/delivery are configured.
    with pytest.raises(ValidationError, match="EXTERNAL_ACTIONS_ENABLED"):
        build(
            app_env="development",
            database_url="sqlite:///./x.db",
            external_actions_enabled=True,
        )


def test_default_task_limits_are_valid():
    s = build(app_env="development", database_url="sqlite:///./x.db")
    assert s.default_task_cost_limit_usd > 0
    assert s.default_task_max_turns >= 1
    assert s.default_task_timeout_seconds >= 10
    assert s.default_task_retry_limit >= 0
    assert s.stuck_task_grace_seconds >= 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("default_task_cost_limit_usd", 0),
        ("default_task_max_turns", 0),
        ("default_task_timeout_seconds", 1),
        ("default_task_retry_limit", -1),
        ("stuck_task_grace_seconds", -1),
    ],
)
def test_invalid_task_limits_are_rejected(field, value):
    with pytest.raises(ValidationError):
        build(app_env="development", database_url="sqlite:///./x.db", **{field: value})


def test_blank_optional_values_become_none():
    s = build(
        app_env="development",
        database_url="sqlite:///./x.db",
        owner_user_id="",
        auth_jwt_secret="",
        openai_api_key="   ",
    )
    assert s.owner_user_id is None
    assert s.auth_jwt_secret is None
    assert s.openai_api_key is None


@pytest.mark.parametrize(
    "raw",
    ["postgres://u:p@localhost:5432/db", "postgresql://u:p@localhost:5432/db"],
)
def test_postgres_urls_are_normalised_to_psycopg(raw):
    s = build(app_env="development", database_url=raw)
    assert s.database_url.startswith("postgresql+psycopg://")


def test_short_jwt_secret_rejected():
    with pytest.raises(ValidationError, match="at least 32"):
        build(app_env="development", database_url="sqlite:///./x.db", auth_jwt_secret="short")


def test_validation_errors_do_not_echo_secret_values():
    secret = "my-real-but-too-short-secret"
    with pytest.raises(ValidationError) as exc:
        build(app_env="development", database_url="sqlite:///./x.db", auth_jwt_secret=secret)
    assert secret not in str(exc.value)


def test_placeholder_jwt_secret_rejected():
    with pytest.raises(ValidationError, match="placeholder"):
        build(
            app_env="development",
            database_url="sqlite:///./x.db",
            auth_jwt_secret="replace-with-a-random-string-of-at-least-32-characters",
        )


def test_env_example_contains_only_placeholders():
    from app.config import PROJECT_ROOT

    example = (PROJECT_ROOT / ".env.example").read_text()
    for line in example.splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.endswith(("_KEY", "_SECRET")):
            assert value == "" or value.startswith("replace-with"), key


def test_invalid_owner_user_id_rejected():
    with pytest.raises(ValidationError):
        build(app_env="development", database_url="sqlite:///./x.db", owner_user_id="not-a-uuid")


def test_secrets_never_appear_in_repr_or_dump():
    s = build(
        app_env="development",
        database_url="sqlite:///./x.db",
        auth_jwt_secret=SECRET,
        supabase_service_role_key="service-role-value-123",
        openai_api_key="sk-openai-value-123",
        langfuse_secret_key="lf-secret-value-123",
    )
    rendered = repr(s) + str(s) + s.model_dump_json()
    for value in (SECRET, "service-role-value-123", "sk-openai-value-123", "lf-secret-value-123"):
        assert value not in rendered


def test_production_requires_postgres_and_owner_auth():
    with pytest.raises(ValidationError) as exc:
        build(app_env="production", database_url="sqlite:///./x.db")
    message = str(exc.value)
    assert "DATABASE_URL (PostgreSQL)" in message
    assert "AUTH_JWT_SECRET" in message
    assert "OWNER_USER_ID" in message


def test_production_accepts_complete_configuration():
    s = build(
        app_env="production",
        database_url="postgresql://u:p@db.example.com:5432/postgres",
        auth_jwt_secret=SECRET,
        owner_user_id=OWNER,
    )
    assert s.owner_auth_configured


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://postgres:pw@db.abcdefgh.supabase.co:5432/postgres",
        "postgresql://u:p@db.example.com:5432/solo_test",
        "postgresql://u:p@localhost:5432/solo_business",
    ],
)
def test_test_environment_refuses_non_test_databases(url):
    with pytest.raises(ValidationError, match="APP_ENV=test"):
        build(app_env="test", database_url=url)
