"""Fixtures for schema tests.

These tests run against a real PostgreSQL database with pgvector. There is
no mock and no SQLite substitute: generated columns, GIN and HNSW indexes,
composite foreign keys and CHECK constraints are the thing under test, and
none of them exist outside a real server.

Set TEST_DATABASE_URL to point at a throwaway database. Everything in it is
destroyed by these tests.
"""

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    return url


@pytest.fixture(scope="session")
def alembic_config(db_url: str) -> Config:
    # env.py prefers ALEMBIC_DATABASE_URL, which keeps migrations pointed at
    # the throwaway database no matter what .env says.
    os.environ["ALEMBIC_DATABASE_URL"] = db_url
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    return config


@pytest.fixture(scope="session")
def engine(db_url: str):
    engine = create_engine(db_url, future=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"cannot reach TEST_DATABASE_URL: {exc}")
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def schema(engine, alembic_config: Config):
    """Bring the throwaway database to head, and tear it down afterwards."""
    command.downgrade(alembic_config, "base")
    command.upgrade(alembic_config, "head")
    yield
    command.downgrade(alembic_config, "base")


@pytest.fixture
def conn(engine, schema):
    """A connection whose transaction is rolled back after each test.

    Tests can insert freely without cleaning up, and without seeing each
    other's rows.
    """
    connection = engine.connect()
    transaction = connection.begin()
    try:
        yield connection
    finally:
        transaction.rollback()
        connection.close()
