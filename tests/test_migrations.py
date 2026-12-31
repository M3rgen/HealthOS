import re
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.apple_package_downgrade import check_package_downgrade
from support.migration_chain import (
    APPLE_CORE,
    APPLE_PACKAGE_TABLES,
    APPLE_TABLES,
    CONTEXT_JOURNAL_TABLES,
    CORE_0042,
    COVERAGE_TABLES,
    DAILY_VALIDITY_MIGRATION,
    DAILY_VALIDITY_TABLES,
    METRIC_HISTORY_TABLES,
    NO_REPLACE_MIGRATION,
    PACKAGE_IMPORT_MIGRATION,
    PACKAGE_IMPORT_TABLES,
    PENDING_MISS_TABLES,
    PLUGIN_NO_REPLACE_MIGRATION,
    PLUGIN_TABLES,
    RAW_SEEN_TABLES,
    READ_SOURCE,
    READ_SOURCE_TABLES,
    REDACTION_TABLES,
    SELECTED_DIRTY,
    SELECTED_INPUTS,
    SLEEP_CHOICE_TABLES,
    STEP_PACKET_TABLES,
    TOKEN_PLACEHOLDER_MIGRATION,
    assert_weight_index_cycle,
)

from app.core.config import get_settings


def test_initial_revision_is_frozen() -> None:
    source = Path("migrations/versions/20260818_0001_initial.py").read_text(encoding="utf-8")
    assert "app.models" not in source
    assert "Base.metadata" not in source
    assert ".create_all(" not in source


def test_migration_upgrade_drift_downgrade_cycle(tmp_path, monkeypatch) -> None:
    database = (tmp_path / "migration.db").as_posix()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{database}")
    get_settings.cache_clear()
    config = Config("alembic.ini")
    engine = create_engine(f"sqlite:///{database}")
    trigger_query = "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger'"
    try:
        command.upgrade(config, CORE_0042)
        with engine.connect() as connection:
            historical = set(connection.exec_driver_sql(trigger_query))
        assert len(historical) == 102
        command.upgrade(config, APPLE_CORE)
        with engine.connect() as connection:
            current = set(connection.exec_driver_sql(trigger_query))
        assert historical <= current
        added = current - historical
        assert len(added) == 25
        assert sum(table in PLUGIN_TABLES for _, table, _ in added) == 21
        assert {table for _, table, _ in added if table not in PLUGIN_TABLES} == {
            "apple_payloads",
            "apple_raw_records",
        }
        command.upgrade(config, READ_SOURCE)
        with engine.connect() as connection:
            latest = set(connection.exec_driver_sql(trigger_query))
        # 0050's step packets have PostgreSQL triggers only.
        assert current <= latest and len(latest - current) == 16
        assert {table for _, table, _ in latest - current} == (
            METRIC_HISTORY_TABLES
            | SLEEP_CHOICE_TABLES
            | APPLE_PACKAGE_TABLES
            | CONTEXT_JOURNAL_TABLES
        )
        assert_weight_index_cycle(config, engine)
        command.upgrade(config, "head")
        with engine.connect() as connection:
            current_head = set(connection.exec_driver_sql(trigger_query))
        replaced = DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS
        assert current_head == {
            *(row for row in latest if row[0] not in replaced),
            *((name, table, sql) for name, (table, sql) in replaced.items()),
            *(
                (name, table, sql)
                for name, (table, sql) in NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL.items()
            ),
            *(
                (name, table, sql)
                for name, (table, sql) in PACKAGE_IMPORT_MIGRATION._SQLITE_TRIGGERS.items()
            ),
            *(
                (name, table, sql)
                for name, (table, sql) in PLUGIN_NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL.items()
            ),
            *(
                (name, table, sql)
                for name, (table, sql) in TOKEN_PLACEHOLDER_MIGRATION.SQLITE_TRIGGER_SQL.items()
            ),
        }
        command.check(config)
        command.downgrade(config, "base")
        command.upgrade(config, "head")
    finally:
        engine.dispose()
        get_settings.cache_clear()


@pytest.mark.parametrize("contents", ["empty", "package-only", "package-and-member"])
async def test_sqlite_apple_package_downgrade(tmp_path, monkeypatch, contents):
    url = f"sqlite:///{tmp_path / 'packages.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    engine = create_async_engine(url.replace("sqlite:", "sqlite+aiosqlite:"))
    try:
        command.upgrade(config, "head")
        await check_package_downgrade(
            async_sessionmaker(engine, expire_on_commit=False), config, contents
        )
    finally:
        await engine.dispose()
        get_settings.cache_clear()


def test_postgresql_offline_ddl_uses_native_types(monkeypatch, capsys) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://health:health@postgres:5432/health",
    )
    get_settings.cache_clear()
    try:
        config = Config("alembic.ini")
        command.upgrade(config, CORE_0042, sql=True)
        historical = capsys.readouterr().out
        command.upgrade(config, "head", sql=True)
        ddl = capsys.readouterr().out
    finally:
        get_settings.cache_clear()
    assert "CREATE TYPE jobstatus AS ENUM" in ddl
    assert "id UUID NOT NULL" in ddl
    assert "TIMESTAMP WITH TIME ZONE" in ddl
    assert "CONSTRAINT ck_package_imports_id CHECK (id > 0)" in ddl
    assert (
        "CONSTRAINT ck_package_imports_source_app_version_chars "
        "CHECK (source_app_version !~ '[^A-Za-z0-9.!+_-]')"
    ) in ddl
    assert historical.count("CREATE TABLE ") == 78  # 77 core tables and Alembic.
    core_tables = re.findall(r"CREATE TABLE (?:public\.)?(\w+)", historical)
    current_tables = re.findall(r"CREATE TABLE (?:public\.)?(\w+)", ddl)
    apple_head_tables = set(core_tables) | PLUGIN_TABLES | APPLE_TABLES
    assert len(apple_head_tables) == 106
    assert len(current_tables) == 125
    assert set(current_tables) == (
        apple_head_tables
        | METRIC_HISTORY_TABLES
        | STEP_PACKET_TABLES
        | RAW_SEEN_TABLES
        | COVERAGE_TABLES
        | PENDING_MISS_TABLES
        | SLEEP_CHOICE_TABLES
        | APPLE_PACKAGE_TABLES
        | CONTEXT_JOURNAL_TABLES
        | READ_SOURCE_TABLES
        | PACKAGE_IMPORT_TABLES
        | DAILY_VALIDITY_TABLES
        | REDACTION_TABLES
    )


def test_sqlite_selected_dirty_restores_previous_guards(tmp_path, monkeypatch):
    from sqlalchemy import text

    url = f"sqlite:///{tmp_path / 'selected-dirty.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    engine = create_engine(url)
    rows = text("SELECT day, method, revision FROM derived_days")
    guards = text("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name")

    def snapshot():
        with engine.connect() as connection:
            return connection.execute(rows).all(), connection.execute(guards).all()

    try:
        command.upgrade(config, "head")
        command.check(config)
        command.downgrade(config, SELECTED_DIRTY)
        command.downgrade(config, READ_SOURCE)
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO derived_days "
                "(day, timezone, method, window_start, window_stop, civil_start, civil_stop) "
                "VALUES ('2026-10-25', 'UTC', 'source-daily/12', '2026-10-25 00:00:00', "
                "'2026-10-26 00:00:00', '2026-10-25 00:00:00', '2026-10-26 00:00:00')"
            )
        old_rows, old_guards = snapshot()
        command.upgrade(config, SELECTED_DIRTY)
        current_rows, current_guards = snapshot()
        assert current_rows == old_rows
        assert current_guards != old_guards
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO derived_day_pending (xact, day, timezone, method) "
                "VALUES (1, '2026-10-25', 'UTC', 'source-daily/13:test')"
            )
        with pytest.raises(RuntimeError, match="derived_day_pending holds 1 row"):
            command.downgrade(config, READ_SOURCE)
        assert snapshot() == (current_rows, current_guards)
        with engine.begin() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
                SELECTED_DIRTY
            )
            connection.exec_driver_sql("DELETE FROM derived_day_pending")
        command.downgrade(config, READ_SOURCE)
        assert snapshot() == (old_rows, old_guards)
    finally:
        engine.dispose()
        get_settings.cache_clear()


def check_selected_input_round_trip(config, engine, catalog):
    from sqlalchemy import text

    query = text("SELECT method, revision, built_revision FROM derived_days ORDER BY method")

    def snapshot():
        with engine.connect() as connection:
            return connection.execute(query).all(), connection.execute(text(catalog)).all()

    command.upgrade(config, "head")
    command.downgrade(config, SELECTED_DIRTY)
    with engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO derived_days (
                    day, timezone, method, window_start, window_stop, civil_start, civil_stop,
                    revision, built_revision
                ) VALUES (
                    '2026-10-25', 'UTC', :method, '2026-10-25 00:00:00', '2026-10-26 00:00:00',
                    '2026-10-25 00:00:00', '2026-10-26 00:00:00', 7, 7
                )
            """),
            [{"method": method} for method in ("source-daily/12", "source-daily/13:synthetic")],
        )
    before, guards = snapshot()
    command.upgrade(config, SELECTED_INPUTS)
    expired, updated = snapshot()
    assert before == [("source-daily/12", 7, 7), ("source-daily/13:synthetic", 7, 7)]
    assert expired == [("source-daily/12", 7, 7), ("source-daily/13:synthetic", 8, 7)]
    added = set(updated) - set(guards)
    assert len(updated) == len(guards) + 1
    assert any("derived_raw_health_data_seen_delete" in row for row in added)
    postgres = engine.dialect.name == "postgresql"
    with engine.begin() as connection:
        if postgres:
            connection.exec_driver_sql(
                "ALTER TABLE derived_day_pending DISABLE TRIGGER derived_day_pending_drain"
            )
        connection.exec_driver_sql(
            "INSERT INTO derived_day_pending (xact, day, timezone, method) "
            "VALUES (1, '2026-10-25', 'UTC', 'source-daily/13:synthetic')"
        )
        if postgres:
            connection.exec_driver_sql(
                "ALTER TABLE derived_day_pending ENABLE ALWAYS TRIGGER derived_day_pending_drain"
            )
    with pytest.raises(RuntimeError, match="derived_day_pending holds 1 row"):
        command.downgrade(config, SELECTED_DIRTY)
    assert snapshot() == (expired, updated)
    with engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM derived_day_pending WHERE xact = 1")
    command.downgrade(config, SELECTED_DIRTY)
    assert snapshot() == (expired, guards)
    command.upgrade(config, SELECTED_INPUTS)
    assert snapshot() == ([("source-daily/12", 7, 7), ("source-daily/13:synthetic", 9, 7)], updated)
    command.upgrade(config, "head")
    command.check(config)


def test_sqlite_selected_inputs_restore_0058_guards(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'selected-inputs.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        check_selected_input_round_trip(
            Config("alembic.ini"),
            engine,
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name",
        )
    finally:
        engine.dispose()
        get_settings.cache_clear()
