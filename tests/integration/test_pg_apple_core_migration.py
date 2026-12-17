"""PostgreSQL Apple archive adoption after a logical restore and drift refusal."""

from hashlib import sha256
from pathlib import Path

import pytest
from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import MetaData, Table, create_engine, inspect, text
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
    HEAD,
    PLUGIN_SENDING,
)
from support.pg_client import _Client
from support.pg_client import client_tools as client_tools

pytestmark = pytest.mark.integration


@pytest.fixture
def engine(database_url):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        yield engine
    finally:
        engine.dispose()


def relation_objects(connection, tables):
    return connection.execute(
        text("""
            SELECT c.oid, c.relname, t.oid, t.tgname, t.tgenabled, pg_get_triggerdef(t.oid)
            FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
            LEFT JOIN pg_trigger AS t ON t.tgrelid = c.oid AND NOT t.tgisinternal
            WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname::text = ANY(:tables)
            ORDER BY c.relname, t.tgname
        """),
        {"tables": sorted(tables)},
    ).all()


def archive_objects(connection):
    return relation_objects(connection, APPLE_TABLES)


def assert_adopted_archive(connection, before):
    found = archive_objects(connection)
    assert [row for row in found if row.tgname != "derived_apple_raw_records_insert"] == before
    assert [(row.relname, row.tgname, row.tgenabled) for row in found if row not in before] == [
        ("apple_raw_records", "derived_apple_raw_records_insert", "A")
    ]


def assert_package_guards(connection):
    objects = relation_objects(connection, APPLE_PACKAGE_TABLES)
    assert [(row.relname, row.tgname, row.tgenabled) for row in objects] == [
        (table, f"{table}_{guard}", "A")
        for table in sorted(APPLE_PACKAGE_TABLES)
        for guard in ("append_only", "no_truncate")
    ]


def revision(connection):
    return connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()


def prepare_historical(config, engine, core=PLUGIN_SENDING):
    command.upgrade(config, core)
    with engine.begin() as connection:
        install_historical(connection)
        seed(connection, *APPLE_TABLES)


def restore_archive(client: _Client, path: Path) -> None:
    archive = str(path)
    if client.container:
        archive = client.run("mktemp", "/tmp/healthos-apple.XXXXXXXX", timeout=30).stdout.strip()
    try:
        client.run(
            "pg_dump",
            *client.address,
            "--dbname",
            client.database,
            "--format=custom",
            "--file",
            archive,
            *(f"--table=public.{table}" for table in sorted(APPLE_TABLES)),
            timeout=30,
        )
        client.run(
            "pg_restore",
            *client.address,
            "--dbname",
            client.database,
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-privileges",
            "--single-transaction",
            archive,
            timeout=30,
        )
    finally:
        if client.container:
            client.run("rm", "-f", "--", archive, timeout=30)


def test_pg_logically_restored_archive_is_adopted_in_place(
    client_tools, engine, alembic_config, tmp_path
):
    prepare_historical(alembic_config, engine)
    with engine.connect() as connection:
        before, original_objects = rows_snapshot(connection), archive_objects(connection)
    restore_archive(client_tools, tmp_path / "apple.dump")
    with engine.connect() as connection:
        restored_objects = archive_objects(connection)
        assert original_objects != restored_objects  # The restore rebuilt the relations.
        # OIDs and deparsed trigger text may change in a logical restore.
        assert [(row.relname, row.tgname, row.tgenabled) for row in original_objects] == [
            (row.relname, row.tgname, row.tgenabled) for row in restored_objects
        ]
        assert rows_snapshot(connection) == before
        assert revision(connection) == PLUGIN_SENDING
    command.upgrade(alembic_config, "head")
    command.check(alembic_config)
    with engine.connect() as connection:
        assert revision(connection) == HEAD
        assert rows_snapshot(connection) == before
        assert_adopted_archive(connection, restored_objects)
        assert_package_guards(connection)


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        (
            "CREATE OR REPLACE TRIGGER apple_payloads_append_only "
            "BEFORE DELETE OR UPDATE ON public.apple_payloads "
            "FOR EACH ROW WHEN (false) EXECUTE FUNCTION public.healthos_refuse_change()",
            "apple_payloads_append_only definition differs",
        ),
        (
            "CREATE OR REPLACE TRIGGER apple_payloads_append_only "
            "BEFORE DELETE ON public.apple_payloads "
            "FOR EACH ROW EXECUTE FUNCTION public.healthos_refuse_change()",
            "apple_payloads_append_only definition differs",
        ),
        (
            "ALTER TABLE apple_payloads DISABLE TRIGGER apple_payloads_no_truncate",
            "apple_payloads_no_truncate definition differs",
        ),
        (
            "ALTER TABLE apple_sources ADD CHECK (records >= 0)",
            "apple_sources has unexpected constraints",
        ),
        (
            "DROP INDEX ix_apple_imports_started",
            "apple_imports is missing indexes: ix_apple_imports_started",
        ),
        (
            "ALTER TABLE apple_sources DROP COLUMN device",
            "apple_sources is missing columns: device",
        ),
        ("DROP TABLE apple_sources", "Missing tables: apple_sources"),
    ],
    ids=["when", "event", "mode", "check", "index", "column", "partial"],
)
def test_pg_incompatible_archive_refuses_without_writing(
    engine, alembic_config, statement, message
):
    prepare_historical(alembic_config, engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(statement)
        if statement.startswith("CREATE OR REPLACE TRIGGER"):
            connection.exec_driver_sql(
                "ALTER TABLE apple_payloads ENABLE ALWAYS TRIGGER apple_payloads_append_only"
            )
        before, objects = rows_snapshot(connection), archive_objects(connection)
    with pytest.raises(RuntimeError, match=message):
        command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert revision(connection) == PLUGIN_SENDING
        assert rows_snapshot(connection) == before
        assert archive_objects(connection) == objects


@pytest.mark.parametrize("start", [BRIDGE, CORE_0041])
@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("ALTER TABLE apple_sources DROP COLUMN device", "missing columns: device"),
        ("DROP TABLE apple_sources", "Apple archive is incomplete. Missing tables: apple_sources"),
    ],
    ids=["missing-column", "partial"],
)
def test_pg_archive_refusal_preserves_starting_upgrade_state(
    engine, alembic_config, start, statement, message
):
    prepare_historical(alembic_config, engine, start)
    with engine.begin() as connection:
        connection.exec_driver_sql(statement)
        before = upgrade_snapshot(connection)
    assert before[0] == [(start,)]
    with pytest.raises(RuntimeError, match=message):
        command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert upgrade_snapshot(connection) == before


@pytest.mark.parametrize("start", [BRIDGE, CORE_0041])
def test_pg_intact_archive_adopts_from_earlier_core_stamps(engine, alembic_config, start):
    prepare_historical(alembic_config, engine, start)
    with engine.connect() as connection:
        before, objects = rows_snapshot(connection), archive_objects(connection)
    command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert revision(connection) == HEAD
        assert rows_snapshot(connection) == before
        assert_adopted_archive(connection, objects)
        assert_package_guards(connection)


def test_pg_upgrade_to_older_target_does_not_preflight_archive(engine, alembic_config):
    prepare_historical(alembic_config, engine, BRIDGE)
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE apple_sources")
        before, objects = rows_snapshot(connection), archive_objects(connection)
    command.upgrade(alembic_config, PLUGIN_SENDING)
    with engine.connect() as connection:
        assert revision(connection) == PLUGIN_SENDING
        assert rows_snapshot(connection) == before
        assert archive_objects(connection) == objects


def test_pg_absent_archive_is_created_from_core_stamp(engine, alembic_config):
    command.upgrade(alembic_config, CORE_0041)
    assert not APPLE_TABLES & set(inspect(engine).get_table_names())
    command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert revision(connection) == HEAD
        assert APPLE_TABLES <= set(inspect(connection).get_table_names())


@pytest.mark.parametrize("name", ["apple_payloads", "apple_imports", "apple_raw_records"])
@pytest.mark.parametrize("entry", ["historical-stamp", "core-stamp", "migration-step"])
def test_pg_unlogged_archive_sequence_is_refused(engine, alembic_config, name, entry):
    legacy = "20261116_a008"
    start = CORE_0041 if entry == "historical-stamp" else PLUGIN_SENDING
    prepare_historical(alembic_config, engine, start)
    sequence = f"public.{name}_id_seq"
    read_sequence = f"SELECT last_value, is_called FROM {sequence}"
    with engine.begin() as connection:
        table = Table(name, MetaData(), autoload_with=connection)
        values = {key: value for key, value in ROWS[name].items() if key != "id"}
        if name == "apple_payloads":
            body = b"fixture sequence persistence probe"
            values.update(body=body, body_sha256=sha256(body).hexdigest(), body_size=len(body))
        if name == "apple_raw_records":
            values["key"] = "fixture-sequence-probe"
        assert connection.scalar(table.insert().values(values).returning(table.c.id)) == 1
        connection.exec_driver_sql(f"ALTER SEQUENCE {sequence} SET UNLOGGED")
        if entry == "historical-stamp":
            set_stamp(connection, legacy)
        before = upgrade_snapshot(connection)
        assert connection.exec_driver_sql(read_sequence).one() == (1, True)

    with pytest.raises(RuntimeError, match=f"Apple archive {name} columns id definition differs"):
        if entry == "migration-step":
            step = ScriptDirectory.from_config(alembic_config).get_revision(APPLE_CORE)
            with engine.begin() as connection:
                with Operations.context(MigrationContext.configure(connection)):
                    step.module.upgrade()
        else:
            command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert upgrade_snapshot(connection) == before
        assert connection.exec_driver_sql(read_sequence).one() == (1, True)


def test_pg_fresh_head_guards_and_downgrade(engine, alembic_config):
    command.upgrade(alembic_config, "head")
    command.check(alembic_config)
    command.downgrade(alembic_config, PLUGIN_SENDING)
    with engine.connect() as connection:
        assert revision(connection) == PLUGIN_SENDING
        assert not APPLE_TABLES & set(inspect(connection).get_table_names())
    command.upgrade(alembic_config, "head")
    with engine.begin() as connection:
        seed(connection, *APPLE_TABLES)
        before = rows_snapshot(connection)
        connection.exec_driver_sql("SET LOCAL session_replication_role = replica")
        for table in ("apple_payloads", "apple_raw_records"):
            for operation, sql in (
                ("UPDATE", f"UPDATE {table} SET channel = 'fixture-altered'"),
                ("DELETE", f"DELETE FROM {table}"),
                # CASCADE includes the referenced archive's FK table.
                ("TRUNCATE", f"TRUNCATE {table} CASCADE"),
            ):
                with pytest.raises(DBAPIError, match=f"{operation} refused"):
                    with connection.begin_nested():
                        connection.exec_driver_sql(sql)
    with pytest.raises(RuntimeError, match="holds rows; downgrade refused"):
        command.downgrade(alembic_config, PLUGIN_SENDING)
    with engine.connect() as connection:
        assert revision(connection) == HEAD
        assert rows_snapshot(connection) == before


@pytest.mark.parametrize(("legacy", "core"), LEGACY_STAMPS.items(), ids=LEGACY_STAMPS)
def test_pg_historical_apple_stamp_upgrades_in_place(engine, alembic_config, legacy, core):
    prepare_historical(alembic_config, engine, core)
    with engine.begin() as connection:
        set_stamp(connection, legacy)
        before, objects = rows_snapshot(connection), archive_objects(connection)
    command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert revision(connection) == HEAD
        assert rows_snapshot(connection) == before
        assert_adopted_archive(connection, objects)
        assert_package_guards(connection)


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("DROP TABLE apple_sources", "Missing tables: apple_sources"),
        ("ALTER TABLE apple_sources DROP COLUMN device", "missing columns: device"),
        (
            "ALTER TABLE apple_payloads DISABLE TRIGGER apple_payloads_no_truncate",
            "apple_payloads_no_truncate definition differs",
        ),
    ],
    ids=["partial", "column", "guard"],
)
def test_pg_legacy_stamp_with_archive_drift_refuses(engine, alembic_config, statement, message):
    legacy = "20261111_a002"
    prepare_historical(alembic_config, engine, LEGACY_STAMPS[legacy])
    with engine.begin() as connection:
        set_stamp(connection, legacy)
        connection.exec_driver_sql(statement)
        before, objects = rows_snapshot(connection), archive_objects(connection)
        tables = set(inspect(connection).get_table_names())
    with pytest.raises(RuntimeError, match=message):
        command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert revision(connection) == legacy
        assert rows_snapshot(connection) == before
        assert archive_objects(connection) == objects
        assert set(inspect(connection).get_table_names()) == tables


def test_pg_merge_stamp_without_archive_refuses(engine, alembic_config):
    legacy = "20261111_a002"
    command.upgrade(alembic_config, LEGACY_STAMPS[legacy])
    with engine.begin() as connection:
        set_stamp(connection, legacy)
        tables = set(inspect(connection).get_table_names())
    with pytest.raises(RuntimeError, match=f"Apple archive is incomplete for {legacy}"):
        command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert revision(connection) == legacy
        assert set(inspect(connection).get_table_names()) == tables


@pytest.mark.parametrize(
    ("versions", "message"),
    [
        (("20261122_a010",), "Can't locate revision identified by '20261122_a010'"),
        ((LEGACY_PLACEHOLDER, LEGACY_PLACEHOLDER), "requires exactly one row"),
        ((LEGACY_PLACEHOLDER, "20261108_0028"), "requires exactly one row"),
    ],
    ids=["unknown", "duplicate", "two-heads"],
)
def test_pg_unsupported_stamps_refuse_without_writing(engine, alembic_config, versions, message):
    prepare_historical(alembic_config, engine, LEGACY_STAMPS[LEGACY_PLACEHOLDER])
    with engine.begin() as connection:
        if len(set(versions)) != len(versions):
            connection.exec_driver_sql(
                "ALTER TABLE alembic_version DROP CONSTRAINT alembic_version_pkc"
            )
        connection.exec_driver_sql("DELETE FROM alembic_version")
        connection.exec_driver_sql(
            "INSERT INTO alembic_version VALUES (%s)", [(version,) for version in versions]
        )
        before, objects = rows_snapshot(connection), archive_objects(connection)
        tables = set(inspect(connection).get_table_names())
    with pytest.raises(CommandError, match=message):
        command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        stamps = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars()
        assert sorted(stamps) == sorted(versions)
        assert rows_snapshot(connection) == before
        assert archive_objects(connection) == objects
        assert set(inspect(connection).get_table_names()) == tables


def test_pg_legacy_stamp_is_translated_only_by_a_valid_online_upgrade(engine, alembic_config):
    core = LEGACY_STAMPS[LEGACY_PLACEHOLDER]
    prepare_historical(alembic_config, engine, core)
    with engine.begin() as connection:
        set_stamp(connection, LEGACY_PLACEHOLDER)
        before, objects = rows_snapshot(connection), archive_objects(connection)
    message = f"Can't locate revision identified by '{LEGACY_PLACEHOLDER}'"
    with pytest.raises(CommandError, match=message):
        command.downgrade(alembic_config, "base")
    with pytest.raises(CommandError, match=message):
        command.current(alembic_config)
    with pytest.raises(CommandError, match="Can't locate revision"):
        command.upgrade(alembic_config, "unknown_target")
    with engine.connect() as connection:
        assert revision(connection) == LEGACY_PLACEHOLDER
        assert rows_snapshot(connection) == before
        assert archive_objects(connection) == objects
    command.upgrade(alembic_config, core)
    with engine.connect() as connection:
        assert revision(connection) == core
        assert rows_snapshot(connection) == before
        assert archive_objects(connection) == objects
