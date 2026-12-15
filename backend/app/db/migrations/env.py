"""Alembic environment.

The database URL comes from (in order):
  1. ``config.attributes["database_url"]`` when called from app.db.migrate
  2. ``MIGRATION_DATABASE_URL`` env var: a privileged (table-owner) connection
     used only for schema changes. In production the app itself connects as a
     NOBYPASSRLS role that cannot run DDL (see deploy/supabase_setup.sql).
  3. the application Settings (DATABASE_URL env var / .env)
"""

import os

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from app.db.models import Base

config = context.config

if config.config_file_name is not None and not config.attributes.get("database_url"):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _database_url() -> str:
    url = config.attributes.get("database_url")
    if url:
        return url
    migration_url = os.environ.get("MIGRATION_DATABASE_URL", "").strip()
    if migration_url:
        for prefix in ("postgres://", "postgresql://"):
            if migration_url.startswith(prefix):
                migration_url = "postgresql+psycopg://" + migration_url[len(prefix):]
        return migration_url
    from app.config import Settings

    return Settings().database_url


def run_migrations_offline() -> None:
    url = _database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _database_url()
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=connection.dialect.name == "sqlite",
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
