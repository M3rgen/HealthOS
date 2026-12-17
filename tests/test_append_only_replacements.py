"""Existing append-only rows survive conflicting inserts from a bare connection."""

import sqlite3
from contextlib import closing

import pytest
from alembic import command
from alembic.config import Config
from support.sqlite_database import _register_google_summary_day

from app.core.config import get_settings

# Explicit coverage, independent of the migration's trigger inventory. Give synthetic
# values here for columns whose types alone do not describe the allowed values.
STAMP = "2026-01-01 01:00:00"
ROWS = {
    "apple_import_package_members": {"kind": "main"},
    "apple_import_packages": {"format": "zip", "member_list": "complete"},
    "garmin_activity_results": {},
    "garmin_api_responses": {},
    "garmin_daily_projections": {},
    "garmin_day_times": {},
    "garmin_heart_members": {},
    "garmin_heart_sets": {},
    "garmin_record_observations": {},
    "garmin_time_evidence": {},
    "google_account_rebind_events": {},
    "manual_measurement_flag_events": {"action": "mark"},
    "manual_measurements": {},
    "manual_workouts": {"end_time": "2026-01-01 02:00:00"},
    "oauth_credential_versions": {},
    "plan_versions": {},
    "raw_api_responses": {},
    "raw_health_data_events": {},
    "raw_health_data_versions": {},
    "raw_rejection_acks": {},
    "raw_source_agreements": {"first_fingerprint": "a", "second_fingerprint": "b"},
    "raw_source_decisions": {
        "decision": "link",
        "first_fingerprint": "a",
        "second_fingerprint": "b",
    },
    "raw_source_devices": {},
    "retrieval_event_rejections": {},
    "retrieval_events": {"kind": "page"},
    "retrieval_receipts": {},
    "sleep_main_choice_events": {"action": "main", "end_time": "2026-01-01 02:00:00"},
    "webhook_status_events": {"reason": "signature_valid"},
}
# Migration 0062 adds the same guard to these plugin evidence tables; 0060 left them out.
PLUGIN_ROWS = {
    "plugin_applied_revisions": {},
    "plugin_audit": {},
    "plugin_event_outbox": {},
    "plugin_payload_chunks": {},
    "plugin_versions": {},
}
# A different primary key still replaces the existing row via these unique keys.
SECONDARY_KEYS = {
    "apple_import_package_members",
    "apple_import_packages",
    "garmin_record_observations",
    "google_account_rebind_events",
    "plan_versions",
    "raw_health_data_versions",
}


@pytest.fixture
def migrated_archive(tmp_path_factory):
    path = tmp_path_factory.mktemp("append-only") / "archive.db"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATABASE_URL", f"sqlite:///{path}")
        get_settings.cache_clear()
        try:
            command.upgrade(Config("alembic.ini"), "head")
        finally:
            get_settings.cache_clear()
    return path


def _literal(kind):
    if kind.startswith(("INT", "BIGINT", "NUMERIC", "BOOLEAN")):
        return 1
    if kind == "DATETIME":
        return STAMP
    if kind == "JSON":
        return "{}"
    if kind == "BLOB":
        return b"x"
    return "synthetic"


def _seed(connection, table):
    values = {
        name: _literal(kind)
        for _, name, kind, required, default, pk in connection.execute(
            f"PRAGMA table_info({table})"
        )
        if pk or (required and default is None)
    }
    values.update((ROWS | PLUGIN_ROWS)[table])
    _insert(connection, table, values, verb="INSERT")
    return values


def _insert(connection, table, values, *, verb):
    columns = ", ".join(f'"{name}"' for name in values)
    placeholders = ", ".join("?" for _ in values)
    connection.execute(
        f"{verb} INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values())
    )


@pytest.mark.parametrize("table", [*ROWS, *PLUGIN_ROWS])
def test_independent_connection_cannot_replace_append_only_rows(migrated_archive, table):
    with closing(sqlite3.connect(migrated_archive)) as connection, connection:
        # Every test-engine connection carries the civil-day function the 0063 triggers call.
        _register_google_summary_day(connection, None)
        connection.execute("PRAGMA recursive_triggers = OFF")
        assert connection.execute("PRAGMA recursive_triggers").fetchone() == (0,)
        values = _seed(connection, table)
        before = connection.execute(f"SELECT * FROM {table}").fetchall()
        attempts = [values, values | {"id": 2}] if table in SECONDARY_KEYS else [values]
        for candidate in attempts:
            with pytest.raises(sqlite3.IntegrityError, match="conflicting insert refused"):
                _insert(connection, table, candidate, verb="INSERT OR REPLACE")
            assert connection.execute(f"SELECT * FROM {table}").fetchall() == before


def test_sqlite_replacement_guard_round_trip(tmp_path, monkeypatch):
    from support.migration_chain import NO_REPLACE, SELECTED_INPUTS

    path = tmp_path / "round-trip.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    get_settings.cache_clear()
    config = Config("alembic.ini")
    try:
        command.upgrade(config, "head")
        command.downgrade(config, SELECTED_INPUTS)
        table = "manual_measurement_flag_events"
        with closing(sqlite3.connect(path)) as connection, connection:
            _seed(connection, table)
        with closing(sqlite3.connect(path)) as connection:
            before = list(connection.iterdump())
        command.upgrade(config, NO_REPLACE)
        with closing(sqlite3.connect(path)) as connection:
            head = list(connection.iterdump())
            assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
                NO_REPLACE,
            )
        guards = [line for line in head if line.startswith("CREATE TRIGGER") and line not in before]
        assert {line.split()[2] for line in guards} == {f"{table}_no_replace" for table in ROWS}
        assert [line for line in head if line not in guards and NO_REPLACE not in line] == [
            line for line in before if SELECTED_INPUTS not in line
        ]
        command.downgrade(config, SELECTED_INPUTS)
        with closing(sqlite3.connect(path)) as connection:
            assert list(connection.iterdump()) == before
        command.upgrade(config, "head")
    finally:
        get_settings.cache_clear()


def test_sqlite_plugin_replacement_guard_round_trip(tmp_path, monkeypatch):
    from support.migration_chain import PACKAGE_IMPORTS, PLUGIN_NO_REPLACE

    path = tmp_path / "plugin-round-trip.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    get_settings.cache_clear()
    config = Config("alembic.ini")
    try:
        command.upgrade(config, "head")
        command.downgrade(config, PACKAGE_IMPORTS)
        with closing(sqlite3.connect(path)) as connection, connection:
            for table in PLUGIN_ROWS:
                _seed(connection, table)
        with closing(sqlite3.connect(path)) as connection:
            before = list(connection.iterdump())
        command.upgrade(config, PLUGIN_NO_REPLACE)
        with closing(sqlite3.connect(path)) as connection:
            head = list(connection.iterdump())
            assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
                PLUGIN_NO_REPLACE,
            )
        guards = [line for line in head if line.startswith("CREATE TRIGGER") and line not in before]
        assert {line.split()[2] for line in guards} == {
            f"{table}_no_replace" for table in PLUGIN_ROWS
        }
        assert [line for line in head if line not in guards and PLUGIN_NO_REPLACE not in line] == [
            line for line in before if PACKAGE_IMPORTS not in line
        ]
        command.downgrade(config, PACKAGE_IMPORTS)
        with closing(sqlite3.connect(path)) as connection:
            assert list(connection.iterdump()) == before
        command.upgrade(config, "head")
    finally:
        get_settings.cache_clear()
