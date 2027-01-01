"""Migration 20261120_0042: adds `user_profile`, touches nothing else, keeps an answer (SQLite)."""

import re
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from support.migration_chain import (
    APPLE_CORE,
    APPLE_PACKAGES,
    CONTEXT_JOURNAL,
    COVERAGE_CELLS,
    DAILY_VALIDITY,
    HEAD,
    MANAGED_WORK,
    METRIC_HISTORY,
    NO_REPLACE,
    PACKAGE_IMPORTS,
    PENDING_MISSES,
    PLUGIN_BASE,
    PLUGIN_NO_REPLACE,
    PLUGIN_SENDING,
    PROJECTION_WIDTH,
    RAW_SEEN,
    READ_SOURCE,
    RECEIVER_GRANTS,
    SELECTED_DIRTY,
    SELECTED_INPUTS,
    SLEEP_CHOICES,
    STEP_PROJECTION,
    TOKEN_PLACEHOLDER,
    TOKEN_REWRITE,
)

from app.core.config import get_settings

SOURCE = Path("migrations/versions/20261120_0042_user_profile.py")
PREVIOUS = "20261116_0041"
REVISION = "20261120_0042"


def test_additive_dialect_neutral_and_single_head():
    source = SOURCE.read_text(encoding="utf-8")
    upgrade, downgrade = source.split("def downgrade()")
    assert not re.search(r"drop|DROP", upgrade.split("def upgrade()")[1])
    assert "drop_table" in downgrade and "from app" not in source
    # No dialect switch and no PostgreSQL-only type: the same statements run on both.
    assert not re.search(r"postgresql|sqlite|dialect|JSONB|op\.execute", upgrade)
    graph = ScriptDirectory.from_config(Config("alembic.ini"))
    assert graph.get_revision(REVISION).down_revision == PREVIOUS
    assert graph.get_revision(PLUGIN_BASE).down_revision == REVISION
    assert graph.get_revision(HEAD).down_revision == TOKEN_REWRITE
    assert graph.get_revision(TOKEN_REWRITE).down_revision == TOKEN_PLACEHOLDER
    assert graph.get_revision(TOKEN_PLACEHOLDER).down_revision == DAILY_VALIDITY
    assert graph.get_revision(DAILY_VALIDITY).down_revision == PLUGIN_NO_REPLACE
    assert graph.get_revision(PLUGIN_NO_REPLACE).down_revision == PACKAGE_IMPORTS
    assert graph.get_revision(PACKAGE_IMPORTS).down_revision == NO_REPLACE
    assert graph.get_revision(NO_REPLACE).down_revision == SELECTED_INPUTS
    assert graph.get_revision(SELECTED_INPUTS).down_revision == SELECTED_DIRTY
    assert graph.get_revision(SELECTED_DIRTY).down_revision == READ_SOURCE
    assert graph.get_revision(READ_SOURCE).down_revision == CONTEXT_JOURNAL
    assert graph.get_revision(CONTEXT_JOURNAL).down_revision == APPLE_PACKAGES
    assert graph.get_revision(APPLE_PACKAGES).down_revision == SLEEP_CHOICES
    assert graph.get_revision(SLEEP_CHOICES).down_revision == PENDING_MISSES
    assert graph.get_revision(PENDING_MISSES).down_revision == COVERAGE_CELLS
    assert graph.get_revision(COVERAGE_CELLS).down_revision == RAW_SEEN
    assert graph.get_revision(RAW_SEEN).down_revision == STEP_PROJECTION
    assert graph.get_revision(STEP_PROJECTION).down_revision == METRIC_HISTORY
    assert graph.get_revision(METRIC_HISTORY).down_revision == APPLE_CORE
    assert graph.get_revision(APPLE_CORE).down_revision == PLUGIN_SENDING
    assert graph.get_revision(PLUGIN_SENDING).down_revision == MANAGED_WORK
    assert graph.get_revision(MANAGED_WORK).down_revision == PROJECTION_WIDTH
    assert graph.get_revision(PROJECTION_WIDTH).down_revision == RECEIVER_GRANTS
    assert graph.get_revision(RECEIVER_GRANTS).down_revision == PLUGIN_BASE
    assert graph.get_heads() == [HEAD]


def test_upgrade_constraints_and_guarded_downgrade(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'profile.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    engine = create_engine(url)
    try:
        command.upgrade(config, PREVIOUS)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO display_preferences (id, schema_version, preferences) "
                    "VALUES (1, 1, '{\"motion\": false}')"
                )
            )
        before = set(inspect(engine).get_table_names())
        command.upgrade(config, REVISION)
        assert set(inspect(engine).get_table_names()) - before == {"user_profile"}
        with engine.begin() as connection:
            # A fresh table has no row: the profile reads as never answered.
            assert connection.scalar(text("SELECT count(*) FROM user_profile")) == 0
            for bad in (
                "INSERT INTO user_profile (id, sex) VALUES (1, 'other')",
                "INSERT INTO user_profile (id, sex) VALUES (2, NULL)",
            ):
                with (
                    pytest.raises(IntegrityError, match="CHECK constraint failed"),
                    connection.begin_nested(),
                ):
                    connection.execute(text(bad))
        # Empty, the table goes away with the downgrade and comes back with the upgrade.
        command.downgrade(config, PREVIOUS)
        assert set(inspect(engine).get_table_names()) == before
        command.upgrade(config, REVISION)
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO user_profile (id, sex) VALUES (1, NULL)"))
        engine.dispose()
        # Once answered (clearing included) a downgrade would lose it, so it is refused.
        with pytest.raises(RuntimeError, match="user_profile"):
            command.downgrade(config, PREVIOUS)
        assert "user_profile" in set(inspect(engine).get_table_names())
        command.upgrade(config, "head")
        command.check(config)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT id, sex FROM user_profile")).all() == [(1, None)]
            assert connection.scalar(text("SELECT preferences FROM display_preferences")) == (
                '{"motion": false}'
            )
    finally:
        engine.dispose()
        get_settings.cache_clear()
