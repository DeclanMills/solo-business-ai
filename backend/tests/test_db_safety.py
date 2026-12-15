import pytest

from app.db.safety import is_safe_test_database_url


@pytest.mark.parametrize(
    "url",
    [
        "sqlite:///./test.db",
        "sqlite:///:memory:",
        "postgresql+psycopg://u:p@localhost:5432/solo_test",
        "postgresql://u:p@127.0.0.1:5433/test_solo",
        "postgresql://u:p@postgres-test:5432/solo_test",
    ],
)
def test_safe_urls(url):
    assert is_safe_test_database_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://postgres:pw@db.abcdefgh.supabase.co:5432/postgres",
        "postgresql://postgres:pw@db.abcdefgh.supabase.co:5432/test",
        "postgresql://u:p@containers.railway.app:5432/railway",
        "postgresql://u:p@localhost:5432/solo_business",
        "mysql://u:p@localhost/test",
        "not a url",
    ],
)
def test_unsafe_urls(url):
    assert not is_safe_test_database_url(url)
