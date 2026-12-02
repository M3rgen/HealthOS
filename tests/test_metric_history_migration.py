"""Core 0049 is additive and its SQLite guards defend every conflict target."""

from io import StringIO

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError
from support.apple_migration import CORE_0041, LEGACY_STAMPS, install_historical, seed, set_stamp
from support.metric_history import row_values
from support.migration_chain import APPLE_CORE, APPLE_TABLES, HEAD, METRIC_HISTORY, PLUGIN_SENDING

from app.core.config import get_settings
from app.db.base import Base
from migrations.metric_history_schema import SQLITE_TRIGGERS, TABLE, metric_history_table

LEGACY = "20261116_a008"
TABLE_OBJECT = metric_history_table(False)


@pytest.fixture
def database(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'metric-schema.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        yield Config("alembic.ini"), engine
    finally:
        engine.dispose()
        get_settings.cache_clear()


def stamp(connection):
    return connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all()


def snapshot(connection):
    schema = connection.exec_driver_sql("SELECT * FROM sqlite_schema ORDER BY name").all()
    records = connection.execute(TABLE_OBJECT.select().order_by(TABLE_OBJECT.c.id)).all()
    sequence = connection.exec_driver_sql("SELECT * FROM sqlite_sequence ORDER BY name").all()
    return stamp(connection), schema, records, sequence


@pytest.mark.parametrize(
    "start", [None, APPLE_CORE, PLUGIN_SENDING, CORE_0041, LEGACY, "dual-head"]
)
def test_metric_table_installs_from_each_supported_start(database, start):
    config, engine = database
    if start == "dual-head":
        command.upgrade(config, "20261108_0028")
        command.upgrade(config, "20261109_p001")
        with engine.connect() as connection:
            assert set(stamp(connection)) == {"20261108_0028", "20261109_p001"}
    elif start == LEGACY:
        command.upgrade(config, LEGACY_STAMPS[LEGACY])
        with engine.begin() as connection:
            install_historical(connection)
            seed(connection, *APPLE_TABLES)
            set_stamp(connection, LEGACY)
    elif start is not None:
        command.upgrade(config, start)
    assert not inspect(engine).has_table(TABLE)
    command.upgrade(config, "head")
    command.check(config)
    with engine.connect() as connection:
        assert stamp(connection) == [HEAD]
        assert connection.execute(TABLE_OBJECT.select()).all() == []
        assert {column["name"] for column in inspect(connection).get_columns(TABLE)} == set(
            TABLE_OBJECT.columns.keys()
        )
        indexes = inspect(connection).get_indexes(TABLE)
        assert [(ix["name"], ix["column_names"]) for ix in indexes] == [
            ("ix_plugin_metric_history", ["plugin_id", "owner_key", "local_id", "id"])
        ]


@pytest.mark.parametrize("setup", ["migrated", "metadata"])
def test_guards_refuse_mutation_and_all_replace_routes(database, setup):
    config, engine = database
    if setup == "migrated":
        command.upgrade(config, "head")
    else:
        Base.metadata.create_all(engine)
    with engine.begin() as connection:
        first = connection.execute(
            TABLE_OBJECT.insert().values(**row_values())
        ).inserted_primary_key[0]
        guards = connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_schema WHERE type='trigger' AND tbl_name=?", (TABLE,)
        ).all()
        assert dict(guards) == {name: sql for name, (_, sql) in SQLITE_TRIGGERS.items()}
        before = connection.execute(TABLE_OBJECT.select()).all()
    # Keep an independent connection, including the case an external SQLite client
    # bypasses HealthOS's connection-local recursive trigger setup.
    with engine.connect() as blocker, engine.connect() as writer:
        assert blocker.connection.driver_connection is not writer.connection.driver_connection
        writer.exec_driver_sql("PRAGMA recursive_triggers = OFF")
        for operation in (TABLE_OBJECT.update().values(value=99), TABLE_OBJECT.delete()):
            with pytest.raises(IntegrityError, match="keeps every record"):
                writer.execute(operation)
        for values in (
            row_values(2, id=first),
            row_values(2, id=first + 100, result_version=1),
            row_values(1, id=first + 200, result_version=3),
        ):
            with pytest.raises(IntegrityError, match="conflicting insert refused"):
                writer.execute(TABLE_OBJECT.insert().prefix_with("OR REPLACE").values(**values))
        assert blocker.execute(TABLE_OBJECT.select()).all() == before
        writer.commit()
    with engine.begin() as connection:
        later = connection.execute(
            TABLE_OBJECT.insert().values(**row_values(2))
        ).inserted_primary_key[0]
        assert later > first
        assert (
            connection.execute(TABLE_OBJECT.select().order_by(TABLE_OBJECT.c.id)).all()[:1]
            == before
        )


@pytest.mark.parametrize(
    "change",
    [
        {"result_version": 0},
        {"window_stop_us": 100},
        {"value": None, "missing_reason": ""},
        {"provenance": "fixture"},
        {"cutoff_basis": "fixture"},
        {"input_digest": "short"},
        {"unit": ""},
        {"entry_bytes": 0},
    ],
)
def test_history_schema_checks_required_invariants(database, change):
    _, engine = database
    Base.metadata.create_all(engine)
    with engine.begin() as connection, pytest.raises(IntegrityError, match="CHECK constraint"):
        connection.execute(TABLE_OBJECT.insert().values(**row_values(**change)))


@pytest.mark.parametrize("target", [APPLE_CORE, "base"])
def test_downgrade_accepts_empty_history_only_and_keeps_populated_snapshot(database, target):
    config, engine = database
    # Its own revision: SQLite commits a later revision's (disposable) downgrade step first.
    command.upgrade(config, METRIC_HISTORY)
    command.downgrade(config, target)
    assert not inspect(engine).has_table(TABLE)
    command.upgrade(config, METRIC_HISTORY)
    with engine.begin() as connection:
        connection.execute(TABLE_OBJECT.insert(), [row_values(1), row_values(2)])
        before = snapshot(connection)
    with pytest.raises(RuntimeError, match="plugin_metric_results holds rows; downgrade refused"):
        command.downgrade(config, target)
    with engine.connect() as connection:
        assert snapshot(connection) == before


def test_early_base_loss_refusal_keeps_empty_metric_schema_and_stamp(database):
    config, engine = database
    command.upgrade(config, "head")
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO user_profile (id, sex) VALUES (1, NULL)")
        before_profile = connection.exec_driver_sql("SELECT * FROM user_profile").all()
        connection.exec_driver_sql(
            "INSERT INTO raw_health_data (id, data_type, google_data_point_id, raw_json, "
            "payload_hash, first_seen_at, last_seen_at) "
            "VALUES ('fixture', 'fixture', 'fixture', '{}', 'fixture', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        before = snapshot(connection)
    with pytest.raises(RuntimeError, match="raw_health_data holds rows"):
        command.downgrade(config, "base")
    with engine.connect() as connection:
        assert snapshot(connection) == before
        assert connection.exec_driver_sql("SELECT * FROM user_profile").all() == before_profile


def test_offline_metric_revision_uses_native_types_and_refuses_downgrade(database, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg:///offline")
    get_settings.cache_clear()
    output = StringIO()
    config = Config("alembic.ini", output_buffer=output)
    command.upgrade(config, f"{APPLE_CORE}:{METRIC_HISTORY}", sql=True)
    ddl = output.getvalue()
    assert "CREATE TABLE public.plugin_metric_results" in ddl
    assert "BIGINT GENERATED BY DEFAULT AS IDENTITY" in ddl and "DOUBLE PRECISION" in ddl
    assert "EXECUTE FUNCTION public.healthos_refuse_change()" in ddl
    assert "ENABLE ALWAYS TRIGGER plugin_metric_results_no_truncate" in ddl
    assert all(word not in ddl for word in ("CREATE FUNCTION", "DROP ", " IF NOT EXISTS"))
    with pytest.raises(RuntimeError, match="requires an online downgrade"):
        command.downgrade(config, f"{METRIC_HISTORY}:{APPLE_CORE}", sql=True)
