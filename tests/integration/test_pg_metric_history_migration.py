"""PostgreSQL catalog, guard, role and downgrade acceptance for core 0049."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from support.apple_migration import CORE_0041, LEGACY_STAMPS, install_historical, seed, set_stamp
from support.metric_history import METRIC, OWNER, prepared, row_values
from support.migration_chain import APPLE_CORE, APPLE_TABLES, HEAD, PLUGIN_SENDING
from test_pg_app_role import provisioned as provisioned

from app.services.archive.raw_history_verification import verify_guards
from app.services.operations.metric_history_store import MetricHistoryStore
from migrations.metric_history_schema import TABLE, metric_history_table

pytestmark = pytest.mark.integration
TABLE_OBJECT = metric_history_table(True)
LEGACY = "20261116_a008"


@pytest.fixture
def engine(database_url):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"), hide_parameters=True)
    try:
        yield engine
    finally:
        engine.dispose()


def stamp(connection):
    return connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all()


def objects(connection):
    return connection.exec_driver_sql(
        "SELECT c.oid, c.relname, t.tgname, t.tgenabled::text, pg_get_triggerdef(t.oid) "
        "FROM pg_class AS c JOIN pg_namespace AS n ON c.relnamespace = n.oid "
        "LEFT JOIN pg_trigger AS t ON t.tgrelid = c.oid "
        "WHERE n.nspname = 'public' AND (starts_with(c.relname::text, 'plugin_metric') OR "
        "c.oid IN (SELECT indexrelid FROM pg_index "
        "WHERE indrelid = 'public.plugin_metric_results'::regclass)) "
        "ORDER BY c.oid, t.tgname"
    ).all()


@pytest.mark.parametrize(
    "start", [None, APPLE_CORE, PLUGIN_SENDING, CORE_0041, LEGACY, "dual-head"]
)
def test_pg_metric_migration_start_matrix(alembic_config, engine, start):
    if start == "dual-head":
        command.upgrade(alembic_config, "20261108_0028")
        command.upgrade(alembic_config, "20261109_p001")
        with engine.connect() as connection:
            assert set(stamp(connection)) == {"20261108_0028", "20261109_p001"}
    elif start == LEGACY:
        command.upgrade(alembic_config, LEGACY_STAMPS[LEGACY])
        with engine.begin() as connection:
            install_historical(connection)
            seed(connection, *APPLE_TABLES)
            set_stamp(connection, LEGACY)
    elif start is not None:
        command.upgrade(alembic_config, start)
    assert not inspect(engine).has_table(TABLE, schema="public")
    command.upgrade(alembic_config, "head")
    command.check(alembic_config)
    with engine.connect() as connection:
        assert stamp(connection) == [HEAD]
        assert connection.execute(TABLE_OBJECT.select()).all() == []
        assert connection.exec_driver_sql(
            "SELECT data_type FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = 'plugin_metric_results' AND column_name IN ('id', 'value') "
            "ORDER BY column_name"
        ).scalars().all() == ["bigint", "double precision"]


@pytest.mark.parametrize("target", [APPLE_CORE, "base"])
def test_pg_metric_downgrade_requires_empty_table(alembic_config, engine, target):
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, target)
    assert not inspect(engine).has_table(TABLE, schema="public")
    command.upgrade(alembic_config, "head")
    with engine.begin() as connection:
        connection.execute(TABLE_OBJECT.insert(), [row_values(1), row_values(2)])
        before = objects(connection), connection.execute(TABLE_OBJECT.select()).all()
    with pytest.raises(RuntimeError, match="plugin_metric_results holds rows; downgrade refused"):
        command.downgrade(alembic_config, target)
    with engine.connect() as connection:
        assert stamp(connection) == [HEAD]
        assert (objects(connection), connection.execute(TABLE_OBJECT.select()).all()) == before


def test_pg_metric_guards_are_always_active_in_replica_session(engine, migrated):
    with engine.begin() as connection:
        connection.execute(TABLE_OBJECT.insert(), row_values())
        records = connection.execute(TABLE_OBJECT.select()).all()
        for role in ("origin", "replica"):
            connection.exec_driver_sql(f"SET LOCAL session_replication_role = {role}")
            for operation, sql in (
                ("UPDATE", "UPDATE public.plugin_metric_results SET value = 12"),
                ("DELETE", "DELETE FROM public.plugin_metric_results"),
                ("TRUNCATE", "TRUNCATE public.plugin_metric_results"),
            ):
                with (
                    pytest.raises(DBAPIError, match=f"{operation} refused"),
                    connection.begin_nested(),
                ):
                    connection.exec_driver_sql(sql)
        assert connection.execute(TABLE_OBJECT.select()).all() == records
        guards = [row for row in objects(connection) if row.tgname]
        assert {(row.tgname, row.tgenabled) for row in guards} == {
            ("plugin_metric_results_append_only", "A"),
            ("plugin_metric_results_no_truncate", "A"),
        }


async def test_pg_app_role_has_access_to_public_history_and_cannot_remove_guards(provisioned):
    owner_sessions, engine = provisioned
    async with engine.connect() as connection:
        await connection.exec_driver_sql("CREATE TEMP TABLE plugin_metric_results (decoy integer)")
        await connection.exec_driver_sql("SET search_path TO pg_temp, public")
        await connection.commit()
        store = MetricHistoryStore(async_sessionmaker(connection))
        first = await store.append(prepared())
        assert (await store.page(OWNER, METRIC, None, None, "full", 1)).items == (first,)
        assert (
            await connection.scalar(text("SELECT count(*) FROM pg_temp.plugin_metric_results")) == 0
        )
        await connection.rollback()
        for sql, message in (
            ("UPDATE public.plugin_metric_results SET value = 12", "UPDATE refused"),
            ("DELETE FROM public.plugin_metric_results", "DELETE refused"),
            ("TRUNCATE public.plugin_metric_results", "permission denied"),
            ("ALTER TABLE public.plugin_metric_results DISABLE TRIGGER ALL", "must be owner"),
        ):
            with pytest.raises(DBAPIError, match=message):
                async with connection.begin_nested():
                    await connection.exec_driver_sql(sql)
        await connection.rollback()
        await connection.exec_driver_sql("RESET search_path")
        await connection.commit()
    async with owner_sessions() as session:
        assert await verify_guards(session) == []
        assert await session.scalar(text("SELECT count(*) FROM public.plugin_metric_results")) == 1
