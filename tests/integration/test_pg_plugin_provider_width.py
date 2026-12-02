"""Prove provider widening against the shipped views, indexes, triggers and populated rows."""

from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from support.migration_chain import HEAD, RAW_SEEN_VIEWS, RECEIVER_GRANTS, step_packet_triggers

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
            "SELECT t.tgrelid,t.tgname,t.tgenabled::text,pg_get_triggerdef(t.oid) FROM pg_trigger t"
            " JOIN pg_class c ON c.oid=t.tgrelid WHERE NOT t.tgisinternal "
            "AND c.relname=ANY(:tables) "
            "ORDER BY t.tgrelid,t.tgname"
        ),
        {"tables": list(NORMALIZED_TABLES)},
    ).all()
    return views, indexes, triggers


def besides_step_packets(objects, before):
    """Schema objects at head, once 0050's step packet triggers on ``steps`` and 0051's
    history view are set apart.

    0050 adds disposable step packet triggers to the normalized ``steps`` table and 0051
    replaces the history view; every other object 0045 widened around must come through
    later migrations unchanged.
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
    return sorted(kept), indexes, [row for row in triggers if row.tgname not in added]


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
            assert besides_step_packets(schema_definitions(conn), objects) == objects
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
            assert besides_step_packets(schema_definitions(conn), objects) == objects
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
    finally:
        engine.dispose()
