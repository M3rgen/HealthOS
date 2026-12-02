"""Noted first misses before a deletion mark (migration 0053) on PostgreSQL.

A complete fetch that misses a record notes it in the narrow raw_health_data_pending_misses and
rewrites no raw row; the second complete miss a day later marks it. A fetch that finds another
one deciding the data type notes and marks nothing, never waiting. Every archive here is
synthetic.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from identity_records import STEPS, T0, phone, raw_rows, steps
from identity_records import store as store_page
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from support.migration_chain import COVERAGE_CELLS, HEAD

from app.models.raw_pending_miss import RawHealthDataPendingMiss
from app.services.archive import pending_misses
from app.services.archive.source_deletions import SyncRules, mark_source_deletions
from app.services.archive.storage import store_records
from app.services.identities import try_lock_deferrals

pytestmark = pytest.mark.integration
MINUTE = timedelta(minutes=1)
WINDOW = (T0, T0 + timedelta(hours=1))
XACT = text(
    "SELECT relname, n_tup_ins, n_tup_upd, n_tup_del FROM pg_stat_xact_user_tables "
    "WHERE relname IN ('raw_health_data', 'raw_health_data_pending_misses')"
)
TABLES = ("raw_health_data", "raw_health_data_pending_misses")


async def _marked_in_one_transaction(sessions, since):
    """Mark with two misses and return (marked, own row counters: table -> (ins, upd, del))."""

    async def counters(session):
        found = {name: tuple(rest) for name, *rest in await session.execute(XACT)}
        return {name: found.get(name, (0, 0, 0)) for name in TABLES}

    async with sessions() as session, session.begin():
        before = await counters(session)
        marked = await mark_source_deletions(session, STEPS, *WINDOW, since, rules=SyncRules())
        after = await counters(session)
    return marked, {
        name: tuple(b - a for a, b in zip(before[name], after[name], strict=True))
        for name in TABLES
    }


async def _noted(sessions) -> int:
    async with sessions() as session:
        return len((await session.scalars(select(RawHealthDataPendingMiss.raw_id))).all())


async def test_a_first_miss_rewrites_no_raw_row_and_the_second_one_marks(pg_sessions, clock):
    records = [steps(100 + n, T0 + n * MINUTE, phone()) for n in range(30)]
    await store_page(pg_sessions, STEPS, *records)
    first = clock.advance(hours=1)
    await store_page(pg_sessions, STEPS, *records[10:])  # the complete fetch misses ten

    marked, counted = await _marked_in_one_transaction(pg_sessions, first)
    assert marked == 0
    assert counted == {"raw_health_data": (0, 0, 0), "raw_health_data_pending_misses": (10, 0, 0)}

    # Within the day: nothing changes, the notes stay as they were.
    since = clock.advance(hours=3)
    await store_page(pg_sessions, STEPS, *records[10:])
    marked, counted = await _marked_in_one_transaction(pg_sessions, since)
    assert marked == 0
    assert counted == {"raw_health_data": (0, 0, 0), "raw_health_data_pending_misses": (0, 0, 0)}

    # A day after the first: marked, notes removed.
    clock.now = since = first + pending_misses.SECOND_MISS_AFTER
    await store_page(pg_sessions, STEPS, *records[10:])
    marked, counted = await _marked_in_one_transaction(pg_sessions, since)
    assert marked == 10
    assert counted == {"raw_health_data": (0, 10, 0), "raw_health_data_pending_misses": (0, 0, 10)}
    rows = await raw_rows(pg_sessions, STEPS)
    assert sum(row.source_deleted_at is not None for row in rows) == 10


async def test_a_return_between_the_misses_voids_the_note(pg_sessions):
    records = [steps(100 + n, T0 + n * MINUTE, phone()) for n in range(4)]
    await store_page(pg_sessions, STEPS, *records)
    since = datetime.now(UTC)
    assert (await _marked_in_one_transaction(pg_sessions, since))[0] == 0
    assert await _noted(pg_sessions) == 4
    await store_page(pg_sessions, STEPS, records[0])  # returned, unchanged: a sighting only
    # A day later the other three are missed again and marked; the returned one starts over.
    later = datetime.now(UTC) + pending_misses.SECOND_MISS_AFTER
    marked, counted = await _marked_in_one_transaction(pg_sessions, later)
    assert marked == 3
    assert counted["raw_health_data_pending_misses"] == (0, 1, 3)  # re-noted, three removed
    async with pg_sessions() as session:
        [first] = (await session.scalars(select(RawHealthDataPendingMiss.first_missed_at))).all()
    assert first == later


async def test_a_fetch_finding_another_one_deciding_waits_for_nothing_and_notes_nothing(
    pg_sessions,
):
    records = [steps(100 + n, T0 + n * MINUTE, phone()) for n in range(3)]
    await store_page(pg_sessions, STEPS, *records)
    since = datetime.now(UTC)
    async with pg_sessions() as other, other.begin():
        assert await try_lock_deferrals(other, STEPS.name)  # another complete fetch deciding
        marked = await asyncio.wait_for(_marked_in_one_transaction(pg_sessions, since), 10)
        assert marked == (
            0,
            {"raw_health_data": (0, 0, 0), "raw_health_data_pending_misses": (0, 0, 0)},
        )
    assert (await _marked_in_one_transaction(pg_sessions, since))[0] == 0
    assert await _noted(pg_sessions) == 3


async def test_a_row_a_page_holds_is_neither_noted_nor_marked(pg_sessions):
    records = [steps(100 + n, T0 + n * MINUTE, phone()) for n in range(2)]
    await store_page(pg_sessions, STEPS, *records)
    since = datetime.now(UTC)
    assert (await _marked_in_one_transaction(pg_sessions, since))[0] == 0
    later = since + pending_misses.SECOND_MISS_AFTER
    async with pg_sessions() as writer, writer.begin():
        # An open page returns the first record unchanged: it holds that row's lock.
        await store_records(writer, STEPS, [records[0]])
        marked, counted = await asyncio.wait_for(_marked_in_one_transaction(pg_sessions, later), 10)
        assert marked == 1  # the other one; the held row is skipped, its note kept
        assert counted["raw_health_data_pending_misses"] == (0, 0, 1)
    # Committed: the held record was returned, so its note no longer holds.
    assert (await _marked_in_one_transaction(pg_sessions, later))[0] == 0


def test_0053_gives_up_on_a_held_writer_lock_and_changes_nothing(
    database_url, alembic_config, monkeypatch
) -> None:
    command.upgrade(alembic_config, COVERAGE_CELLS)
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=20000")
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    blocker = engine.connect()
    try:
        # What an uncommitted sync page holds on the archive.
        blocker.execute(text("LOCK TABLE raw_health_data IN ROW EXCLUSIVE MODE"))
        with pytest.raises(OperationalError, match="lock timeout"):
            command.upgrade(alembic_config, "head")
        blocker.rollback()
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
                COVERAGE_CELLS
            )
            assert connection.scalar(text(f"SELECT to_regclass('{TABLES[1]}')")) is None
        monkeypatch.delenv("PGOPTIONS")
        command.upgrade(alembic_config, "head")
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
    finally:
        blocker.close()
        engine.dispose()


async def test_0053_downgrade_drops_the_notes_and_keeps_every_raw_row(
    database_url, alembic_config
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    command.upgrade(alembic_config, "head")
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await store_page(sessions, STEPS, steps(100, T0, phone()), steps(101, T0 + MINUTE))
        assert (await _marked_in_one_transaction(sessions, datetime.now(UTC)))[0] == 0
        assert await _noted(sessions) == 2
        async with sessions() as session:
            before = (await session.execute(text("SELECT * FROM raw_health_data"))).all()
    finally:
        await engine.dispose()
    sync = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        command.downgrade(alembic_config, COVERAGE_CELLS)  # disposable: dropped with its rows
        with sync.connect() as connection:
            assert connection.scalar(text(f"SELECT to_regclass('{TABLES[1]}')")) is None
            assert connection.execute(text("SELECT * FROM raw_health_data")).all() == before
        command.upgrade(alembic_config, "head")
        with sync.connect() as connection:
            assert connection.scalar(text(f"SELECT count(*) FROM {TABLES[1]}")) == 0
            indexes = connection.execute(
                text("SELECT indexdef FROM pg_indexes WHERE tablename = :table ORDER BY 1"),
                {"table": TABLES[1]},
            ).scalars()
            assert [index.split(" USING ")[1] for index in indexes] == [
                "btree (data_type, first_missed_at)",
                "btree (raw_id)",
            ]
    finally:
        sync.dispose()
