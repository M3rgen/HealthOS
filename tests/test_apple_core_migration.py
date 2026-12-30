"""SQLite exercises clean creation, in-place adoption, refusal and downgrade."""

import sqlite3
from contextlib import closing
from io import StringIO

import pytest
from alembic import command
from alembic.config import Config
from alembic.util.exc import CommandError
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import DBAPIError
from support.apple_migration import (
    BRIDGE,
    CORE_0041,
    LEGACY_PLACEHOLDER,
    LEGACY_STAMPS,
    ROWS,
    install_historical,
    rows_snapshot,
    seed,
    set_stamp,
    upgrade_snapshot,
)
from support.migration_chain import (
    APPLE_CORE,
    APPLE_PACKAGE_TABLES,
    APPLE_TABLES,
    CONTEXT_JOURNAL_TABLES,
    COVERAGE_TABLES,
    DAILY_VALIDITY_MIGRATION,
    DAILY_VALIDITY_TABLES,
    HEAD,
    NO_REPLACE_MIGRATION,
    PACKAGE_IMPORT_TABLES,
    PENDING_MISS_TABLES,
    PLUGIN_BASE,
    PLUGIN_NO_REPLACE_MIGRATION,
    PLUGIN_SENDING,
    RAW_SEEN_TABLES,
    RAW_SEEN_VIEWS,
    READ_SOURCE_TABLES,
    REDACTION_TABLES,
    SELECTED_MIGRATION,
    SLEEP_CHOICE_TABLES,
    STEP_PACKET_TABLES,
    without_weight_provider_index,
)

from app.core.config import get_settings
from app.core.providers import APPLE, APPLE_KEY_PREFIX, PROVIDERS, apple_record_key

GUARDED = ("apple_payloads", "apple_raw_records")


@pytest.fixture
def database(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'apple.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        yield Config("alembic.ini"), engine
    finally:
        engine.dispose()
        get_settings.cache_clear()


def schema(connection):
    return connection.exec_driver_sql("SELECT * FROM main.sqlite_schema ORDER BY type, name").all()


def stamp(connection):
    return connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()


def historical(config, engine, core=PLUGIN_SENDING):
    command.upgrade(config, core)
    with engine.begin() as connection:
        install_historical(connection)
        seed(connection, *APPLE_TABLES)


@pytest.mark.parametrize(
    ("start", "has_archive"),
    [(CORE_0041, False), (CORE_0041, True), ("20261116_a008", True)],
    ids=["core", "core-with-archive", "legacy-with-archive"],
)
def test_upgrade_rolls_back_schema_and_stamp_when_version_write_fails(database, start, has_archive):
    config, engine = database
    if has_archive:
        historical(config, engine, CORE_0041)
    else:
        command.upgrade(config, CORE_0041)
    with engine.begin() as connection:
        set_stamp(connection, start)
        connection.exec_driver_sql(f"""
            CREATE TRIGGER fail_revision_write BEFORE UPDATE OF version_num ON alembic_version
            WHEN NEW.version_num = '{PLUGIN_BASE}'
            BEGIN SELECT RAISE(ABORT, 'fixture refused version write'); END
        """)
        before = upgrade_snapshot(connection)
        assert stamp(connection) == start
        assert len(before[2]) == (4 if has_archive else 0)
    with pytest.raises(DBAPIError, match="fixture refused version write"):
        command.upgrade(config, "head")
    with engine.begin() as connection:
        assert upgrade_snapshot(connection) == before
        connection.exec_driver_sql("DROP TRIGGER fail_revision_write")
    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert stamp(connection) == HEAD
        if has_archive:
            assert rows_snapshot(connection) == before[2]


def test_renamed_back_archive_refers_to_stored_sql_and_operator_guide(database):
    config, engine = database
    historical(config, engine)
    with engine.begin() as connection:
        columns = connection.exec_driver_sql("PRAGMA table_xinfo(apple_sources)").all()
        connection.exec_driver_sql("ALTER TABLE apple_sources RENAME TO fixture_source_table")
        connection.exec_driver_sql("ALTER TABLE fixture_source_table RENAME TO apple_sources")
        assert connection.exec_driver_sql("PRAGMA table_xinfo(apple_sources)").all() == columns
        before = upgrade_snapshot(connection)
    with pytest.raises(
        RuntimeError,
        match=(
            r"table apple_sources definition differs \(stored SQL text in sqlite_schema\).*"
            r"SQLite archive definition checks.*docs/MIGRATIONS\.md"
        ),
    ):
        command.upgrade(config, "head")
    with engine.connect() as connection:
        assert upgrade_snapshot(connection) == before


def test_sqlite_dump_restores_an_archive_accepted_by_upgrade(database, tmp_path, monkeypatch):
    config, engine = database
    historical(config, engine)
    restored = tmp_path / "restored-archive.db"
    with engine.connect() as connection, closing(sqlite3.connect(restored)) as destination:
        before = rows_snapshot(connection)
        source = connection.connection.driver_connection
        destination.executescript("\n".join(source.iterdump()))
    restored_url = f"sqlite:///{restored}"
    monkeypatch.setenv("DATABASE_URL", restored_url)
    get_settings.cache_clear()
    command.upgrade(config, "head")
    restored_engine = create_engine(restored_url)
    try:
        with restored_engine.connect() as connection:
            assert stamp(connection) == HEAD
            assert rows_snapshot(connection) == before
    finally:
        restored_engine.dispose()


def test_apple_provider_key_uses_channel_kind_and_disambiguating_parts():
    assert APPLE == "APPLE" and APPLE in PROVIDERS
    assert APPLE_KEY_PREFIX == "apple:"
    assert apple_record_key("export", "fixture", "omega") == "apple:export:fixture:omega"
    assert (
        apple_record_key("hae", "fixture", "omega", "part", "2") == "apple:hae:fixture:omega:part:2"
    )


def test_fresh_head_installs_tables_and_guards(database):
    config, engine = database
    command.upgrade(config, "head")
    command.check(config)
    with engine.begin() as connection:
        assert stamp(connection) == HEAD
        assert APPLE_TABLES <= set(inspect(connection).get_table_names())
        guards = {
            row.name
            for row in schema(connection)
            if row.type == "trigger" and row.tbl_name in APPLE_TABLES
        }
        assert guards == {
            f"{table}_no_{action}" for table in GUARDED for action in ("update", "delete")
        } | {"derived_apple_raw_records_insert"}
        seed(connection, *APPLE_TABLES)
        before = rows_snapshot(connection)
        for table in GUARDED:
            for action, sql in (
                ("UPDATE", f"UPDATE {table} SET channel = 'fixture-altered'"),
                ("DELETE", f"DELETE FROM {table}"),
            ):
                with pytest.raises(DBAPIError, match=f"{action} refused"):
                    connection.exec_driver_sql(sql)
        assert rows_snapshot(connection) == before


def test_historical_archive_is_adopted_in_place(database):
    config, engine = database
    historical(config, engine)
    with engine.connect() as connection:
        before, objects = rows_snapshot(connection), schema(connection)
        assert {name: row[:2] for name, row in before.items()} == {
            name: (1, (row.get("id", row.get("source_name")),)) for name, row in ROWS.items()
        }
    command.upgrade(config, "head")
    command.check(config)
    with engine.connect() as connection:
        assert stamp(connection) == HEAD
        assert rows_snapshot(connection) == before
        after = without_weight_provider_index(schema(connection))
        assert [
            (*row[:-1], row.sql.replace(", read_source_host VARCHAR(253)", ""))
            if row.name == "plugin_audit"
            else row
            for row in after
            if row.tbl_name
            not in {
                "plugin_metric_results",
                "sqlite_sequence",
                *STEP_PACKET_TABLES,
                *RAW_SEEN_TABLES,
                *RAW_SEEN_VIEWS,
                *COVERAGE_TABLES,
                *PENDING_MISS_TABLES,
                *SLEEP_CHOICE_TABLES,
                *APPLE_PACKAGE_TABLES,
                *CONTEXT_JOURNAL_TABLES,
                *READ_SOURCE_TABLES,
                *PACKAGE_IMPORT_TABLES,
                *DAILY_VALIDITY_TABLES,
                *REDACTION_TABLES,
            }
            and row.name not in SELECTED_MIGRATION.IMMEDIATE_TRIGGERS
            and row.name not in DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS
            and row.name not in NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL
            and row.name not in PLUGIN_NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL
        ] == [
            row
            for row in objects
            if row.tbl_name not in RAW_SEEN_VIEWS
            and row.name not in SELECTED_MIGRATION.IMMEDIATE_TRIGGERS
            and row.name not in DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS
        ]
        # 0051 replaced the history view: a current row's last sighting reads the sightings.
        assert all("raw_health_data_seen" in row.sql for row in after if row.name in RAW_SEEN_VIEWS)


@pytest.mark.parametrize(
    ("statements", "message"),
    [
        (
            (
                "DROP TRIGGER apple_payloads_no_delete",
                "CREATE TRIGGER apple_payloads_no_delete BEFORE DELETE ON apple_payloads "
                "BEGIN SELECT 1; END",
            ),
            "trigger apple_payloads_no_delete definition differs",
        ),
        (("ALTER TABLE apple_sources DROP COLUMN device",), "missing columns: device"),
        (("ALTER TABLE apple_sources ADD COLUMN probe TEXT",), "unexpected columns: probe"),
        (("DROP INDEX ix_apple_imports_started",), "missing index ix_apple_imports_started"),
        (("DROP TABLE apple_sources",), "Missing tables: apple_sources"),
    ],
    ids=["guard", "missing-column", "extra-column", "index", "partial"],
)
def test_archive_mismatch_refuses_without_writing(database, statements, message):
    config, engine = database
    historical(config, engine)
    with engine.begin() as connection:
        for statement in statements:
            connection.exec_driver_sql(statement)
        before, objects = rows_snapshot(connection), schema(connection)
    with pytest.raises(RuntimeError, match=message):
        command.upgrade(config, "head")
    with engine.connect() as connection:
        assert stamp(connection) == PLUGIN_SENDING
        assert rows_snapshot(connection) == before
        assert schema(connection) == objects


@pytest.mark.parametrize("start", [BRIDGE, CORE_0041])
@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("ALTER TABLE apple_sources DROP COLUMN device", "missing columns: device"),
        ("DROP TABLE apple_sources", "Apple archive is incomplete. Missing tables: apple_sources"),
    ],
    ids=["missing-column", "partial"],
)
def test_archive_refusal_preserves_starting_upgrade_state(database, start, statement, message):
    config, engine = database
    historical(config, engine, start)
    with engine.begin() as connection:
        connection.exec_driver_sql(statement)
        before = upgrade_snapshot(connection)
    assert before[0] == [(start,)]
    with pytest.raises(RuntimeError, match=message):
        command.upgrade(config, "head")
    with engine.connect() as connection:
        assert upgrade_snapshot(connection) == before


@pytest.mark.parametrize("start", [BRIDGE, CORE_0041])
def test_intact_archive_adopts_from_earlier_core_stamps(database, start):
    config, engine = database
    historical(config, engine, start)
    with engine.connect() as connection:
        before = rows_snapshot(connection)
    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert stamp(connection) == HEAD
        assert rows_snapshot(connection) == before


def test_upgrade_preflight_only_applies_to_plans_running_0048_online(database):
    config, engine = database
    historical(config, engine, BRIDGE)
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE apple_sources")
        before = rows_snapshot(connection)
    command.current(config)
    command.upgrade(config, PLUGIN_SENDING)
    output = StringIO()
    command.upgrade(
        Config("alembic.ini", output_buffer=output), f"{PLUGIN_SENDING}:{APPLE_CORE}", sql=True
    )
    assert "CREATE TABLE apple_sources" in output.getvalue()
    with engine.connect() as connection:
        assert stamp(connection) == PLUGIN_SENDING
        assert rows_snapshot(connection) == before
    command.downgrade(config, CORE_0041)
    with engine.connect() as connection:
        assert stamp(connection) == CORE_0041
        assert rows_snapshot(connection) == before


def test_absent_archive_is_created_from_core_stamp(database):
    config, engine = database
    command.upgrade(config, CORE_0041)
    assert not APPLE_TABLES & set(inspect(engine).get_table_names())
    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert stamp(connection) == HEAD
        assert APPLE_TABLES <= set(inspect(connection).get_table_names())


@pytest.mark.parametrize("table", sorted(APPLE_TABLES))
def test_downgrade_refuses_if_any_apple_table_holds_rows(database, table):
    config, engine = database
    command.upgrade(config, APPLE_CORE)
    with engine.begin() as connection:
        seed(connection, table)
        before, objects = rows_snapshot(connection), schema(connection)
    with pytest.raises(RuntimeError, match=rf"{table} holds rows; downgrade refused"):
        command.downgrade(config, PLUGIN_SENDING)
    with engine.connect() as connection:
        assert stamp(connection) == APPLE_CORE
        assert rows_snapshot(connection) == before
        assert schema(connection) == objects


def test_empty_downgrade_drops_all_apple_tables_and_rejects_offline_sql(database):
    config, engine = database
    command.upgrade(config, APPLE_CORE)
    output = StringIO()
    with pytest.raises(RuntimeError, match="must be checked before an online downgrade"):
        command.downgrade(
            Config("alembic.ini", output_buffer=output), f"{APPLE_CORE}:{PLUGIN_SENDING}", sql=True
        )
    assert "DROP TABLE" not in output.getvalue()
    command.downgrade(config, PLUGIN_SENDING)
    with engine.connect() as connection:
        assert stamp(connection) == PLUGIN_SENDING
        assert not any(row.tbl_name in APPLE_TABLES for row in schema(connection))


@pytest.mark.parametrize(("legacy", "core"), LEGACY_STAMPS.items(), ids=LEGACY_STAMPS)
def test_historical_apple_stamp_upgrades_in_place(database, legacy, core):
    config, engine = database
    historical(config, engine, core)
    with engine.begin() as connection:
        set_stamp(connection, legacy)
        before = rows_snapshot(connection)
        objects = [row for row in schema(connection) if row.tbl_name in APPLE_TABLES]
    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert stamp(connection) == HEAD
        assert rows_snapshot(connection) == before
        new = [row for row in schema(connection) if row.tbl_name in APPLE_TABLES]
        assert [row for row in new if row.name != "derived_apple_raw_records_insert"] == objects
        assert [(row.tbl_name, row.sql) for row in new if row not in objects] == [
            DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS["derived_apple_raw_records_insert"]
        ]


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("DROP TABLE apple_sources", "Missing tables: apple_sources"),
        ("ALTER TABLE apple_sources DROP COLUMN device", "missing columns: device"),
        ("DROP TRIGGER apple_payloads_no_delete", "missing trigger apple_payloads_no_delete"),
    ],
    ids=["partial", "column", "guard"],
)
def test_legacy_stamp_with_archive_drift_refuses_before_any_migration(database, statement, message):
    config, engine = database
    legacy = "20261111_a002"
    historical(config, engine, LEGACY_STAMPS[legacy])
    with engine.begin() as connection:
        set_stamp(connection, legacy)
        connection.exec_driver_sql(statement)
        before, objects = rows_snapshot(connection), schema(connection)
    with pytest.raises(RuntimeError, match=message):
        command.upgrade(config, "head")
    with engine.connect() as connection:
        assert stamp(connection) == legacy
        assert rows_snapshot(connection) == before
        assert schema(connection) == objects


def test_merge_stamp_without_archive_refuses_before_any_migration(database):
    config, engine = database
    legacy = "20261111_a002"
    command.upgrade(config, LEGACY_STAMPS[legacy])
    with engine.begin() as connection:
        set_stamp(connection, legacy)
        objects = schema(connection)
    with pytest.raises(RuntimeError, match=f"Apple archive is incomplete for {legacy}"):
        command.upgrade(config, "head")
    with engine.connect() as connection:
        assert stamp(connection) == legacy
        assert schema(connection) == objects


@pytest.mark.parametrize(
    ("versions", "message"),
    [
        (("20261122_a010",), "Can't locate revision identified by '20261122_a010'"),
        ((LEGACY_PLACEHOLDER, LEGACY_PLACEHOLDER), "requires exactly one row"),
        ((LEGACY_PLACEHOLDER, "20261108_0028"), "requires exactly one row"),
    ],
    ids=["unknown", "duplicate", "two-heads"],
)
def test_unsupported_stamps_refuse_without_writing(database, versions, message):
    config, engine = database
    historical(config, engine, LEGACY_STAMPS[LEGACY_PLACEHOLDER])
    with engine.begin() as connection:
        if len(set(versions)) != len(versions):
            connection.exec_driver_sql("DROP TABLE alembic_version")
            connection.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32))")
        else:
            connection.exec_driver_sql("DELETE FROM alembic_version")
        connection.exec_driver_sql(
            "INSERT INTO alembic_version VALUES (?)", [(version,) for version in versions]
        )
        before, objects = rows_snapshot(connection), schema(connection)
    with pytest.raises(CommandError, match=message):
        command.upgrade(config, "head")
    with engine.connect() as connection:
        stamps = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars()
        assert sorted(stamps) == sorted(versions)
        assert rows_snapshot(connection) == before
        assert schema(connection) == objects


def test_legacy_stamp_is_translated_only_by_a_valid_online_upgrade(database):
    config, engine = database
    core = LEGACY_STAMPS[LEGACY_PLACEHOLDER]
    historical(config, engine, core)
    with engine.begin() as connection:
        set_stamp(connection, LEGACY_PLACEHOLDER)
        before, objects = rows_snapshot(connection), schema(connection)
    message = f"Can't locate revision identified by '{LEGACY_PLACEHOLDER}'"
    with pytest.raises(CommandError, match=message):
        command.downgrade(config, "base")
    with pytest.raises(CommandError, match=message):
        command.current(config)
    with pytest.raises(CommandError, match="Can't locate revision"):
        command.upgrade(config, "unknown_target")
    with engine.connect() as connection:
        assert stamp(connection) == LEGACY_PLACEHOLDER
        assert rows_snapshot(connection) == before
        assert schema(connection) == objects
    command.upgrade(config, core)
    with engine.connect() as connection:
        assert stamp(connection) == core
        assert rows_snapshot(connection) == before
        assert schema(connection) == objects
