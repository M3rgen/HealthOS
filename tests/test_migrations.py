import re
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from support.migration_chain import (
    APPLE_CORE,
    APPLE_TABLES,
    CORE_0042,
    COVERAGE_TABLES,
    METRIC_HISTORY_TABLES,
    PENDING_MISS_TABLES,
    PLUGIN_TABLES,
    RAW_SEEN_TABLES,
    STEP_PACKET_TABLES,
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
        command.upgrade(config, "head")
        with engine.connect() as connection:
            latest = set(connection.exec_driver_sql(trigger_query))
        # 0050's step packets have PostgreSQL triggers only.
        assert current <= latest and len(latest - current) == 3
        assert {table for _, table, _ in latest - current} == METRIC_HISTORY_TABLES
        command.check(config)
        command.downgrade(config, "base")
        command.upgrade(config, "head")
    finally:
        engine.dispose()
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
    assert historical.count("CREATE TABLE ") == 78  # 77 core tables and Alembic.
    core_tables = re.findall(r"CREATE TABLE (?:public\.)?(\w+)", historical)
    current_tables = re.findall(r"CREATE TABLE (?:public\.)?(\w+)", ddl)
    apple_head_tables = set(core_tables) | PLUGIN_TABLES | APPLE_TABLES
    assert len(apple_head_tables) == 106
    assert len(current_tables) == 116
    assert set(current_tables) == (
        apple_head_tables
        | METRIC_HISTORY_TABLES
        | STEP_PACKET_TABLES
        | RAW_SEEN_TABLES
        | COVERAGE_TABLES
        | PENDING_MISS_TABLES
    )
