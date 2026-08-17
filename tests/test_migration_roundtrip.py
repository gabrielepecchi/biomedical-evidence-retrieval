"""The migration builds the schema from nothing and dismantles it cleanly."""

import pytest
from alembic import command
from sqlalchemy import text

pytestmark = pytest.mark.postgres

TABLES = ["trials", "searches", "search_results", "relevance_labels"]
FUNCTION = "trial_search_text(text, text, text[], jsonb)"


def _present(engine) -> dict[str, bool]:
    with engine.connect() as connection:
        tables = {
            name: connection.execute(
                text("SELECT to_regclass(:name)"), {"name": f"public.{name}"}
            ).scalar()
            is not None
            for name in TABLES
        }
        tables["_function"] = (
            connection.execute(
                text("SELECT to_regprocedure(:sig)"), {"sig": FUNCTION}
            ).scalar()
            is not None
        )
        tables["_extension"] = bool(
            connection.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            ).scalar()
        )
    return tables


def test_upgrade_then_downgrade_leaves_nothing_behind(engine, alembic_config):
    command.downgrade(alembic_config, "base")
    assert not any(_present(engine).values()), "database was not empty to begin with"

    command.upgrade(alembic_config, "head")
    after_upgrade = _present(engine)
    assert all(after_upgrade.values()), f"upgrade left objects missing: {after_upgrade}"

    command.downgrade(alembic_config, "base")
    after_downgrade = _present(engine)
    assert not any(
        after_downgrade.values()
    ), f"downgrade left objects behind: {after_downgrade}"

    # Leave the database at head so the rest of the suite has a schema.
    command.upgrade(alembic_config, "head")


def test_upgrade_is_replayable_after_downgrade(engine, alembic_config):
    """A second full cycle behaves identically to the first.

    This is what makes downgrade trustworthy: if the teardown were partial,
    the second upgrade would fail on an object that still exists.
    """
    command.downgrade(alembic_config, "base")
    command.upgrade(alembic_config, "head")
    assert all(_present(engine).values())
