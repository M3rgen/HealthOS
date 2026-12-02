"""Every reader of a record's last sighting sees a sighting kept in raw_health_data_seen.

A record returned unchanged leaves its raw row as it was (tests/test_raw_seen.py); these tests
check that deletion marking, the history view, the daily summary order, dump imports and the
connection panel's latest write still see that it was returned. Synthetic records only.
"""

from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from derived_records import DAY, summary
from identity_records import HEART, T0, heart, mark, raw_rows, store
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.pg_backend import BACKEND

from app.core.timeutil import as_utc
from app.db.base import Base
from app.google_health.data_types import REGISTRY
from app.models.raw_seen import RawHealthDataSeen, last_seen
from app.models.raw_versions import RawHealthDataEvent, RawHealthDataVersion
from app.models.state import RawHealthData
from app.parsers.common import payload_hash
from app.services.archive.raw_history import record_history
from app.services.archive.raw_history_source import (
    newest_sighting,
    source_candidate,
    source_columns,
    source_query,
)
from app.services.archive.raw_history_types import Candidate
from app.services.archive.raw_history_writing import promote
from app.services.archive.storage import store_records
from app.services.interpretation import google_daily_readers as reader
from app.services.readers import DashboardSources, daily_window

MINUTE = timedelta(minutes=1)
RESTING = "daily-resting-heart-rate"


async def _sighting(sessions, raw_id):
    async with sessions() as session:
        return as_utc(
            await session.scalar(
                select(RawHealthDataSeen.last_seen_at).where(RawHealthDataSeen.raw_id == raw_id)
            )
        )


async def test_a_complete_fetch_marks_only_the_record_it_did_not_return(sessions, clock):
    await store(sessions, HEART, heart(60, at=T0), heart(61, at=T0 + MINUTE))
    clock.advance(hours=1)
    fetched_since = clock.now
    await store(sessions, HEART, heart(60, at=T0))  # the complete fetch returns one of them
    returned, gone = sorted(await raw_rows(sessions, HEART), key=lambda row: row.source_start_time)
    # The returned row was left as it was: only its sighting says it was returned.
    assert as_utc(returned.last_seen_at) < fetched_since
    assert await _sighting(sessions, returned.id) == fetched_since
    assert await mark(sessions, HEART, T0, T0 + timedelta(hours=1), fetched_since) == 1
    returned, gone = sorted(await raw_rows(sessions, HEART), key=lambda row: row.source_start_time)
    assert returned.source_deleted_at is None
    assert gone.source_deleted_at is not None


async def test_a_marked_record_that_returns_unchanged_is_rewritten_and_revived(sessions, clock):
    await store(sessions, HEART, heart(60))
    clock.advance(hours=1)
    assert await mark(sessions, HEART, T0, T0 + timedelta(hours=1), clock.now) == 1
    clock.advance(hours=1)
    await store(sessions, HEART, heart(60))
    [row] = await raw_rows(sessions, HEART)
    # A cleared mark is a change: the row itself carries the sighting, and the event its time.
    assert row.source_deleted_at is None and as_utc(row.last_seen_at) == clock.now
    async with sessions() as session:
        events = (
            await session.execute(
                select(RawHealthDataEvent.event, RawHealthDataEvent.occurred_at).order_by(
                    RawHealthDataEvent.id
                )
            )
        ).all()
    assert [event for event, _ in events] == ["source-deleted", "source-returned"]
    assert as_utc(events[-1].occurred_at) == clock.now


async def test_the_history_view_shows_the_later_sighting(sessions, clock):
    record = heart(60) | {"name": "synthetic/heart-rate/view"}
    await store(sessions, HEART, record)
    clock.advance(hours=1)
    await store(sessions, HEART, record)
    async with sessions() as session:
        [history] = await record_history(session, HEART.name, google_id=record["name"])
        own = as_utc(await session.scalar(select(RawHealthData.first_seen_at)))
    [current] = history["versions"]
    assert own == clock.now - timedelta(hours=1)
    assert current["last_seen_at"] == clock.now.isoformat()


async def test_the_daily_summary_returned_last_wins_through_its_sighting(sessions, clock):
    window = daily_window(DAY, 1, ZoneInfo("UTC"))
    sources = DashboardSources(metrics=("resting_bpm",))
    first, second = (
        summary(RESTING, "a", beatsPerMinute=60),
        summary(RESTING, "b", beatsPerMinute=70),
    )

    async def resting() -> float | None:
        reads = {}
        async with sessions() as session:
            await reader.read_summaries(session, window, sources, reads)
        return reads["FITBIT"].days[DAY]["resting_bpm"].value

    await store(sessions, REGISTRY[RESTING], first)
    clock.advance(minutes=1)
    await store(sessions, REGISTRY[RESTING], second)
    assert await resting() == 70
    clock.advance(minutes=1)
    await store(sessions, REGISTRY[RESTING], first)  # returned again, unchanged
    assert await resting() == 60


async def test_a_dump_with_sightings_reads_the_later_value(tmp_path, clock):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dump.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        record = heart(60) | {"name": "synthetic/heart-rate/dump"}
        await store(sessions, HEART, record)
        clock.advance(hours=1)
        await store(sessions, HEART, record)
        columns = await source_columns(engine)
        assert set(columns) == {"raw_health_data", "raw_health_data_versions"}
        async with engine.connect() as connection:
            rows = (
                await connection.execute(
                    source_query("raw_health_data", columns["raw_health_data"])
                )
            ).all()
        [candidate] = [source_candidate(row) for row in rows]
        assert candidate.last_seen_at == clock.now
        assert await newest_sighting(engine) == clock.now
    finally:
        await engine.dispose()


async def test_an_import_promotion_keeps_the_later_sighting_in_the_version(sessions, clock):
    record = heart(60) | {"name": "synthetic/heart-rate/promoted"}
    await store(sessions, HEART, record)
    clock.advance(hours=1)
    await store(sessions, HEART, record)
    seen = clock.now
    newer = heart(65) | {"name": record["name"]}
    candidate = Candidate(
        HEART.name,
        record["name"],
        "",
        payload_hash(newer),
        T0,
        None,
        None,
        seen + MINUTE,
        seen + MINUTE,
        None,
        value=newer,
    )
    [row] = await raw_rows(sessions, HEART)
    async with sessions.begin() as session:
        await promote(session, row.id, candidate)
    async with sessions() as session:
        version = await session.scalar(select(RawHealthDataVersion))
        current = await session.scalar(select(last_seen(RawHealthData)))
    assert version is not None and as_utc(version.last_seen_at) == seen
    assert as_utc(current) == seen + MINUTE


async def test_store_records_sights_every_row_it_returns_once(sessions, clock):
    records = [heart(60 + index, at=T0 + index * MINUTE) for index in range(3)]
    async with sessions.begin() as session:
        await store_records(session, HEART, records)
    clock.advance(hours=1)
    async with sessions.begin() as session:
        stats = await store_records(session, HEART, [*records[:2], heart(99, at=T0 + 2 * MINUTE)])
    assert (stats.unchanged, stats.updated) == (2, 1)
    async with sessions() as session:
        sighted = set((await session.scalars(select(RawHealthDataSeen.raw_id))).all())
        rows = {row.id: row for row in (await session.scalars(select(RawHealthData))).all()}
    # The changed row was rewritten with the sighting; only the two unchanged ones have rows.
    assert len(sighted) == 2
    [changed] = [row for raw_id, row in rows.items() if raw_id not in sighted]
    assert as_utc(changed.last_seen_at) == clock.now


async def test_a_new_record_another_writer_inserted_meanwhile_is_sighted(
    sessions, clock, monkeypatch
):
    """A record with a Google name (no identity group, so no data-type lock) that another
    writer inserted after this page locked its rows: this page finds no row for it, its
    insert meets the other writer's committed row and changes nothing. It must still count
    as returned by this page (PostgreSQL: tests/integration/test_pg_raw_seen.py)."""
    from app.services.archive import storage

    record = heart(60) | {"name": "synthetic/heart-rate/race"}
    await store(sessions, HEART, record)  # the other writer
    clock.advance(minutes=1)
    fetched_since = clock.now  # this page's complete fetch begins after it
    clock.advance(minutes=1)
    original, calls = storage._lock_rows, []

    async def before_the_other_commit(session, spec, google_ids, resolution):
        found = await original(session, spec, google_ids, resolution)
        calls.append(record["name"] in found)
        if len(calls) == 1:
            # What SELECT ... FOR UPDATE returns while the other insert is uncommitted.
            found.pop(record["name"], None)
        return found

    monkeypatch.setattr(storage, "_lock_rows", before_the_other_commit)
    # The key comes back neither inserted nor rewritten: the page is resolved again, and the
    # retry finds the row. SQLite makes one attempt, so there the page is refused whole (the
    # fetch is incomplete and marks nothing) and the next fetch sights the record.
    if BACKEND == "postgres":
        await store(sessions, HEART, record)
        assert calls == [True, True]
    else:
        with pytest.raises(RuntimeError, match="concurrent writer"):
            await store(sessions, HEART, record)
        assert calls == [True]
        await store(sessions, HEART, record)
    async with sessions() as session:
        seen = as_utc(await session.scalar(select(last_seen(RawHealthData))))
    assert seen >= fetched_since
    assert await mark(sessions, HEART, T0, T0 + timedelta(hours=1), fetched_since) == 0


async def test_a_text_only_change_keeps_the_last_sighting_in_its_version(sessions, clock):
    """SQLite keeps the arrival key order: the same payload (same hash) with its keys reordered
    is a new stored text, so the row is rewritten and the version trigger keeps the old text.
    That version carries the replaced text's last sighting, as for a new payload."""
    record = heart(60) | {"name": "synthetic/heart-rate/reorder"}
    await store(sessions, HEART, record)
    clock.advance(hours=1)
    await store(sessions, HEART, record)  # unchanged: a sighting
    sighted = clock.now
    clock.advance(hours=1)
    await store(sessions, HEART, dict(reversed(list(record.items()))))
    async with sessions() as session:
        versions = (await session.scalars(select(RawHealthDataVersion))).all()
        row = await session.scalar(select(RawHealthData))
        effective = as_utc(await session.scalar(select(last_seen(RawHealthData))))
    if BACKEND == "postgres":
        # jsonb keeps no key order: the same text, so nothing to rewrite or keep.
        assert versions == [] and effective == clock.now
        return
    assert len(versions) == 1 and as_utc(versions[0].last_seen_at) == sighted
    assert row is not None and as_utc(row.last_seen_at) == clock.now
