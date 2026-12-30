"""Prove provider widening against the shipped views, indexes, triggers and populated rows."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from support.migration_chain import (
    HEAD,
    RAW_SEEN_VIEWS,
    RECEIVER_GRANTS,
    SELECTED_MIGRATION,
    step_packet_triggers,
)

from app.models.health import Steps
from migrations.versions.plugin_projection_provider_width import NORMALIZED_TABLES

pytestmark = pytest.mark.integration


def schema_definitions(conn):
    views = conn.execute(
        text(
            "SELECT viewname, definition FROM pg_views WHERE schemaname='public' ORDER BY viewname"
        )
    ).all()
    indexes = conn.execute(
        text(
            "SELECT indexname,indexdef FROM pg_indexes WHERE schemaname='public' "
            "AND tablename = ANY(:tables) ORDER BY indexname"
        ),
        {"tables": list(NORMALIZED_TABLES)},
    ).all()
    triggers = conn.execute(
        text(
            "SELECT t.tgrelid,c.relname,t.tgname,t.tgenabled::text,pg_get_triggerdef(t.oid) AS ddl"
            " FROM pg_trigger t"
            " JOIN pg_class c ON c.oid=t.tgrelid WHERE NOT t.tgisinternal "
            "AND c.relnamespace='public'::regnamespace AND c.relname=ANY(:tables) "
            "ORDER BY t.tgrelid,t.tgname"
        ),
        {"tables": list(NORMALIZED_TABLES)},
    ).all()
    return views, indexes, triggers


def assert_replaced_triggers(conn, triggers, updated):
    observed = {row.tgname: row for row in triggers}
    for name in sorted(updated):
        table, definition = SELECTED_MIGRATION.PG_TRIGGERS[name]
        row = observed[name]
        assert row.relname == table
        assert row.tgenabled == "A"
        sample = f"check_0058_{table}"
        conn.exec_driver_sql(f"CREATE TEMP TABLE {sample} (LIKE public.{table})")
        conn.exec_driver_sql(definition.replace(f" ON {table} ", f" ON pg_temp.{sample} ", 1))
        expected = conn.scalar(
            text("""
                SELECT pg_get_triggerdef(oid) FROM pg_trigger
                WHERE tgrelid=CAST(:relation AS regclass) AND tgname=:name
            """),
            {"relation": f"pg_temp.{sample}", "name": name},
        )
        canonical = re.compile(r" ON \S+ ")
        assert canonical.sub(" ON checked_table ", expected, count=1) == canonical.sub(
            " ON checked_table ", row.ddl, count=1
        ), name
        conn.exec_driver_sql(f"DROP TABLE pg_temp.{sample}")


def besides_step_packets(conn, objects, before):
    """Schema objects at head, once 0050's step packet triggers on ``steps`` and 0051's
    history view and the later weight range index are set apart.

    0050 adds disposable step packet triggers to the normalized ``steps`` table and 0051
    replaces the history view. Verify the provider/time index explicitly so that all
    earlier indexes must still be present, in full, with no other changes.
    """
    views, indexes, triggers = objects
    added = {row.tgname for row in triggers} - {row.tgname for row in before[2]}
    assert added == step_packet_triggers(NORMALIZED_TABLES)
    # 0051 replaced the history view (a current row's last sighting reads its sightings);
    # every other view is unchanged.
    replaced = [view for view in views if view.viewname in RAW_SEEN_VIEWS]
    assert len(replaced) == 1 and "raw_health_data_seen" in replaced[0].definition
    kept = [view for view in views if view.viewname not in RAW_SEEN_VIEWS]
    kept += [view for view in before[0] if view.viewname in RAW_SEEN_VIEWS]
    updated = {
        name
        for name, (table, _) in SELECTED_MIGRATION.PG_TRIGGERS.items()
        if table in NORMALIZED_TABLES
    }
    assert updated <= {row.tgname for row in before[2]}
    assert updated <= {row.tgname for row in triggers}
    assert_replaced_triggers(conn, triggers, updated)
    kept_triggers = [row for row in triggers if row.tgname not in added | updated]
    kept_triggers.extend(row for row in before[2] if row.tgname in updated)
    name = "ix_weight_provider_timestamp"
    added_indexes = [row for row in indexes if row.indexname == name]
    assert len(added_indexes) == 1
    assert added_indexes[0].indexdef.replace('"timestamp"', "timestamp") == (
        f"CREATE INDEX {name} ON public.weight USING btree (provider, timestamp)"
    )
    original = [row for row in indexes if row.indexname != name]
    return sorted(kept), original, sorted(kept_triggers)


def widths(conn):
    return dict(
        conn.execute(
            text(
                "SELECT table_name,character_maximum_length FROM information_schema.columns "
                "WHERE table_schema='public' AND column_name='provider' AND table_name=ANY(:tables)"
            ),
            {"tables": list(NORMALIZED_TABLES)},
        ).all()
    )


def test_width_preserves_existing_objects_and_refuses_loss(database_url, alembic_config):
    engine = create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
    start = datetime(2026, 1, 1, tzinfo=UTC)

    def insert(conn, provider, key):
        conn.execute(
            Steps.__table__.insert().values(
                google_data_point_id=key,
                provider=provider,
                start_time=start,
                end_time=start + timedelta(hours=1),
                count=7,
            )
        )

    def rows(conn):
        return conn.execute(text("SELECT * FROM public.steps ORDER BY google_data_point_id")).all()

    try:
        command.upgrade(alembic_config, RECEIVER_GRANTS)
        with engine.begin() as conn:
            insert(conn, "GOOGLE", "synthetic-step")
            before = rows(conn)
            objects = schema_definitions(conn)
            assert all(objects)
            assert widths(conn) == dict.fromkeys(NORMALIZED_TABLES, 16)
        command.upgrade(alembic_config, HEAD)
        with engine.begin() as conn:
            assert widths(conn) == dict.fromkeys(NORMALIZED_TABLES, 40)
            assert rows(conn) == before
            assert besides_step_packets(conn, schema_definitions(conn), objects) == objects
            for removal in (
                "DROP TRIGGER derived_steps_insert ON public.steps",
                "DROP INDEX public.ix_weight_provider_timestamp",
            ):
                savepoint = conn.begin_nested()
                try:
                    conn.exec_driver_sql(removal)
                    with pytest.raises(AssertionError):
                        besides_step_packets(conn, schema_definitions(conn), objects)
                finally:
                    savepoint.rollback()
        command.downgrade(alembic_config, RECEIVER_GRANTS)
        with engine.begin() as conn:
            assert widths(conn) == dict.fromkeys(NORMALIZED_TABLES, 16)
            assert rows(conn) == before and schema_definitions(conn) == objects
        command.upgrade(alembic_config, HEAD)
        with engine.begin() as conn:
            insert(conn, "PLUGIN:" + "a." + "b" * 31, "synthetic-plugin-step")
            full = rows(conn)
        with pytest.raises(RuntimeError, match="long provider"):
            command.downgrade(alembic_config, RECEIVER_GRANTS)
        with engine.begin() as conn:
            assert widths(conn) == dict.fromkeys(NORMALIZED_TABLES, 40)
            assert rows(conn) == full
            assert besides_step_packets(conn, schema_definitions(conn), objects) == objects
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
    finally:
        engine.dispose()
