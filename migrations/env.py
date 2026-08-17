"""Alembic environment.

The database URL comes from the application settings (which read the
environment / .env), so there is exactly one place a DSN is defined.
ALEMBIC_DATABASE_URL overrides it, which is how the test suite points
migrations at a throwaway database.
"""

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def _database_url() -> str:
    """Resolve the DSN, preferring the explicit override.

    app.config is imported lazily and only when no override is set, so that
    running migrations needs a database and nothing else — not an importable
    application, not the application's dependencies. That keeps `alembic
    upgrade head` usable in a bare migration container.
    """
    override = os.environ.get("ALEMBIC_DATABASE_URL")
    if override:
        return override

    from app.config import get_settings

    return get_settings().sync_database_url


config.set_main_option("sqlalchemy.url", _database_url())

# Migrations are written as explicit DDL rather than generated from ORM
# metadata, so there is no target_metadata and no autogenerate.
target_metadata = None


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
