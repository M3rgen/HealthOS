"""Sightings of unchanged raw records (migration 0051) on PostgreSQL.

A page of records Google returns unchanged updates no raw row: no new row version, no index
entry, no archive trigger (step and heart packets stay current); its sightings are HOT updates of
the narrow raw_health_data_seen. Deletion marking still sees them, also on its skip-locked path.
Every archive here is synthetic.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from derived_records import DAY, T0, steps, store, summary
from identity_records import HEART, STEPS, heart, legacy, mark, raw_rows
from identity_records import steps as step_record
from identity_records import store as store_page
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.migration_chain import HEAD, STEP_PROJECTION
from test_heart_corrections import heart as heart_point

from app.core.timeutil import as_utc
from app.google_health.data_types import REGISTRY
from app.models.heart_projection import HeartHour
from app.models.identity_tables import RawHealthDataSupersession
from app.models.raw_seen import RawHealthDataSeen, fold_sightings, last_seen
from app.models.state import RawHealthData
from app.models.step_projection import StepHour
from app.parsers.identity import source_fingerprint
from app.services.archive.archive_verification import verify_archive
from app.services.archive.storage import store_records
from app.services.interpretation import google_daily_readers as reader
from app.services.readers import DashboardSources, daily_window, step_maintenance

pytestmark = pytest.mark.integration
QUARTER = timedelta(minutes=15)
XACT = text(
    "SELECT relname, n_tup_ins, n_tup_upd, n_tup_hot_upd FROM pg_stat_xact_user_tables "
    "WHERE relname IN ('raw_health_data', 'raw_health_data_seen')"
)


async def _stored_in_one_transaction(sessions, kind, records):
    """Store one page and return its own row counters: table -> (inserted, updated, HOT).

    The transaction's view may still hold counts of earlier transactions of the connection that
    were not reported yet (PostgreSQL 15+); nothing is reported inside a transaction, so the
    difference is this page's own."""

    async def counters(session):
        found = {name: tuple(rest) for name, *rest in await session.execute(XACT)}
        return {
            name: found.get(name, (0, 0, 0)) for name in ("raw_health_data", "raw_health_data_seen")
        }

    async with sessions() as session, session.begin():
        before = await counters(session)
        await store_records(session, REGISTRY[kind], list(records))
        after = await counters(session)
    return {
        name: tuple(b - a for a, b in zip(before[name], after[name], strict=True)) for name in after
    }


async def _hours(sessions):
    async with sessions() as session:
        step = dict((await session.execute(select(StepHour.bucket, StepHour.revision))).all())
        heart_hours = dict(
            (await session.execute(select(HeartHour.bucket, HeartHour.revision))).all()
        )
        pending = await session.scalar(
            text(
                "SELECT (SELECT count(*) FROM google_step_pending)"
                " + (SELECT count(*) FROM google_heart_pending)"
            )
        )
    return step, heart_hours, pending


async def test_an_unchanged_page_rewrites_no_raw_row_and_bumps_no_packet(pg_sessions):
    step_page = [steps(f"s{i}", 4096, T0 + QUARTER * i, T0 + QUARTER * (i + 1)) for i in range(40)]
    heart_page = [
        heart_point(f"h{i}", at=T0 + QUARTER * i, beatsPerMinute=60 + i) for i in range(8)
    ]
    await store(pg_sessions, "steps", *step_page)
    await store(pg_sessions, "heart-rate", *heart_page)
    for _ in range(20):
        await step_maintenance.refresh_step_hours(pg_sessions, budget=30)
        if await step_maintenance.fill_is_ready(pg_sessions):
            break
    before = await _hours(pg_sessions)
    assert before[0] and before[1] and before[2] == 0

    first = await _stored_in_one_transaction(pg_sessions, "steps", step_page)
    again = await _stored_in_one_transaction(pg_sessions, "steps", step_page)
    hearts = await _stored_in_one_transaction(pg_sessions, "heart-rate", heart_page)
    # No raw row is updated (so no raw trigger runs); the first sighting inserts, the next
    # ones update the narrow row in place (HOT: last_seen_at is in no index).
    assert first == {"raw_health_data": (0, 0, 0), "raw_health_data_seen": (40, 0, 0)}
    assert again == {"raw_health_data": (0, 0, 0), "raw_health_data_seen": (0, 40, 40)}
    assert hearts == {"raw_health_data": (0, 0, 0), "raw_health_data_seen": (8, 0, 0)}
    assert await _hours(pg_sessions) == before

    # Folding a sighting onto a step row moves last_seen_at alone: no hour is dirtied.
    async with pg_sessions() as session, session.begin():
        ids = list((await session.scalars(select(RawHealthDataSeen.raw_id))).all())
        result = await session.execute(fold_sightings(RawHealthData.id.in_(ids)))
        assert result.rowcount == 48
    assert await _hours(pg_sessions) == before

    # A real correction still bumps its hour once, and keeps its last sighting in the version.
    corrected = dict(step_page[0], steps=dict(step_page[0]["steps"], count=8192))
    await store(pg_sessions, "steps", corrected)
    step_hours, heart_hours, pending = await _hours(pg_sessions)
    assert {b: step_hours[b] - before[0][b] for b in before[0]} == {
        b: int(b == T0) for b in before[0]
    }
    assert heart_hours == before[1] and pending == 0


async def test_concurrent_writers_of_one_page_keep_the_latest_sighting(pg_sessions):
    records = [heart(60 + i, at=T0 + i * timedelta(minutes=1)) for i in range(30)]
    await store_page(pg_sessions, HEART, *records)
    started = _now()
    # Both lock the same rows in key order: one waits for the other, neither deadlocks.
    await asyncio.gather(*(store_page(pg_sessions, HEART, *records) for _ in range(4)))
    async with pg_sessions() as session:
        sightings = list((await session.scalars(select(RawHealthDataSeen.last_seen_at))).all())
        own = list((await session.scalars(select(RawHealthData.last_seen_at))).all())
    assert len(sightings) == 30 and all(as_utc(seen) >= started for seen in sightings)
    assert all(as_utc(value) < started for value in own)


async def test_a_page_holding_unchanged_rows_makes_marking_skip_them(pg_sessions):
    # Steps: their packet fence is shared, so the marker never waits on the writer for it (a
    # heart-rate marker would: heart writers serialize on an exclusive fence).
    await store_page(pg_sessions, STEPS, step_record(4096, T0), step_record(4096, T0 + QUARTER))
    fetched_since = _now()
    window = (T0, T0 + timedelta(hours=1))
    async with pg_sessions() as writer, writer.begin():
        # An open page returns the first record unchanged: it holds that row's lock and has
        # written its sighting, not yet committed.
        await store_records(writer, STEPS, [step_record(4096, T0)])
        # The marker never waits for it: the held row is skipped, the other one marked.
        assert await asyncio.wait_for(mark(pg_sessions, STEPS, *window, fetched_since), 10) == 1
    # Committed: the sighting is visible, and a later check of the same fetch keeps the row.
    assert await mark(pg_sessions, STEPS, *window, fetched_since) == 0
    held, other = sorted(await raw_rows(pg_sessions, STEPS), key=lambda row: row.source_start_time)
    assert held.source_deleted_at is None and other.source_deleted_at is not None
    assert as_utc(held.last_seen_at) < fetched_since  # seen only through raw_health_data_seen


async def test_a_new_named_record_another_writer_commits_meanwhile_is_sighted(pg_sessions):
    """Two real connections. A record with a Google name takes no data-type lock: this page
    locks its rows while another writer's insert of the same record is uncommitted (so it finds
    no row), then its own insert waits for that writer and meets the committed row with the
    same payload. The page must still count as having returned it."""
    record = steps("race", 4096, T0, T0 + QUARTER)
    async with pg_sessions() as other, other.begin():
        await store_records(other, STEPS, [record])  # inserted, not committed
        fetched_since = _now()  # this page's complete fetch begins
        page = asyncio.ensure_future(store_page(pg_sessions, STEPS, record))
        await asyncio.sleep(1)
        assert not page.done()  # its insert waits for the other writer's row
    await asyncio.wait_for(page, 30)
    async with pg_sessions() as session:
        seen = as_utc(await session.scalar(select(last_seen(RawHealthData))))
    assert seen >= fetched_since
    assert await mark(pg_sessions, STEPS, T0, T0 + timedelta(hours=1), fetched_since) == 0


async def test_a_lock_held_on_a_returned_row_makes_its_page_wait(pg_sessions):
    record = heart(60, at=T0)
    await store_page(pg_sessions, HEART, record)
    async with pg_sessions() as holder, holder.begin():
        await holder.execute(select(RawHealthData.id).with_for_update())
        page = asyncio.ensure_future(store_page(pg_sessions, HEART, record))
        await asyncio.sleep(0.5)
        assert not page.done()  # an unchanged record still takes its row lock
    await asyncio.wait_for(page, 10)
    async with pg_sessions() as session:
        assert await session.scalar(select(last_seen(RawHealthData))) is not None


def _now():
    # The writer's clock (store_records stamps sightings with the application's time).
    return datetime.now(UTC)


def test_0051_gives_up_on_a_held_writer_lock_and_changes_nothing(
    database_url, alembic_config, monkeypatch
) -> None:
    command.upgrade(alembic_config, STEP_PROJECTION)
    # Safety net for the test only: without the migration's own lock_timeout the upgrade
    # would wait as long as the writer stays open; this turns that into a failure.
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
                STEP_PROJECTION
            )
            assert connection.scalar(text("SELECT to_regclass('raw_health_data_seen')")) is None
        monkeypatch.delenv("PGOPTIONS")
        command.upgrade(alembic_config, "head")
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
            assert connection.scalar(
                text("SELECT reloptions FROM pg_class WHERE relname = 'raw_health_data_seen'")
            ) == ["fillfactor=70"]
    finally:
        blocker.close()
        engine.dispose()


async def test_0051_downgrade_folds_the_sightings_back(database_url, alembic_config) -> None:
    command.upgrade(alembic_config, "head")
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    record = heart(60, at=T0) | {"name": "synthetic/heart-rate/folded"}
    try:
        await store_page(sessions, HEART, record)
        await store_page(sessions, HEART, record)
        async with sessions() as session:
            seen = as_utc(await session.scalar(select(RawHealthDataSeen.last_seen_at)))
            own = as_utc(await session.scalar(select(RawHealthData.last_seen_at)))
            view = as_utc(
                await session.scalar(text("SELECT last_seen_at FROM raw_health_data_history"))
            )
        assert own < seen == view
    finally:
        await engine.dispose()
    command.downgrade(alembic_config, STEP_PROJECTION)
    sync = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        with sync.connect() as connection:
            assert connection.scalar(text("SELECT to_regclass('raw_health_data_seen')")) is None
            assert (
                as_utc(connection.scalar(text("SELECT last_seen_at FROM raw_health_data"))) == seen
            )
            assert (
                as_utc(connection.scalar(text("SELECT last_seen_at FROM raw_health_data_history")))
                == seen
            )
    finally:
        sync.dispose()
    command.upgrade(alembic_config, "head")


async def test_the_summary_order_looks_up_sightings_of_rival_candidates_only(pg_sessions):
    kind = "daily-resting-heart-rate"
    days = [DAY - timedelta(days=offset) for offset in range(10)]
    alone = [summary(kind, f"d{day}", day=day, beatsPerMinute=60) for day in days]
    rival = summary(kind, "rival", day=days[0], beatsPerMinute=70)
    await store(pg_sessions, kind, *alone, rival)
    await store(pg_sessions, kind, *alone, rival)  # every candidate has a sighting
    window = daily_window(days[0], 10, ZoneInfo("UTC"))
    reads: dict = {}
    scans = text(
        "SELECT coalesce(sum(coalesce(seq_scan, 0) + coalesce(idx_scan, 0)), 0) "
        "FROM pg_stat_xact_user_tables WHERE relname = 'raw_health_data_seen'"
    )
    async with pg_sessions() as session, session.begin():
        before = await session.scalar(scans)  # counts of earlier, unreported transactions
        await reader.read_summaries(
            session, window, DashboardSources(metrics=("resting_bpm",)), reads
        )
        lookups = await session.scalar(scans) - before
    assert set(reads["FITBIT"].days) == set(days)
    # The one day with two candidates: two lookups, none for the nine single ones.
    assert lookups == 2


async def test_verify_names_a_lost_sighting_key(pg_sessions):
    """Verify joins the sightings to every supersession, so it checks their key as well: a
    record with two sighting rows would otherwise only show as a link counted twice."""
    await legacy(pg_sessions, HEART, heart(60, at=T0), T0)
    await legacy(pg_sessions, HEART, heart(80, at=T0, civil=True), T0)
    old, holder = sorted(
        await raw_rows(pg_sessions, HEART),
        key=lambda row: row.raw_json["heartRate"]["beatsPerMinute"],
    )
    source = source_fingerprint(old.raw_json["dataSource"])
    async with pg_sessions.begin() as session:
        session.add(
            RawHealthDataSupersession(
                old_raw_id=old.id,
                new_raw_id=holder.id,
                data_type=HEART.name,
                old_google_data_point_id=old.google_data_point_id,
                new_google_data_point_id=holder.google_data_point_id,
                old_fingerprint=source,
                new_fingerprint=source,
                reason="duplicate",
                same_reading=False,
                new_payload_hash=holder.payload_hash,
            )
        )
        session.add(RawHealthDataSeen(raw_id=old.id, last_seen_at=T0 + QUARTER))

    async def errors_after(statement: str) -> list[str]:
        async with pg_sessions.begin() as session:
            await session.execute(text(statement))
        async with pg_sessions() as session:
            return (await verify_archive(session))[4]

    lost = "constraint missing: raw_health_data_seen.pk_raw_health_data_seen"
    drop = "ALTER TABLE raw_health_data_seen DROP CONSTRAINT pk_raw_health_data_seen"
    double = "INSERT INTO raw_health_data_seen SELECT * FROM raw_health_data_seen"
    assert await errors_after("SELECT 1") == []
    assert await errors_after(drop) == [lost]
    assert await errors_after(double) == [lost]
