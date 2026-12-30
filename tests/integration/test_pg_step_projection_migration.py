"""Migration 0050 never queues every archive writer behind an open sync transaction, and its
downgrade drops only the disposable packets: every raw, normalized and history row stays."""

from datetime import timedelta

import pytest
from alembic import command
from derived_records import T0, snapshot, steps, store
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.migration_chain import (
    APPLE_PACKAGE_TABLES,
    CONTEXT_JOURNAL_TABLES,
    DAILY_VALIDITY_TABLES,
    HEAD,
    METRIC_HISTORY,
    PACKAGE_IMPORT_TABLES,
    PENDING_MISS_TABLES,
    RAW_SEEN_TABLES,
    READ_SOURCE_TABLES,
    REDACTION_TABLES,
    SELECTED_DIRTY,
    SLEEP_CHOICE_TABLES,
    STEP_PACKET_TABLES,
)

from app.models.plugins import PluginAudit
from app.services.readers import step_maintenance

pytestmark = pytest.mark.integration
# Tables of later revisions, left out of the snapshots (gone below them).
KEPT = (
    STEP_PACKET_TABLES
    | RAW_SEEN_TABLES
    | PENDING_MISS_TABLES
    | SLEEP_CHOICE_TABLES
    | APPLE_PACKAGE_TABLES
    | CONTEXT_JOURNAL_TABLES
    | READ_SOURCE_TABLES
    | PACKAGE_IMPORT_TABLES
    | DAILY_VALIDITY_TABLES
    | REDACTION_TABLES
)
NEWER_COLUMNS = {("plugin_audit", "read_source_host")}


def test_0050_gives_up_on_a_held_writer_lock_and_changes_nothing(
    database_url, alembic_config, monkeypatch
) -> None:
    command.upgrade(alembic_config, METRIC_HISTORY)
    # Safety net for the test only: without the migration's own lock_timeout the upgrade
    # would wait as long as the writer stays open; this turns that into a failure.
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=20000")
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    blocker = engine.connect()
    try:
        # What an uncommitted sync page holds on the normalized steps.
        blocker.execute(text("LOCK TABLE steps IN ROW EXCLUSIVE MODE"))
        with pytest.raises(OperationalError, match="lock timeout"):
            command.upgrade(alembic_config, "head")
        blocker.rollback()
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
                METRIC_HISTORY
            )
            assert connection.scalar(text("SELECT to_regclass('google_step_hours')")) is None
            assert not connection.scalar(
                text("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'step\\_%'")
            )
        monkeypatch.delenv("PGOPTIONS")
        command.upgrade(alembic_config, "head")  # once the writer commits, it just works
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
        # 0059 also locks raw_health_data and gives up on its own (its test is in
        # test_pg_selected_input_invalidation.py): step down through it to reach 0050.
        command.downgrade(alembic_config, SELECTED_DIRTY)
        blocker.execute(text("LOCK TABLE raw_health_data IN ROW EXCLUSIVE MODE"))
        with pytest.raises(OperationalError, match="lock timeout"):
            command.downgrade(alembic_config, METRIC_HISTORY)
        blocker.rollback()
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
                SELECTED_DIRTY
            )
    finally:
        blocker.close()
        engine.dispose()


async def test_downgrade_drops_filled_packets_only_and_upgrade_refills(
    database_url, alembic_config
) -> None:
    command.upgrade(alembic_config, "head")
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await store(sessions, "steps", steps("a", 4096, T0, T0 + timedelta(hours=1)))
        await step_maintenance.refresh_step_hours(sessions, budget=30)
        assert await step_maintenance.fill_is_ready(sessions)
        async with sessions.begin() as session:
            session.add(
                PluginAudit(
                    id="fixture-audit-event",
                    action="install",
                    actor_category="operator",
                    result="succeeded",
                    changed_keys=["fixture-key"],
                )
            )
        async with sessions() as session:
            before = await snapshot(session, KEPT, newer_columns=NEWER_COLUMNS)
            assert len(before["plugin_audit"]) == 1
            assert await session.scalar(text("SELECT count(*) FROM google_step_hours")) == 1
        # The packets hold rows: still dropped (disposable), never the archive. (Below 0051 the
        # sightings and pending-miss tables are gone too; this archive has none.)
        command.downgrade(alembic_config, METRIC_HISTORY)
        async with sessions() as session:
            assert await snapshot(session, KEPT, newer_columns=NEWER_COLUMNS) == before
            assert await session.scalar(text("SELECT to_regclass('google_step_hours')")) is None
            assert not await session.scalar(
                text("SELECT count(*) FROM pg_proc WHERE proname LIKE 'healthos\\_step\\_%'")
            )
        await engine.dispose()  # the upgrade replaces the triggers this pool's plans saw
        engine = create_async_engine(database_url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        command.upgrade(alembic_config, "head")
        await step_maintenance.refresh_step_hours(sessions, budget=30)
        assert await step_maintenance.fill_is_ready(sessions)
        async with sessions() as session:
            assert await snapshot(session, KEPT, newer_columns=NEWER_COLUMNS) == before
    finally:
        await engine.dispose()
