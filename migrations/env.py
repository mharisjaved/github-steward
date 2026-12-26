"""Alembic environment for the bounded GS-I1 PostgreSQL schema."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from github_steward.adapters.postgres.metadata import metadata

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = metadata


def _database_url() -> str:
    # The test harness sets its own variable, which must win over a real database.
    url = os.environ.get("GS_TEST_DATABASE_URL") or os.environ.get(
        "GITHUB_STEWARD_DATABASE_URL"
    )
    if not url:
        raise RuntimeError("GITHUB_STEWARD_DATABASE_URL is required")
    if not url.startswith("postgresql+psycopg://"):
        raise RuntimeError("the database URL must use postgresql+psycopg")
    return url


def run_migrations_offline() -> None:
    """Generate transactional PostgreSQL SQL without opening a connection."""

    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        transactional_ddl=True,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations with a synchronous SQLAlchemy Core connection."""

    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = _database_url()
    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        future=True,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            transactional_ddl=True,
            compare_type=True,
            compare_server_default=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
