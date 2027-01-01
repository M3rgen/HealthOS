"""Step hour packets against real migrations and archive writers.

Every archive here is generated: quarter-hour intervals whose lengths are powers of two
quarters and whose counts are multiples of 4096, so every hourly share and every sum is an
exact binary number and the comparison with the raw reader cannot depend on summation order
(the raw reader's own order is the planner's). No value comes from a recorded measurement.
"""

import asyncio
import json
import random
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from derived_records import BAND, PHONE, T0, raw_mutation, snapshot, steps, store
from sqlalchemy import event, func, select, text, update
from test_heart_corrections import heart

from app.core.config import Settings
from app.core.providers import GOOGLE
from app.models.health import Steps
from app.models.identity_tables import RawHealthDataSupersession
from app.models.state import RawHealthData
from app.models.step_projection import StepHour, StepPending, StepProjectionState
from app.services.dashboard_views.active_readers import CORE, ArchiveSelection
from app.services.dashboard_views.dashboard import dashboard_data
from app.services.dashboard_views.selected_read import SelectedReadRequest, selected_days
from app.services.identities import Policy
from app.services.interpretation import google_daily_readers as reader
from app.services.interpretation import google_step_packets
from app.services.providers import active_archives
from app.services.readers import (
    CalendarRead,
    DashboardSources,
    daily_window,
    digest,
    step_maintenance,
    step_packets,
)
from app.services.readers.dashboard_queries import DashboardQuery

pytestmark = pytest.mark.integration
HOUR = timedelta(hours=1)
QUARTER = timedelta(minutes=15)
# Quarter hours: dyadic shares of every count. 256 (64 h) is longer than a day but packed;
# 4096 (about 43 days) is longer than PACKED_SPAN and never packed.
SPANS = (1, 2, 4, 8, 16, 32, 64, 128, 256)
UNPACKED = 4096
ZONES = ("UTC", "Europe/Brussels", "America/New_York", "Asia/Kolkata")
# DST changes in the synthetic archive's range, and an ordinary day.
DAYS = (date(2026, 10, 25), date(2026, 11, 1), date(2026, 3, 29), T0.date())
STEP_TABLES = {"google_step_hours", "google_step_pending", "google_step_projection_state"}


def exact(rng, name, around, quarters=None, source=None):
    quarters = quarters or rng.choice(SPANS)
    start = around + QUARTER * rng.randrange(-4 * 96, 4 * 96)
    count = -1 if rng.random() < 0.05 else 4096 * rng.randrange(0, 6)  # rejected, zero, counts
    return steps(
        name, count, start, start + QUARTER * quarters, source or rng.choice((BAND, PHONE))
    )


async def fill(sessions):
    for _ in range(100):
        await step_maintenance.refresh_step_hours(sessions, budget=30)
        if await step_maintenance.fill_is_ready(sessions):
            break
    else:
        raise AssertionError("the fill did not complete")
    await step_maintenance.refresh_step_hours(sessions)  # hours dirtied while filling


async def revisions(sessions):
    async with sessions() as session:
        pending = await session.scalar(select(func.count()).select_from(StepPending))
        hours = dict((await session.execute(select(StepHour.bucket, StepHour.revision))).all())
        return hours, pending


async def daily(sessions, end, days, zone, *, packed, deleted=False):
    """read_steps' result, from packets (None when they refuse) or from raw data."""
    window = daily_window(end, days, ZoneInfo(zone))
    calendar = CalendarRead(end, ZoneInfo(zone), DashboardSources(deleted))
    found: dict = {}
    async with sessions() as session:
        if packed:
            if not await google_step_packets.packed_steps(session, window, found, calendar):
                return None
        else:
            await reader.read_steps(session, window, found, calendar=calendar)
    # repr: also -0.0 against 0.0, and each source's day order.
    return repr(
        {
            source: (list(read.days.items()), read.step_hours)
            for source, read in sorted(found.items())
        }
    )


async def equal(sessions, end, days, zone, *, served=True):
    raw = await daily(sessions, end, days, zone, packed=False)
    packed = await daily(sessions, end, days, zone, packed=True)
    if served:
        assert packed is not None, (end, days, zone)
    assert packed is None or packed == raw, (end, days, zone)
    return packed is not None


async def test_schema_triggers_are_always_enabled(pg_sessions):
    from app.models.step_invalidation import GUARDS

    async with pg_sessions() as session:
        found = dict(
            (
                await session.execute(
                    # tgenabled is a "char", which asyncpg returns as bytes.
                    text("SELECT tgname, tgenabled::text FROM pg_trigger WHERE NOT tgisinternal")
                )
            ).all()
        )
        tables = set(
            await session.scalars(
                text("SELECT tablename FROM pg_tables WHERE tablename LIKE 'google_step_%'")
            )
        )
    assert {name: found.get(name) for name in GUARDS.pg} == dict.fromkeys(GUARDS.pg, "A")
    assert tables == STEP_TABLES


@pytest.mark.parametrize(
    "operation",
    [
        "insert",
        "move",
        "delete",
        "revive",
        "supersession",
        "device",
        "payload",
        "quarantine",
        "end",
    ],
)
async def test_every_write_path_dirties_its_hours_in_the_writing_transaction(
    pg_sessions, operation
):
    mutation = await raw_mutation(pg_sessions, "steps", operation)
    await fill(pg_sessions)
    before, _ = await revisions(pg_sessions)
    async with pg_sessions() as session:
        await session.execute(mutation)
        during = dict((await session.execute(select(StepHour.bucket, StepHour.revision))).all())
        assert during != before
        await session.rollback()
    assert await revisions(pg_sessions) == (before, 0)
    async with pg_sessions.begin() as session:
        await session.execute(mutation)
    after, pending = await revisions(pg_sessions)
    assert after != before and pending == 0


@pytest.mark.parametrize("operation", ["unchanged", "zone"])
async def test_refetch_bookkeeping_never_dirties_an_hour(pg_sessions, operation):
    # last_seen_at (with updated_at) changes on every sync; the source time zone is not read.
    mutation = await raw_mutation(pg_sessions, "steps", operation)
    await fill(pg_sessions)
    before = await revisions(pg_sessions)
    async with pg_sessions.begin() as session:
        await session.execute(mutation)
    assert await revisions(pg_sessions) == before


async def test_a_page_bumps_each_hour_once_refetches_and_other_types_touch_nothing(pg_sessions):
    rows = [
        steps(f"p{i}", 4096, T0 + QUARTER * (i % 8), T0 + QUARTER * (i % 8 + 1)) for i in range(40)
    ]
    await store(pg_sessions, "steps", *rows)
    await fill(pg_sessions)
    before, _ = await revisions(pg_sessions)
    corrected = [dict(row, steps=dict(row["steps"], count=8192)) for row in rows]
    await store(pg_sessions, "steps", *corrected)
    after, pending = await revisions(pg_sessions)
    # 40 rows over two hours, plus their normalized rows: one bump per hour, nothing left.
    assert {bucket: after[bucket] - before[bucket] for bucket in before} == {T0: 1, T0 + HOUR: 1}
    assert pending == 0
    await store(pg_sessions, "steps", *corrected)  # an unchanged refetch: last_seen_at only
    await store(pg_sessions, "heart-rate", heart(beatsPerMinute=70))
    assert await revisions(pg_sessions) == (after, 0)


async def test_long_rows_dirty_every_hour_they_touch_and_unpacked_rows_none(pg_sessions):
    start = T0 + 3 * QUARTER
    await store(pg_sessions, "steps", steps("long", 4096, start, start + 256 * QUARTER))
    hours, _ = await revisions(pg_sessions)
    # 64 hours from a quarter past: 65 UTC hours touched, each once.
    assert sorted(hours) == [T0 + HOUR * i for i in range(65)]
    assert set(hours.values()) == {1}
    await store(pg_sessions, "steps", steps("unpacked", 4096, start, start + UNPACKED * QUARTER))
    assert (await revisions(pg_sessions))[0] == hours  # read from raw, never packed
    await fill(pg_sessions)
    async with pg_sessions() as session:
        packet = await session.get(StepHour, T0 + 40 * HOUR)
        assert [entry[1] for entry in packet.samples] == ["synthetic/steps/long"]
    # A window the unpacked row reaches refuses the packets; the raw reader counts it.
    assert not await equal(pg_sessions, T0.date() + timedelta(days=2), 1, "UTC", served=False)


async def test_a_rolled_back_savepoint_takes_its_bump_and_dedupe_with_it(pg_sessions):
    await store(
        pg_sessions,
        "steps",
        steps("a", 4096, T0, T0 + QUARTER),
        steps("b", 4096, T0 + 2 * QUARTER, T0 + 3 * QUARTER),
    )
    await fill(pg_sessions)
    before, _ = await revisions(pg_sessions)
    quarantine = update(RawHealthData).values(is_quarantined=True)
    async with pg_sessions.begin() as session:
        nested = await session.begin_nested()
        await session.execute(quarantine.where(RawHealthData.google_data_point_id.like("%/a")))
        assert (await session.get(StepHour, T0, populate_existing=True)).revision == before[T0] + 1
        await nested.rollback()
        assert (await session.get(StepHour, T0, populate_existing=True)).revision == before[T0]
        await session.execute(quarantine.where(RawHealthData.google_data_point_id.like("%/b")))
    assert await revisions(pg_sessions) == ({T0: before[T0] + 1}, 0)
    await step_maintenance.refresh_step_hours(pg_sessions)
    assert await equal(pg_sessions, T0.date(), 1, "UTC")


async def test_fill_runs_newest_first_and_known_hours_serve_before_it_completes(pg_sessions):
    rng = random.Random(7)
    await store(
        pg_sessions, "steps", *(exact(rng, f"r{i}", T0 - timedelta(days=i % 12)) for i in range(60))
    )
    async with pg_sessions() as session:
        before = await snapshot(session, STEP_TABLES)
    assert await daily(pg_sessions, T0.date(), 1, "UTC", packed=True) is None  # nothing filled
    await step_maintenance.refresh_step_hours(pg_sessions, budget=0)  # one chunk
    async with pg_sessions() as session:
        state = await session.get(StepProjectionState, 1)
        assert not state.ready and state.filled_from is not None
        filled_from = state.filled_from
    newest = (filled_from + timedelta(days=1)).date()
    assert await equal(pg_sessions, newest, 1, "UTC")  # inside the filled range: packets
    assert await daily(pg_sessions, T0.date() - timedelta(days=11), 1, "UTC", packed=True) is None
    await fill(pg_sessions)
    for offset in range(-14, 6):
        assert await equal(pg_sessions, T0.date() + timedelta(days=offset), 7, "Europe/Brussels")
    async with pg_sessions() as session:
        assert await snapshot(session, STEP_TABLES) == before  # the archive is untouched


@pytest.mark.parametrize(
    "glitch", [datetime(1970, 1, 1, tzinfo=UTC), datetime(9999, 12, 31, 22, tzinfo=UTC)]
)
async def test_an_outlier_neither_stretches_nor_breaks_the_fill(pg_sessions, glitch):
    await store(
        pg_sessions,
        "steps",
        steps("ordinary", 4096, T0, T0 + QUARTER),
        steps("glitch", 4096, glitch, glitch + QUARTER),
    )
    await step_maintenance.refresh_step_hours(pg_sessions, budget=30)
    assert await step_maintenance.fill_is_ready(pg_sessions)  # gaps are skipped, not read
    async with pg_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(StepHour)) == 2
    assert await equal(pg_sessions, T0.date(), 1, "UTC")
    if glitch.year == 1970:  # the last civil day has no following midnight to end a window
        assert await equal(pg_sessions, glitch.date(), 1, "UTC")


async def archive(sessions, rng):
    centres = [T0 - timedelta(days=rng.randrange(-10, 60)) for _ in range(rng.randrange(2, 6))]
    records = [exact(rng, f"g{i}", rng.choice(centres)) for i in range(rng.randrange(40, 120))]
    records += [exact(rng, "unpacked", rng.choice(centres), UNPACKED)] if rng.random() < 0.3 else []
    await store(sessions, "steps", *records)
    return [record["name"] for record in records]


async def mutate(sessions, rng, names):
    """Quarantine (raw or normalized), delete, revive, supersede, and correct in place."""
    async with sessions.begin() as session:
        rows = {
            row.google_data_point_id: row
            for row in (
                await session.scalars(
                    select(RawHealthData).where(RawHealthData.data_type == "steps")
                )
            ).all()
        }
        for name in names:
            action, row = rng.randrange(12), rows[name]
            if action == 0:
                row.is_quarantined = not row.is_quarantined
            elif action == 1:
                row.source_deleted_at = None if row.source_deleted_at else T0
            elif action == 2:
                await session.execute(
                    update(Steps)
                    .where(Steps.google_data_point_id == name)
                    .values(is_quarantined=True)
                )
            elif action == 3:
                holder = rows[rng.choice(names)]
                if (
                    holder is not row
                    and holder.source_deleted_at is None
                    and not holder.is_quarantined
                ):
                    session.add(
                        RawHealthDataSupersession(
                            old_raw_id=row.id,
                            new_raw_id=holder.id,
                            data_type="steps",
                            old_google_data_point_id=row.google_data_point_id,
                            new_google_data_point_id=holder.google_data_point_id,
                            reason="duplicate",
                            old_fingerprint="a" * 64,
                            new_fingerprint="a" * 64,
                            same_reading=True,
                            new_payload_hash=holder.payload_hash,
                        )
                    )
    corrections = [
        exact(rng, name.rsplit("/", 1)[1], T0 - timedelta(days=rng.randrange(0, 30)))
        for name in names
        if rng.randrange(6) == 0
    ]
    if corrections:
        await store(sessions, "steps", *corrections)


def windows(rng):
    for _ in range(12):
        end = T0.date() - timedelta(days=rng.randrange(-12, 64))
        yield end, rng.choice((1, 7, 28, 31)), rng.choice(ZONES)
    for day in DAYS:  # DST changes, in the zones that have them
        for zone in ZONES:
            yield day, 1, zone


@pytest.mark.parametrize("seed", range(4))
async def test_packets_equal_raw_reads_through_corrections_and_eligibility(pg_sessions, seed):
    rng = random.Random(seed)
    names = await archive(pg_sessions, rng)
    await fill(pg_sessions)
    served = [await equal(pg_sessions, *window, served=False) for window in windows(rng)]
    assert any(served)  # windows an unpacked row reaches use raw data
    await mutate(pg_sessions, rng, names)
    for window in windows(rng):  # dirty hours: packets refuse or agree
        await equal(pg_sessions, *window, served=False)
    await step_maintenance.refresh_step_hours(pg_sessions, limit=168)
    for _ in range(20):
        if not await step_maintenance.refresh_step_hours(pg_sessions, limit=168):
            break
    for window in windows(rng):
        await equal(pg_sessions, *window, served=False)
    async with pg_sessions() as session:
        dirty = await session.scalar(
            select(func.count()).select_from(StepHour).where(step_packets.dirty(StepHour))
        )
    assert dirty == 0


@pytest.mark.parametrize("zone", ["Europe/Brussels", "America/New_York"])
@pytest.mark.parametrize("include_selected_sources", [False, True])
async def test_dashboard_and_bounds_are_byte_identical_and_read_packets(
    pg_sessions, monkeypatch, zone, include_selected_sources
):
    rng = random.Random(zone)
    await archive(pg_sessions, rng)
    today = T0.date()
    query = DashboardQuery(today, 7, zone)
    async with pg_sessions() as session:
        expected = json.dumps(
            await dashboard_data(
                session, query=query, include_selected_sources=include_selected_sources
            ),
            sort_keys=True,
            default=str,
        )
        bounds = await reader._full_step_bounds(session, today, ZoneInfo(zone))
    await fill(pg_sessions)
    calls = []
    documents = google_step_packets.packed_documents

    def counted(*args, **kwargs):
        calls.append(args[1:3])
        return documents(*args, **kwargs)

    monkeypatch.setattr(google_step_packets, "packed_documents", counted)
    async with pg_sessions() as session:
        found = json.dumps(
            await dashboard_data(
                session, query=query, include_selected_sources=include_selected_sources
            ),
            sort_keys=True,
            default=str,
        )
        assert await reader.archive_bounds(session, "steps", today, ZoneInfo(zone)) == bounds
    assert found == expected
    assert len(calls) >= 2  # the dashboard's step read and the newest bounds window


async def test_packet_witnesses_keep_early_starts_and_distinct_ids_at_one_instant(pg_sessions):
    await store(
        pg_sessions,
        "steps",
        steps("early", 16, T0 - HOUR, T0 + 2 * HOUR),
        steps("first", 32, T0 + HOUR, T0 + 2 * HOUR),
        steps("second", 64, T0 + HOUR, T0 + 2 * HOUR),
    )
    await fill(pg_sessions)
    async with pg_sessions() as session:
        expected = {
            f"raw.google.{key}.{sha}"
            for key, sha in await session.execute(
                select(RawHealthData.id, RawHealthData.payload_hash)
            )
        }
        found = [
            witness
            async for _, witness in step_packets.packed_documents(
                session, T0, T0 + QUARTER, T0 + 2 * HOUR, lambda *_: True, with_evidence=True
            )
        ]
    assert len(found) == len(expected) == 3
    assert set(found) == expected


async def test_intact_later_packet_referencing_an_earlier_raw_id_keeps_its_witness(pg_sessions):
    from sqlalchemy import cast, literal
    from sqlalchemy.dialects.postgresql import JSONB

    from app.services.readers import ArchiveTrace

    await store(pg_sessions, "steps", steps("a", 1), steps("b", 2, T0 + HOUR))
    await fill(pg_sessions)
    async with pg_sessions.begin() as session:
        first = await session.scalar(
            select(RawHealthData).where(RawHealthData.source_start_time == T0)
        )
        later = StepHour.bucket == T0 + HOUR
        samples = await session.scalar(select(StepHour.samples).where(later))
        samples[0][0] = str(first.id)
        body = cast(literal(json.dumps(samples)), JSONB)
        await session.execute(
            update(StepHour).where(later).values(samples=body, digest=step_packets.sha256_hex(body))
        )
        day, zone = T0.date(), ZoneInfo("UTC")
        trace = ArchiveTrace(dashboard_step_packets=True)
        sources = DashboardSources(metrics=("steps",))
        (read,) = await reader.daily_values(
            session, daily_window(day, 1, zone), day, zone, sources, trace
        )
        assert read.days[day]["steps"].value == 3
        (evidence,) = trace.scalars.values()
        assert evidence.ids == (f"raw.google.{first.id}.{first.payload_hash}",)


async def test_selected_days_reads_intact_postgres_packets_in_one_statement(pg_sessions):
    platform = " Synthetic Mix "
    await store(
        pg_sessions,
        "steps",
        steps("selected-packet", 4096, T0, T0 + QUARTER, source={"platform": platform}),
    )
    await fill(pg_sessions)
    settings = Settings(_env_file=None, app_env="test", healthos_sources="none")
    selection = ArchiveSelection(active_archives(settings)[:1], CORE)
    zone = ZoneInfo("UTC")
    end = T0.date()
    calendar = CalendarRead(end, zone, DashboardSources(metrics=("steps",)))
    engine = pg_sessions.kw["bind"].sync_engine
    expected_alias = "OTHER." + digest("source", platform)[:16]
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    for length in (1, 31):
        statements.clear()
        read = SelectedReadRequest(daily_window(end, length, zone), calendar, Policy(), selection)
        async with pg_sessions() as session:
            event.listen(engine, "before_cursor_execute", capture)
            try:
                result = await selected_days(session, read)
            finally:
                event.remove(engine, "before_cursor_execute", capture)

        [statement] = statements
        assert "google_step_hours" in statement and "google_step_projection_state" in statement
        assert len(result.days) == length
        assert all(day.value is None for day in result.days[:-1])
        winner = result.days[-1]
        assert (winner.value, winner.selected.provider, winner.selected.source) == (
            4096,
            GOOGLE,
            expected_alias,
        )


async def test_source_deleted_and_traced_reads_stay_raw(pg_sessions, monkeypatch):
    await store(pg_sessions, "steps", steps("a", 4096, T0, T0 + QUARTER))
    async with pg_sessions.begin() as session:
        await session.execute(update(RawHealthData).values(source_deleted_at=T0))
    await fill(pg_sessions)
    assert await daily(pg_sessions, T0.date(), 1, "UTC", packed=True, deleted=True) is None
    assert await daily(pg_sessions, T0.date(), 1, "UTC", packed=False, deleted=True) != repr({})

    async def forbidden(*args, **kwargs):
        raise AssertionError("a traced read must not read packets")

    monkeypatch.setattr(reader, "packed_steps", forbidden)
    from app.services.readers import ArchiveTrace

    window = daily_window(T0.date(), 1, ZoneInfo("UTC"))
    async with pg_sessions() as session:
        await reader.daily_values(
            session, window, T0.date(), ZoneInfo("UTC"), DashboardSources(), ArchiveTrace()
        )


@pytest.mark.parametrize("damage", ["method", "revision", "digest", "body", "missing", "state"])
async def test_damaged_or_removed_packets_fall_back_and_refill(pg_sessions, damage):
    await store(
        pg_sessions,
        "steps",
        steps("a", 4096, T0, T0 + QUARTER),
        steps("b", 8192, T0 + HOUR, T0 + 2 * HOUR),
    )
    await fill(pg_sessions)
    assert await equal(pg_sessions, T0.date(), 1, "UTC")
    async with pg_sessions.begin() as session:
        if damage == "missing":  # by hand: the fill is forgotten, never an empty hour
            await session.execute(
                text("DELETE FROM google_step_hours WHERE bucket = :t"), {"t": T0}
            )
        elif damage == "state":
            await session.execute(text("DELETE FROM google_step_projection_state"))
        else:
            values = {
                "method": {"method": "old"},
                "revision": {"built_revision": 0},
                "digest": {"digest": "0" * 64},
                "body": {"samples": []},
            }[damage]
            await session.execute(update(StepHour).where(StepHour.bucket == T0).values(**values))
    assert not await equal(pg_sessions, T0.date(), 1, "UTC", served=False)
    if damage == "digest" or damage == "body":
        return  # a clean revision with a wrong body is never rebuilt by repair (as heart)
    await fill(pg_sessions)
    assert await equal(pg_sessions, T0.date(), 1, "UTC")


async def test_repair_starts_with_the_newest_dirty_hour(pg_sessions):
    later = T0 + 5 * HOUR
    await store(
        pg_sessions,
        "steps",
        steps("a", 4096, T0, T0 + QUARTER),
        steps("b", 4096, later, later + QUARTER),
    )
    await fill(pg_sessions)
    async with pg_sessions.begin() as session:
        await session.execute(update(RawHealthData).values(is_quarantined=True))
    assert await step_maintenance.refresh_step_hours(pg_sessions, limit=1) == 1
    async with pg_sessions() as session:
        rows = {row.bucket: row for row in await session.scalars(select(StepHour))}
    assert rows[later].built_revision == rows[later].revision
    assert rows[T0].built_revision != rows[T0].revision


async def test_an_open_writer_neither_blocks_a_build_nor_loses_its_change(pg_sessions):
    await store(
        pg_sessions,
        "steps",
        steps("a", 4096, T0, T0 + QUARTER),
        steps("b", 8192, T0 + QUARTER, T0 + 2 * QUARTER),
    )
    await fill(pg_sessions)
    quarantine = update(RawHealthData).values(is_quarantined=True)
    async with pg_sessions.begin() as session:  # committed: the hour is dirty
        await session.execute(quarantine.where(RawHealthData.google_data_point_id.like("%/a")))
    async with pg_sessions.begin() as writer:
        # An open sync page holds the hour's row; the repair's write gives up on it.
        await writer.execute(quarantine.where(RawHealthData.google_data_point_id.like("%/b")))
        await asyncio.wait_for(step_maintenance.refresh_step_hours(pg_sessions), 30)
        # Readers see the committed archive while the writer is open: raw data.
        assert await daily(pg_sessions, T0.date(), 1, "UTC", packed=True) is None
        raw = await daily(pg_sessions, T0.date(), 1, "UTC", packed=False)
        assert raw != repr({})
    await asyncio.gather(
        step_maintenance.refresh_step_hours(pg_sessions),
        step_maintenance.refresh_step_hours(pg_sessions),
        daily(pg_sessions, T0.date(), 1, "UTC", packed=False),
    )
    await step_maintenance.refresh_step_hours(pg_sessions)
    assert await equal(pg_sessions, T0.date(), 1, "UTC")
    assert await daily(pg_sessions, T0.date(), 1, "UTC", packed=False) == repr({})


async def test_concurrent_fills_and_writes_converge(pg_sessions):
    rng = random.Random(11)
    names = await archive(pg_sessions, rng)

    async def writes():
        for _ in range(3):
            await mutate(pg_sessions, rng, names)
            await asyncio.sleep(0)

    await asyncio.gather(
        *(step_maintenance.refresh_step_hours(pg_sessions, budget=5) for _ in range(3)), writes()
    )
    await fill(pg_sessions)
    for _ in range(20):
        if not await step_maintenance.refresh_step_hours(pg_sessions, limit=168):
            break
    for window in windows(rng):
        await equal(pg_sessions, *window, served=False)


async def test_daily_cutover_fills_newly_eligible_previously_empty_step_hour(pg_sessions):
    from app.parsers.common import payload_hash

    hour = T0 + HOUR
    record = steps("newly-eligible", 0, hour, hour + QUARTER)
    await store(pg_sessions, "steps", steps("already-packed", 4096, T0, T0 + QUARTER))
    async with pg_sessions.begin() as writer:
        writer.add(
            RawHealthData(
                data_type="steps",
                google_data_point_id=record["name"],
                raw_json=record,
                payload_hash=payload_hash(record),
                source_start_time=hour,
                source_end_time=hour + QUARTER,
                first_seen_at=T0,
                last_seen_at=T0,
            )
        )
    await fill(pg_sessions)
    assert await equal(pg_sessions, T0.date(), 1, "UTC")
    before, pending = await revisions(pg_sessions)
    assert pending == 0
    async with pg_sessions.begin() as writer:
        empty = await writer.get(StepHour, hour)
        assert empty is None or empty.samples == []
        writer.add(
            Steps(
                provider=GOOGLE,
                count=0,
                google_data_point_id=record["name"],
                start_time=hour,
                end_time=hour + QUARTER,
            )
        )
    dirty, pending = await revisions(pg_sessions)
    assert pending == 0 and dirty == before | {hour: before.get(hour, 0) + 1}
    assert not await equal(pg_sessions, T0.date(), 1, "UTC", served=False)
    assert await step_maintenance.refresh_step_hours(pg_sessions) == 1
    assert await equal(pg_sessions, T0.date(), 1, "UTC")
    async with pg_sessions() as session:
        packet = await session.get(StepHour, hour)
        assert packet.method == "google-steps-raw/1"
        assert [entry[1] for entry in packet.samples] == [record["name"]]
