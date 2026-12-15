"""Guards that keep automated tests away from real databases."""

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

# Hosts a test database is allowed to live on. Anything else (Supabase, Railway,
# any remote host) is refused, even if the database name contains "test".
SAFE_TEST_DB_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "postgres-test"})


def is_safe_test_database_url(url: str) -> bool:
    """Return True only for throwaway local databases.

    Allowed:
      * SQLite files or in-memory SQLite.
      * PostgreSQL on a local host whose database name contains "test".
    """
    try:
        parsed = make_url(url)
    except ArgumentError:
        return False

    backend = parsed.get_backend_name()
    if backend == "sqlite":
        return True
    if backend == "postgresql":
        host = (parsed.host or "").lower()
        database = (parsed.database or "").lower()
        return host in SAFE_TEST_DB_HOSTS and "test" in database
    return False
