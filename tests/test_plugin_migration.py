"""Normal core upgrade and downgrade boundaries, without historical cutover."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import UTC, datetime
from io import StringIO
from threading import Event
from uuid import UUID

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import Engine, MetaData, Table, create_engine, event, inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from support.apple_migration import LEGACY_PLACEHOLDER, LEGACY_STAMPS, set_stamp
from support.migration_chain import (
    APPLE_CORE,
    APPLE_PACKAGE_TABLES,
    APPLE_PACKAGES,
    APPLE_TABLES,
    CONTEXT_JOURNAL,
    CONTEXT_JOURNAL_TABLES,
    COVERAGE_CELLS,
    COVERAGE_TABLES,
    DAILY_VALIDITY,
    DAILY_VALIDITY_MIGRATION,
    DAILY_VALIDITY_TABLES,
    HEAD,
    MANAGED_WORK,
    METRIC_HISTORY,
    METRIC_HISTORY_TABLES,
    NO_REPLACE,
    NO_REPLACE_MIGRATION,
    PACKAGE_IMPORT_TABLES,
    PACKAGE_IMPORTS,
    PENDING_MISS_TABLES,
    PENDING_MISSES,
    PLUGIN_NO_REPLACE,
    PLUGIN_NO_REPLACE_MIGRATION,
    PLUGIN_SENDING,
    PLUGIN_TABLES,
    PROJECTION_WIDTH,
    RAW_SEEN,
    RAW_SEEN_TABLES,
    RAW_SEEN_VIEWS,
    READ_SOURCE,
    READ_SOURCE_TABLES,
    RECEIVER_GRANTS,
    REDACTION_TABLES,
    SELECTED_DIRTY,
    SELECTED_INPUTS,
    SELECTED_MIGRATION,
    SLEEP_CHOICE_TABLES,
    SLEEP_CHOICES,
    STEP_PACKET_TABLES,
    STEP_PROJECTION,
    TOKEN_PLACEHOLDER,
    TOKEN_REWRITE,
    without_weight_provider_index,
)
from test_plugin_models import (
    CHUNKS,
    IMMUTABLE,
    NOW,
    PAYLOADS,
    TABLES,
    evidence,
    put,
    seed,
    stream_values,
)

from app.core.config import get_settings
from app.db.base import Base
from app.models.health import Steps
from migrations.versions import plugin_v1_tables as revision

CORE_HEAD = "20261120_0042"


@pytest.fixture
def migration_database(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'plugin.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        yield Config("alembic.ini"), engine
    finally:
        engine.dispose()
        get_settings.cache_clear()


def sqlite_schema(connection: Connection):
    return connection.exec_driver_sql(
        "SELECT name, tbl_name, sql FROM sqlite_schema ORDER BY name"
    ).all()


def seed_core_evidence(connection: Connection) -> None:
    raw = Base.metadata.tables["raw_health_data"]
    connection.execute(
        raw.insert().values(
            id=UUID(int=1),
            google_data_point_id="synthetic",
            data_type="steps",
            raw_json={"value": 1},
            payload_hash="a" * 64,
            first_seen_at=NOW,
            last_seen_at=NOW,
        )
    )
    connection.execute(raw.update().values(raw_json={"value": 2}, payload_hash="b" * 64))


def core_evidence(connection: Connection):
    return [
        connection.exec_driver_sql(f"SELECT id, raw_json FROM {table}").all()
        for table in ("raw_health_data", "raw_health_data_versions")
    ]


def check_core_guards(connection: Connection) -> None:
    for table in ("raw_health_data", "raw_health_data_versions"):
        with pytest.raises(DBAPIError, match="DELETE refused"), connection.begin_nested():
            connection.exec_driver_sql(f"DELETE FROM {table}")


def plugin_schema_diff(connection: Connection) -> list:
    def include(obj, name, kind, reflected, compare_to):
        return (name if kind == "table" else obj.table.name) in TABLES

    context = MigrationContext.configure(connection, opts={"include_object": include})
    return compare_metadata(context, Base.metadata)


def test_fresh_core_has_single_additive_head(migration_database):
    config, engine = migration_database
    command.upgrade(config, "head")
    script = ScriptDirectory.from_config(config)
    assert script.get_heads() == [HEAD]
    assert script.get_revision(HEAD).down_revision == TOKEN_REWRITE
    assert script.get_revision(TOKEN_REWRITE).down_revision == TOKEN_PLACEHOLDER
    assert script.get_revision(TOKEN_PLACEHOLDER).down_revision == DAILY_VALIDITY
    assert script.get_revision(DAILY_VALIDITY).down_revision == PLUGIN_NO_REPLACE
    assert script.get_revision(PLUGIN_NO_REPLACE).down_revision == PACKAGE_IMPORTS
    assert script.get_revision(PACKAGE_IMPORTS).down_revision == NO_REPLACE
    assert script.get_revision(NO_REPLACE).down_revision == SELECTED_INPUTS
    assert script.get_revision(SELECTED_INPUTS).down_revision == SELECTED_DIRTY
    assert script.get_revision(SELECTED_DIRTY).down_revision == READ_SOURCE
    assert script.get_revision(READ_SOURCE).down_revision == CONTEXT_JOURNAL
    assert script.get_revision(CONTEXT_JOURNAL).down_revision == APPLE_PACKAGES
    assert script.get_revision(APPLE_PACKAGES).down_revision == SLEEP_CHOICES
    assert script.get_revision(SLEEP_CHOICES).down_revision == PENDING_MISSES
    assert script.get_revision(PENDING_MISSES).down_revision == COVERAGE_CELLS
    assert script.get_revision(COVERAGE_CELLS).down_revision == RAW_SEEN
    assert script.get_revision(RAW_SEEN).down_revision == STEP_PROJECTION
    assert script.get_revision(STEP_PROJECTION).down_revision == METRIC_HISTORY
    assert script.get_revision(METRIC_HISTORY).down_revision == APPLE_CORE
    assert script.get_revision(APPLE_CORE).down_revision == PLUGIN_SENDING
    assert script.get_revision(PLUGIN_SENDING).down_revision == MANAGED_WORK
    assert script.get_revision(MANAGED_WORK).down_revision == PROJECTION_WIDTH
    assert script.get_revision(PROJECTION_WIDTH).down_revision == RECEIVER_GRANTS
    assert script.get_revision(RECEIVER_GRANTS).down_revision == revision.revision
    assert revision.down_revision == CORE_HEAD
    with engine.connect() as connection:
        names = set(inspect(connection).get_table_names())
        assert set(TABLES) | {"raw_health_data", "alembic_version"} <= names
        assert {name for name in names if name.startswith("apple_")} == (
            APPLE_TABLES | APPLE_PACKAGE_TABLES
        )
        assert plugin_schema_diff(connection) == []
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == HEAD
        )


def check_receiver_grant_digest_migration(config, engine):
    audit = TABLES["plugin_audit"]
    command.upgrade(config, revision.revision)
    with engine.begin() as connection:
        seed(connection, operation=True)
        historical = evidence("plugin_audit") | {"id": "old-grant", "action": "receiver_grant"}
        put(connection, audit.name, **historical)
    command.upgrade(config, RECEIVER_GRANTS)
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT id, grant_sha256 FROM plugin_audit WHERE id='old-grant'")
        ).one() == ("old-grant", None)
    # Null digests can be removed without losing the historical audit decision.
    command.downgrade(config, revision.revision)
    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT action FROM plugin_audit WHERE id='old-grant'"))
            == "receiver_grant"
        )
        assert "grant_sha256" not in {
            c["name"] for c in inspect(connection).get_columns(audit.name)
        }
    command.upgrade(config, RECEIVER_GRANTS)
    with engine.begin() as connection:
        put(connection, audit.name, **(historical | {"id": "new-grant", "grant_sha256": "a" * 64}))
    with pytest.raises(RuntimeError, match="grant_sha256 holds evidence; downgrade refused"):
        command.downgrade(config, revision.revision)
    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT grant_sha256 FROM plugin_audit WHERE id='new-grant'"))
            == "a" * 64
        )
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == RECEIVER_GRANTS


def test_receiver_grant_digest_migration(migration_database):
    check_receiver_grant_digest_migration(*migration_database)


def test_sqlite_migration_applies_pragmas_without_the_model_adapter(migration_database):
    config, _ = migration_database
    observed = []
    listener = revision.configure_sqlite

    def observe(connection, cursor, statement, *_args):
        if "CREATE TABLE installed_plugins" in statement:
            for pragma in ("foreign_keys", "recursive_triggers"):
                cursor.execute(f"PRAGMA {pragma}")
                observed.append(cursor.fetchone()[0])

    event.remove(Engine, "engine_connect", listener)
    event.listen(Engine, "before_cursor_execute", observe)
    try:
        command.upgrade(config, "head")
    finally:
        event.remove(Engine, "before_cursor_execute", observe)
        event.listen(Engine, "engine_connect", listener)
    assert observed == [1, 1]


def test_populated_core_upgrade_and_empty_plugin_downgrade(migration_database):
    config, engine = migration_database
    command.upgrade(config, CORE_HEAD)
    with engine.begin() as connection:
        seed_core_evidence(connection)
        before = core_evidence(connection)
        schema = sqlite_schema(connection)
    assert all(len(rows) == 1 for rows in before)
    command.upgrade(config, "head")
    with engine.begin() as connection:
        assert core_evidence(connection) == before
        after = without_weight_provider_index(sqlite_schema(connection))
        added = PLUGIN_TABLES | APPLE_TABLES | METRIC_HISTORY_TABLES | STEP_PACKET_TABLES
        added |= COVERAGE_TABLES | PENDING_MISS_TABLES | SLEEP_CHOICE_TABLES | APPLE_PACKAGE_TABLES
        added |= CONTEXT_JOURNAL_TABLES | READ_SOURCE_TABLES | PACKAGE_IMPORT_TABLES
        added |= DAILY_VALIDITY_TABLES | REDACTION_TABLES
        assert [
            row
            for row in after
            if row.tbl_name
            not in added | COVERAGE_TABLES | RAW_SEEN_TABLES | RAW_SEEN_VIEWS | {"sqlite_sequence"}
            and row.name not in SELECTED_MIGRATION.IMMEDIATE_TRIGGERS
            and row.name not in DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS
            and row.name not in NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL
            and row.name not in PLUGIN_NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL
        ] == [
            row
            for row in schema
            if row.tbl_name not in RAW_SEEN_VIEWS
            and row.name not in SELECTED_MIGRATION.IMMEDIATE_TRIGGERS
            and row.name not in DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS
        ]
        assert all("raw_health_data_seen" in row.sql for row in after if row.name in RAW_SEEN_VIEWS)
        check_core_guards(connection)
    command.downgrade(config, CORE_HEAD)
    with engine.begin() as connection:
        assert core_evidence(connection) == before
        # The engine's internal AUTOINCREMENT catalog outlives the table that created it.
        assert [
            row for row in sqlite_schema(connection) if row.tbl_name != "sqlite_sequence"
        ] == schema
        assert connection.exec_driver_sql("SELECT * FROM sqlite_sequence").all() == []
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == CORE_HEAD
        )
        check_core_guards(connection)
    command.upgrade(config, "head")


def test_unresolvable_stamp_fails_without_schema_or_data_changes(migration_database):
    config, engine = migration_database
    stamp = "unknown_revision"
    command.upgrade(config, CORE_HEAD)
    with engine.begin() as connection:
        seed_core_evidence(connection)
        connection.execute(text("UPDATE alembic_version SET version_num=:stamp"), {"stamp": stamp})
        schema, before = sqlite_schema(connection), core_evidence(connection)
    with pytest.raises(CommandError, match=f"Can't locate revision identified by '{stamp}'"):
        command.upgrade(config, "head")
    with engine.begin() as connection:
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == stamp
        )
        assert sqlite_schema(connection) == schema and core_evidence(connection) == before
        check_core_guards(connection)


def test_legacy_placeholder_without_apple_archive_preserves_core_evidence(migration_database):
    config, engine = migration_database
    command.upgrade(config, LEGACY_STAMPS[LEGACY_PLACEHOLDER])
    with engine.begin() as connection:
        seed_core_evidence(connection)
        before = core_evidence(connection)
        assert not APPLE_TABLES & set(inspect(connection).get_table_names())
        set_stamp(connection, LEGACY_PLACEHOLDER)
    command.upgrade(config, "head")
    with engine.begin() as connection:
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == HEAD
        )
        assert APPLE_TABLES <= set(inspect(connection).get_table_names())
        assert core_evidence(connection) == before
        check_core_guards(connection)


@pytest.mark.parametrize("table", IMMUTABLE)
def test_populated_plugin_downgrade_leaves_schema_and_evidence(migration_database, table):
    config, engine = migration_database
    command.upgrade(config, RECEIVER_GRANTS)
    with engine.begin() as connection:
        target = Table(table, MetaData(), autoload_with=connection)
        seed(connection, operation=True)
        put(connection, table, **evidence(table))
        schema, before = sqlite_schema(connection), connection.execute(target.select()).all()
    with pytest.raises(RuntimeError, match="holds evidence; downgrade refused"):
        command.downgrade(config, CORE_HEAD)
    with engine.connect() as connection:
        assert sqlite_schema(connection) == schema
        assert connection.execute(target.select()).all() == before
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == RECEIVER_GRANTS
        )


@pytest.mark.parametrize("start", ["head", f"{CORE_HEAD}:head"])
def test_offline_postgresql_upgrade_is_additive(monkeypatch, start):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg:///offline")
    get_settings.cache_clear()
    output = StringIO()
    try:
        command.upgrade(Config("alembic.ini", output_buffer=output), start, sql=True)
    finally:
        get_settings.cache_clear()
    sql = output.getvalue()
    for table in TABLES:
        assert f"CREATE TABLE public.{table} (" in sql
    assert all(f"CREATE TABLE {table} (" in sql for table in APPLE_TABLES)
    assert "plugin_migration_receipts" not in sql and "plugin_archive_rowids" not in sql
    assert "ENABLE ALWAYS TRIGGER plugin_records_append_only" in sql
    assert "REFERENCES public.plugin_legacy_archives (plugin_id, evidence_type, id)" in sql
    assert "WHERE status IN ('pending', 'running')" in sql
    assert "WHERE stream_id IS NULL AND complete" in sql
    if start != "head":
        assert "ALTER TABLE public.plugin_" in sql
        # Core tables only gain 0050's step packet triggers, enabled in replica sessions too.
        altered = [line for line in sql.splitlines() if line.startswith("ALTER TABLE steps")]
        assert all(
            line.startswith("ALTER TABLE steps ENABLE ALWAYS TRIGGER step") for line in altered
        )
        assert "DROP " not in sql


def test_offline_downgrade_refuses_without_an_evidence_check(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg:///offline")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="requires an online downgrade"):
            command.downgrade(Config("alembic.ini"), f"{revision.revision}:{CORE_HEAD}", sql=True)
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("complete", [False, True])
def test_sqlite_competing_append_waits_for_final_receipt(migration_database, complete):
    config, engine = migration_database
    command.upgrade(config, "head")
    with engine.begin() as connection:
        seed(connection)
    started = Event()

    def append():
        with engine.begin() as connection:
            started.set()
            with pytest.raises(DBAPIError, match="already finalized"):
                put(connection, CHUNKS, **stream_values(CHUNKS))

    with ThreadPoolExecutor(max_workers=1) as workers:
        with engine.begin() as connection:
            put(connection, PAYLOADS, **stream_values(PAYLOADS, complete=complete))
            future = workers.submit(append)
            assert started.wait(timeout=10)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)
        future.result(timeout=10)
    with engine.connect() as connection:
        assert connection.execute(TABLES[CHUNKS].select()).all() == []
        assert len(connection.execute(TABLES[PAYLOADS].select()).all()) == 1


def test_sqlite_grant_digest_upgrade_retries_after_version_write_failure(migration_database):
    config, engine = migration_database
    command.upgrade(config, revision.revision)
    with engine.begin() as connection:
        seed(connection, operation=True)
        put(connection, "plugin_audit", **(evidence("plugin_audit") | {"id": "existing"}))
        connection.exec_driver_sql(
            "CREATE TRIGGER interrupt_version_write BEFORE UPDATE ON alembic_version "
            "BEGIN SELECT RAISE(ABORT, 'test version write interrupted'); END"
        )

    with pytest.raises(DBAPIError, match="test version write interrupted"):
        command.upgrade(config, "20261121_0044")

    with engine.begin() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version")) == revision.revision
        )
        assert "grant_sha256" not in {
            c["name"] for c in inspect(connection).get_columns("plugin_audit")
        }
        connection.exec_driver_sql("DROP TRIGGER interrupt_version_write")

    command.upgrade(config, "20261121_0044")
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "20261121_0044"
        assert connection.execute(text("SELECT id, grant_sha256 FROM plugin_audit")).one() == (
            "existing",
            None,
        )


def test_projection_schema_and_stamp_retry_together(migration_database):
    config, engine = migration_database
    command.upgrade(config, RECEIVER_GRANTS)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER stop_projection_stamp BEFORE UPDATE OF version_num "
            "ON alembic_version BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
    with pytest.raises(DBAPIError, match="simulated failure"):
        command.upgrade(config, HEAD)
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == RECEIVER_GRANTS
        assert not inspect(conn).has_table("plugin_projection_outputs")
        conn.exec_driver_sql("DROP TRIGGER stop_projection_stamp")
    command.upgrade(config, HEAD)
    with engine.begin() as conn:
        moment = datetime(2026, 1, 1, tzinfo=UTC)
        provider = "PLUGIN:a." + "b" * 31
        conn.execute(
            Steps.__table__.insert().values(
                google_data_point_id="synthetic-provider",
                provider=provider,
                start_time=moment,
                end_time=moment,
                count=1,
            )
        )
    with pytest.raises(RuntimeError, match="long provider"):
        command.downgrade(config, RECEIVER_GRANTS)
    with engine.begin() as conn:
        assert inspect(conn).has_table("plugin_projection_outputs")
        assert conn.scalar(text("SELECT provider FROM steps")) == provider
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == PROJECTION_WIDTH
