"""Test fixtures.

Database isolation
------------------
* By default every test gets its own brand-new SQLite file in a temporary
  directory, built by running the real Alembic migrations.
* To also run the suite against PostgreSQL, set TEST_DATABASE_URL to a LOCAL
  database whose name contains "test" (e.g. the docker-compose
  ``postgres-test`` service). Any other URL is refused before a connection
  is opened.
* DATABASE_URL and the project .env file are never read by the tests.
"""

import os
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.migrate import downgrade_database, upgrade_database
from app.db.safety import is_safe_test_database_url
from app.main import create_app

OWNER_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
OTHER_USER_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
JWT_SECRET = "test-only-jwt-secret-" + "x" * 32


def make_token(
    *,
    sub: str | uuid.UUID | None = OWNER_ID,
    secret: str = JWT_SECRET,
    audience: str | None = "authenticated",
    role: str | None = "authenticated",
    expires_in: timedelta = timedelta(minutes=5),
    algorithm: str = "HS256",
    **extra,
) -> str:
    now = datetime.now(timezone.utc)
    claims: dict = {"iat": now, "exp": now + expires_in, **extra}
    if sub is not None:
        claims["sub"] = str(sub)
    if audience is not None:
        claims["aud"] = audience
    if role is not None:
        claims["role"] = role
    return jwt.encode(claims, secret, algorithm=algorithm)


def auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def pytest_configure(config):
    url = os.environ.get("TEST_DATABASE_URL")
    if url and not is_safe_test_database_url(url):
        raise pytest.UsageError(
            "Refusing to run: TEST_DATABASE_URL must be SQLite or a local "
            "PostgreSQL database whose name contains 'test'. No database was touched."
        )


@pytest.fixture
def test_database_url(tmp_path) -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        assert is_safe_test_database_url(url)
        return url
    return f"sqlite:///{tmp_path / 'test.db'}"


@pytest.fixture
def make_settings(test_database_url):
    def _make(**overrides) -> Settings:
        values = {
            "app_env": "test",
            "database_url": test_database_url,
            "auth_jwt_secret": JWT_SECRET,
            "owner_user_id": OWNER_ID,
            **overrides,
        }
        return Settings(_env_file=None, **values)

    return _make


@pytest.fixture
def settings(make_settings) -> Settings:
    return make_settings()


@pytest.fixture
def migrated_db(settings) -> Iterator[str]:
    url = settings.database_url
    if make_url(url).get_backend_name() == "postgresql":
        downgrade_database(url, "base")  # start from a clean schema each test
    upgrade_database(url)
    yield url


@pytest.fixture
def app(settings, migrated_db):
    application = create_app(settings)
    yield application
    application.state.engine.dispose()


@pytest.fixture
def client(app) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def db_session(app) -> Iterator[Session]:
    session = app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def owner_headers() -> dict[str, str]:
    return auth_header(make_token())
