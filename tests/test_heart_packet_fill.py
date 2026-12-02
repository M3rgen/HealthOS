"""The heart packet fill, repair and packet read against a synthetic SQLite archive.

The writer fence (a PostgreSQL advisory lock under READ COMMITTED) and the planner settings
exist on PostgreSQL only; here the fence is granted, as when no writer holds it, so the
fill's ordering, batching, cursor and readiness logic run against real tables. PostgreSQL's
own fill, triggers and concurrent writers are in tests/integration/test_pg_heart_fill.py.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from derived_records import point
from sqlalchemy import select, update
from support import sqlite_operations
from support.utc_aware_sqlite import aware_sessions as aware_sessions

from app.google_health.data_types import REGISTRY
from app.models.health import HeartRate
from app.models.heart_projection import HeartHour, HeartProjectionState
from app.services.archive.storage import store_records
from app.services.readers import heart_fill, heart_maintenance, heart_projection
from app.services.readers.dashboard_sources import DashboardSources

BASE = datetime(2026, 3, 2, 8, tzinfo=UTC)
FENCE = "app.services.readers.heart_maintenance.fence"


def beat(name, at, bpm, source=None):
    payload = {"sampleTime": {"physicalTime": at.isoformat()}, "beatsPerMinute": bpm}
    return point("heart-rate", name, payload, source or {"platform": "FITBIT"})


@pytest.fixture
def sessions(aware_sessions, monkeypatch):
    """Grant the writer fence, as PostgreSQL does while no writer holds it."""
    monkeypatch.setitem(sqlite_operations.OPERATIONS, FENCE, sqlite_operations.granted)
    return aware_sessions


def hold_fence(monkeypatch):
    monkeypatch.setitem(sqlite_operations.OPERATIONS, FENCE, sqlite_operations.denied)


async def archive(sessions):
    """Four populated hours: two samples, one, an unreadable value, a quarantined sample."""
    async with sessions() as session, session.begin():
        await store_records(
            session,
            REGISTRY["heart-rate"],
            [
                beat("a", BASE + timedelta(minutes=5), 61),
                beat("b", BASE + timedelta(minutes=40), 72.5, {"platform": "HEALTH_KIT"}),
                beat("c", BASE + timedelta(hours=2, minutes=1), 80, {"device": "opaque"}),
                beat("d", BASE + timedelta(hours=3), -5),
                beat("e", BASE + timedelta(hours=5), 90),
            ],
        )
    async with sessions.begin() as session:
        await session.execute(
            update(HeartRate)
            .where(HeartRate.google_data_point_id == "synthetic/heart-rate/e")
            .values(is_quarantined=True)
        )


POPULATED = [BASE + timedelta(hours=hours) for hours in (0, 2, 3, 5)]


async def hours(sessions):
    async with sessions() as session:
        return {row.bucket: row for row in await session.scalars(select(HeartHour))}


async def state(sessions):
    async with sessions() as session:
        return await session.get(HeartProjectionState, 1)


async def test_fill_writes_the_per_hour_builders_packets_and_becomes_ready(sessions):
    await archive(sessions)
    assert not await heart_maintenance.fill_is_ready(sessions)
    progress = heart_fill.FillProgress()
    written = await heart_maintenance.backfill_heart_hours(sessions, progress=progress)
    assert written == progress.packets == progress.hours == 4
    assert await heart_maintenance.fill_is_ready(sessions)
    rows = await hours(sessions)
    assert sorted(rows) == POPULATED
    first = rows[BASE]
    assert [entry[3] for entry in first.samples] == [(61.0).hex(), (72.5).hex()]
    assert [entry[4] for entry in first.samples] == ["FITBIT", "HEALTH_KIT"]
    assert [entry[4] for entry in rows[POPULATED[1]].samples] == [None]  # no platform
    # The unreadable value and the quarantined sample leave their hours' packets empty.
    assert rows[POPULATED[2]].samples == rows[POPULATED[3]].samples == []
    for bucket, row in rows.items():
        assert row.digest == heart_projection.digest(row.samples)
        assert row.method == heart_projection.METHOD
        assert row.built_revision == row.revision == 1
        async with sessions() as session:
            assert await heart_maintenance._pack(session, bucket) == row.samples
    # A ready horizon fills nothing more.
    assert await heart_maintenance.backfill_heart_hours(sessions) == 0


async def test_an_empty_archive_is_ready_without_packets(sessions):
    assert await heart_maintenance.backfill_heart_hours(sessions) == 0
    found = await state(sessions)
    assert found.ready and found.next_hour is None and found.stop is None
    assert await hours(sessions) == {}


async def test_a_held_fence_starts_nothing(sessions, monkeypatch):
    await archive(sessions)
    hold_fence(monkeypatch)
    assert await heart_maintenance.backfill_heart_hours(sessions) == 0
    assert await state(sessions) is None


async def test_limit_must_be_positive(sessions):
    with pytest.raises(ValueError, match="en az 1"):
        await heart_maintenance.backfill_heart_hours(sessions, limit=0)


async def test_a_limited_fill_resumes_at_the_first_hour_not_written(sessions):
    await archive(sessions)
    assert await heart_maintenance.backfill_heart_hours(sessions, limit=1) == 1
    paused = await state(sessions)
    assert not paused.ready and paused.next_hour == POPULATED[1]
    assert paused.stop == BASE + timedelta(hours=6)
    assert set(await hours(sessions)) == {BASE}
    assert await heart_maintenance.backfill_heart_hours(sessions, limit=2) == 2
    assert (await state(sessions)).next_hour == POPULATED[3]
    assert await heart_maintenance.backfill_heart_hours(sessions) == 1
    assert (await state(sessions)).ready


async def test_a_set_halt_stops_before_the_first_hour(sessions):
    await archive(sessions)
    halt = asyncio.Event()
    halt.set()
    assert await heart_maintenance.backfill_heart_hours(sessions, halt=halt) == 0
    paused = await state(sessions)
    assert not paused.ready and paused.next_hour == BASE
    assert await hours(sessions) == {}


async def test_small_flushes_commit_the_cursor_hour_by_hour(sessions, monkeypatch):
    await archive(sessions)
    monkeypatch.setattr(heart_maintenance, "FLUSH_HOURS", 1)
    commits = []
    original = heart_maintenance._Fill.commit

    async def observed(self, batch, cursor):
        commits.append(([bucket for bucket, _ in batch], cursor))
        return await original(self, batch, cursor)

    monkeypatch.setattr(heart_maintenance._Fill, "commit", observed)
    assert await heart_maintenance.backfill_heart_hours(sessions) == 4
    assert commits == [
        *(([bucket], bucket + timedelta(hours=1)) for bucket in POPULATED),
        ([], BASE + timedelta(hours=6)),
    ]
    assert (await state(sessions)).ready


async def test_a_cursor_moved_by_another_builder_stops_the_fill(sessions, monkeypatch):
    await archive(sessions)
    monkeypatch.setattr(heart_maintenance, "FLUSH_SAMPLES", 1)
    original = heart_fill.revisions

    async def moved(session, start, stop):
        found = await original(session, start, stop)
        async with sessions.begin() as other:  # another builder advanced the cursor
            await other.execute(update(HeartProjectionState).values(next_hour=POPULATED[1]))
        return found

    monkeypatch.setattr(heart_fill, "revisions", moved)
    assert await heart_maintenance.backfill_heart_hours(sessions) == 0
    assert await hours(sessions) == {}


async def test_a_fence_held_through_every_try_stops_the_commit(sessions, monkeypatch):
    await archive(sessions)
    assert await heart_maintenance._start(sessions)  # horizon captured while the fence was free
    hold_fence(monkeypatch)
    monkeypatch.setattr(heart_maintenance, "FENCE_TRIES", 2)
    monkeypatch.setattr(heart_maintenance, "FENCE_WAIT", 0)
    fill = heart_maintenance._Fill(sessions, {}, BASE, heart_fill.FillProgress())
    assert not await fill.commit([(BASE, [])], BASE + timedelta(hours=1))
    assert fill.progress.packets == 0 and fill.expected == BASE
    assert await hours(sessions) == {}


async def test_an_hour_registered_before_the_snapshot_keeps_its_revision(sessions):
    await archive(sessions)
    async with sessions.begin() as session:  # a writer bumped the first hour before the fill
        session.add(HeartHour(bucket=BASE, revision=4, built_revision=0))
    await heart_maintenance.backfill_heart_hours(sessions)
    row = (await hours(sessions))[BASE]
    assert row.revision == row.built_revision == 4 and len(row.samples) == 2


async def test_an_hour_registered_after_the_snapshot_stays_dirty(sessions, monkeypatch):
    await archive(sessions)
    original = heart_fill.revisions

    async def late(session, start, stop):
        found = await original(session, start, stop)
        async with sessions.begin() as writer:  # registered after the reader's snapshot
            writer.add(HeartHour(bucket=BASE, revision=1, built_revision=0))
        return found

    monkeypatch.setattr(heart_fill, "revisions", late)
    await heart_maintenance.backfill_heart_hours(sessions)
    row = (await hours(sessions))[BASE]
    assert row.revision == 1 and row.built_revision == 0
    assert heart_projection.unpack(row, BASE, BASE + heart_projection.HOUR) is None


async def test_repair_rebuilds_only_dirty_hours_newest_first(sessions):
    await archive(sessions)
    await heart_maintenance.backfill_heart_hours(sessions)
    later = POPULATED[1]
    async with sessions.begin() as session:
        await session.execute(
            update(HeartHour).where(HeartHour.bucket.in_([BASE, later])).values(revision=2)
        )
    assert await heart_maintenance.refresh_heart_hours(sessions, limit=1) == 1
    rows = await hours(sessions)
    assert rows[later].built_revision == 2 and rows[BASE].built_revision == 1
    assert await heart_maintenance.refresh_heart_hours(sessions) == 1
    rebuilt = (await hours(sessions))[BASE]
    assert rebuilt.built_revision == 2 and len(rebuilt.samples) == 2
    assert await heart_maintenance.refresh_heart_hours(sessions) == 0


async def test_repair_skips_an_hour_that_validated_meanwhile(sessions, monkeypatch):
    await archive(sessions)
    await heart_maintenance.backfill_heart_hours(sessions)
    async with sessions.begin() as session:
        await session.execute(update(HeartHour).where(HeartHour.bucket == BASE).values(digest=None))
    original = heart_maintenance.fence

    async def repaired_meanwhile(session):
        # Another builder repaired the hour after the listing; the fenced re-read sees it.
        row = await session.get(HeartHour, BASE)
        row.digest = heart_projection.digest(row.samples)
        await session.flush()
        return await original(session)

    monkeypatch.setattr(heart_maintenance, "fence", repaired_meanwhile)
    monkeypatch.setattr(heart_maintenance, "_build", pytest.fail)
    assert await heart_maintenance.refresh_heart_hours(sessions) == 0


async def test_repair_rebuilds_an_hour_of_an_older_method(sessions):
    await archive(sessions)
    await heart_maintenance.backfill_heart_hours(sessions)
    async with sessions.begin() as session:
        await session.execute(
            update(HeartHour).where(HeartHour.bucket == BASE).values(method="older/0")
        )
    assert await heart_maintenance.refresh_heart_hours(sessions) == 1
    assert (await hours(sessions))[BASE].method == heart_projection.METHOD


async def test_repair_waits_for_the_fill_and_validates_its_limit(sessions):
    await archive(sessions)
    assert await heart_maintenance.refresh_heart_hours(sessions) == 0
    for limit in (0, 169):
        with pytest.raises(ValueError, match="1–168"):
            await heart_maintenance.refresh_heart_hours(sessions, limit=limit)


async def test_repair_stops_while_a_writer_holds_the_fence(sessions, monkeypatch):
    await archive(sessions)
    await heart_maintenance.backfill_heart_hours(sessions)
    async with sessions.begin() as session:
        await session.execute(update(HeartHour).values(revision=3))
    hold_fence(monkeypatch)
    assert await heart_maintenance.refresh_heart_hours(sessions) == 0
    assert all(row.built_revision == 1 for row in (await hours(sessions)).values())


async def test_a_failing_hour_is_logged_and_the_rest_repaired(sessions, monkeypatch, caplog):
    await archive(sessions)
    await heart_maintenance.backfill_heart_hours(sessions)
    async with sessions.begin() as session:
        await session.execute(update(HeartHour).values(revision=3))
    original = heart_maintenance._pack

    async def broken(session, bucket):
        if bucket == BASE:
            raise RuntimeError("synthetic failure")
        return await original(session, bucket)

    monkeypatch.setattr(heart_maintenance, "_pack", broken)
    assert await heart_maintenance.refresh_heart_hours(sessions) == 3
    rows = await hours(sessions)
    assert rows[BASE].built_revision == 1  # rolled back: still dirty
    assert all(rows[bucket].built_revision == 3 for bucket in POPULATED[1:])
    assert "Heart hour refresh failed: RuntimeError" in caplog.text
    assert "synthetic failure" not in caplog.text


def test_the_last_hour_of_year_9999_ends_at_the_largest_datetime():
    last = datetime(9999, 12, 31, 23, tzinfo=UTC)
    assert heart_maintenance._after(last) == datetime.max.replace(tzinfo=UTC)
    assert heart_maintenance._after(BASE) == BASE + timedelta(hours=1)


async def test_packets_serve_only_validated_hours_under_the_default_filter(sessions):
    await archive(sessions)
    read = heart_projection.packets.__wrapped__  # the read model, not the SQLite adapter
    default = heart_projection.default_filter(DashboardSources().normalized(HeartRate, "x"))
    stop = BASE + timedelta(hours=6)
    async with sessions() as session:
        assert await read(session, BASE, stop, default) is None  # not filled yet
    await heart_maintenance.backfill_heart_hours(sessions)
    async with sessions.begin() as session:
        await session.execute(
            update(HeartHour).where(HeartHour.bucket == POPULATED[1]).values(digest="0")
        )
    async with sessions() as session:
        found = await read(session, BASE + timedelta(minutes=30), stop, default)
        opaque = DashboardSources().normalized(HeartRate, "x")
        assert await read(session, BASE, stop, opaque) is None
    # Samples from the start on only; the tampered hour is left to the raw reader.
    assert list(found) == [BASE, POPULATED[2], POPULATED[3]]
    assert [(bpm, platform) for _, bpm, platform in found[BASE]] == [(72.5, "HEALTH_KIT")]
    assert found[POPULATED[3]] == []


def packet(*samples, bucket=BASE):
    row = HeartHour(bucket=bucket, revision=2, built_revision=2, method=heart_projection.METHOD)
    row.samples = [list(entry) for entry in samples]
    row.digest = heart_projection.digest(row.samples)
    return row


def entry(raw_time=BASE, moment=BASE, bpm=60.0, raw_id="r1"):
    return [raw_id, raw_time.isoformat(), moment.isoformat(), bpm.hex(), "FITBIT"]


def test_sample_keeps_a_platform_only_from_a_source_object():
    record = {"dataSource": "opaque", **point("heart-rate", "x", {})}
    record["dataSource"] = "opaque"
    record["heartRate"] = {"sampleTime": {"physicalTime": BASE.isoformat()}, "bpm": 0}
    assert heart_fill.sample("r1", BASE, record) == [
        "r1",
        BASE.isoformat(),
        BASE.isoformat(),
        (0.0).hex(),
        None,
    ]
    record["heartRate"]["bpm"] = "-1"
    assert heart_fill.sample("r1", BASE, record) is None


def test_unpack_returns_samples_inside_the_window_by_raw_time():
    later = BASE + timedelta(minutes=30)
    row = packet(entry(), entry(raw_time=later, moment=BASE, bpm=70.0, raw_id="r2"))
    assert heart_projection.unpack(row, later, later + timedelta(hours=1)) == [
        (BASE, 70.0, "FITBIT")
    ]
    assert len(heart_projection.unpack(row, BASE, BASE + timedelta(hours=1))) == 2


@pytest.mark.parametrize(
    "broken",
    [
        entry(raw_id=7),
        entry(raw_time=BASE.replace(tzinfo=None)),
        entry(moment=BASE.replace(tzinfo=None)),
        entry(raw_time=BASE + timedelta(hours=1)),  # another hour's sample
        entry(bpm=float("inf")),
        entry(bpm=-1.0),
        ["r1", "not a time", BASE.isoformat(), "0x0p+0", None],
        ["r1", BASE.isoformat()],  # too short to unpack
    ],
)
def test_unpack_rejects_a_packet_holding_an_invalid_entry(broken):
    assert heart_projection.unpack(packet(entry(), broken), BASE, BASE + timedelta(hours=1)) is None


def test_unpack_rejects_stale_foreign_or_tampered_packets():
    stop = BASE + timedelta(hours=1)
    assert heart_projection.unpack(packet(entry()), BASE, stop) is not None
    stale = packet(entry())
    stale.revision = 3
    foreign = packet(entry())
    foreign.method = "older/0"
    tampered = packet(entry())
    tampered.digest = "0" * 64
    missing = packet()
    missing.samples = None
    for row in (stale, foreign, tampered, missing):
        assert heart_projection.unpack(row, BASE, stop) is None
