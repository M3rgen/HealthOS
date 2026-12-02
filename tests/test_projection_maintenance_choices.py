"""Which hours the coverage-cell and step-packet builders choose, and when they hold back.

The builders' SQL that only PostgreSQL runs (advisory try-locks, ``date_trunc`` grouping,
``jsonb_agg`` packets, ``timestamptz`` literals) is covered in tests/integration. Here the
state, dirty and cursor tables are real SQLite tables, and only those PostgreSQL statements are
replaced by recorders, so the selection, cursor arithmetic and gating decisions are observable.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import sqlite
from support import sqlite_operations
from support.utc_aware_sqlite import aware_sessions as aware_sessions

from app.models.coverage_projection import (
    CoverageDirty,
    CoverageHour,
    CoverageProjectionState,
    CoverageSource,
)
from app.models.state import RawHealthData
from app.models.step_projection import PACKED_SPAN, StepHour, StepProjectionState
from app.services.readers import coverage_cells, coverage_maintenance, step_maintenance
from app.services.readers.coverage_cells import CellsUnusable

BASE = datetime(2026, 4, 6, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
SEEN = datetime(2026, 4, 7, tzinfo=UTC)


async def add(sessions, *rows):
    async with sessions.begin() as session:
        session.add_all(rows)


def raw(kind, start):
    return RawHealthData(
        id=uuid.uuid4(),
        data_type=kind,
        google_data_point_id=f"synthetic/{kind}/{uuid.uuid4().hex}",
        source_start_time=start,
        raw_json={"dataSource": {"platform": "FITBIT"}},
        payload_hash="synthetic",
        first_seen_at=SEEN,
        last_seen_at=SEEN,
    )


# Coverage cells: the gate and the cells of one read.


async def test_cells_are_served_only_when_the_window_is_known_and_clean(aware_sessions):
    read = coverage_cells.projected_cells.__wrapped__
    hi = BASE + 3 * HOUR
    async with aware_sessions() as session:
        with pytest.raises(CellsUnusable):  # the type was never filled
            await read(session, "distance", BASE, hi)
    await add(
        aware_sessions,
        CoverageProjectionState(data_type="distance", filled_from=BASE, ready=False),
        CoverageSource(digest="d1", source={"platform": "FITBIT"}),
        CoverageHour(data_type="distance", bucket=BASE, source_digest="d1", counted=2),
        CoverageHour(
            data_type="distance", bucket=BASE + HOUR, source_digest="d0", counted=0, quarantined=1
        ),
        CoverageHour(data_type="distance", bucket=hi, source_digest="d1", counted=5),
        CoverageHour(data_type="floors", bucket=BASE, source_digest="d1", counted=7),
    )
    async with aware_sessions() as session:
        cells = await read(session, "distance", BASE, hi)
        # Known only from BASE on: an earlier hour is not known yet.
        with pytest.raises(CellsUnusable):
            await read(session, "distance", BASE - HOUR, hi)
        assert await read(session, "distance", BASE + 2 * HOUR, hi) == []
    assert [(cell.bucket, cell.source_digest, cell.counted) for cell in cells] == [
        (BASE, "d1", 2),
        (BASE + HOUR, "d0", 0),  # no source, but nothing counted: still usable
    ]
    assert cells[0].source == {"platform": "FITBIT"} and cells[1].source is None
    assert cells[1].quarantined == 1
    await add(aware_sessions, CoverageDirty(xact=1, data_type="distance", bucket=BASE + HOUR))
    async with aware_sessions() as session:
        with pytest.raises(CellsUnusable):  # a dirty hour inside the window
            await read(session, "distance", BASE, hi)
        assert len(await read(session, "distance", BASE + 2 * HOUR, hi + HOUR)) == 1


async def test_a_counted_cell_without_its_source_is_unusable(aware_sessions):
    read = coverage_cells.projected_cells.__wrapped__
    await add(
        aware_sessions,
        CoverageProjectionState(data_type="distance", ready=True),
        CoverageHour(data_type="distance", bucket=BASE, source_digest="gone", counted=1),
    )
    async with aware_sessions() as session:
        with pytest.raises(CellsUnusable):
            await read(session, "distance", BASE, BASE + HOUR)


# Coverage maintenance.


@pytest.fixture
def coverage(aware_sessions, monkeypatch):
    """Cells available and the builder lock granted; rebuilds recorded, not run."""
    monkeypatch.setitem(
        sqlite_operations.OPERATIONS,
        "app.services.readers.coverage_maintenance.available",
        sqlite_operations.granted,
    )
    rebuilt = []

    async def begin(session):
        return True

    async def rebuild(session, data_type, ranges):
        rebuilt.append((data_type, ranges))
        return len(ranges)

    monkeypatch.setattr(coverage_maintenance, "_begin", begin)
    monkeypatch.setattr(coverage_maintenance, "_rebuild", rebuild)
    monkeypatch.setattr(coverage_maintenance, "_spans", {})
    return rebuilt


async def test_repair_takes_the_newest_known_dirty_hours_per_type(aware_sessions, coverage):
    await add(
        aware_sessions,
        CoverageProjectionState(data_type="distance", ready=True),
        CoverageProjectionState(data_type="floors", filled_from=BASE, ready=False),
        CoverageProjectionState(data_type="exercise", ready=False),  # never filled
        *(
            CoverageDirty(xact=xact, data_type=kind, bucket=bucket)
            for xact, kind, bucket in (
                (1, "distance", BASE),
                (2, "distance", BASE + HOUR),
                (3, "distance", BASE + HOUR),  # two writers, one hour
                (4, "distance", BASE + 5 * HOUR),
                (5, "floors", BASE - HOUR),  # below the cursor: the fill's
                (6, "floors", BASE + 2 * HOUR),
                (7, "exercise", BASE + 9 * HOUR),
            )
        ),
    )
    assert await coverage_maintenance._repair(aware_sessions, 3) == 3
    assert coverage == [
        ("distance", [(BASE + HOUR, BASE + 2 * HOUR), (BASE + 5 * HOUR, BASE + 6 * HOUR)]),
        ("floors", [(BASE + 2 * HOUR, BASE + 3 * HOUR)]),
    ]
    coverage.clear()
    assert await coverage_maintenance._repair(aware_sessions, 10) == 4
    assert coverage[0] == (
        "distance",
        [(BASE, BASE + 2 * HOUR), (BASE + 5 * HOUR, BASE + 6 * HOUR)],
    )


async def test_repair_without_known_types_or_lock_does_nothing(
    aware_sessions, coverage, monkeypatch
):
    assert await coverage_maintenance._repair(aware_sessions, 10) == 0
    await add(aware_sessions, CoverageProjectionState(data_type="distance", ready=False))
    assert await coverage_maintenance._repair(aware_sessions, 10) == 0

    async def held(session):
        return False

    monkeypatch.setattr(coverage_maintenance, "_begin", held)
    assert await coverage_maintenance._repair(aware_sessions, 10) is None
    assert await coverage_maintenance._fill_once(aware_sessions) is None
    assert coverage == []


async def test_the_archive_types_are_listed_projected_only(aware_sessions):
    await add(
        aware_sessions,
        raw("steps", BASE),
        raw("floors", BASE),
        raw("distance", BASE),
        raw("distance", BASE + HOUR),
        raw("heart-rate", BASE),
    )
    async with aware_sessions() as session:
        assert await coverage_maintenance._types(session) == ["distance", "floors"]


async def test_fill_takes_the_type_with_the_newest_unfilled_start(
    aware_sessions, coverage, monkeypatch
):
    newest = {"distance": BASE + 30 * HOUR + timedelta(minutes=20), "floors": BASE}

    async def newest_start(session, data_type, before):
        found = newest[data_type]
        return found if before is None or found < before else None

    monkeypatch.setattr(coverage_maintenance, "_newest_start", newest_start)
    await add(aware_sessions, raw("distance", BASE), raw("floors", BASE), raw("steps", BASE))
    span = coverage_maintenance.CHUNK
    assert await coverage_maintenance._fill_once(aware_sessions)
    lo = BASE + 31 * HOUR - span
    assert coverage == [("distance", [(lo, None)])]
    assert not await coverage_maintenance.fill_is_ready(aware_sessions, "distance")
    async with aware_sessions() as session:
        state = await session.get(CoverageProjectionState, "distance")
    assert state.filled_from == lo and not state.ready
    # A fast chunk doubles the next span of its type.
    assert coverage_maintenance._spans["distance"] == 2 * span
    # Then floors (its start is newer than what distance has left), then both finish.
    assert await coverage_maintenance._fill_once(aware_sessions)
    assert coverage[-1] == ("floors", [(BASE + HOUR - span, None)])
    while await coverage_maintenance._fill_once(aware_sessions):
        pass
    assert coverage[-2:] == [("floors", [(None, BASE + HOUR - span)]), ("distance", [(None, lo)])]
    assert await coverage_maintenance.fill_is_ready(aware_sessions, "distance")
    assert await coverage_maintenance.fill_is_ready(aware_sessions, "floors")
    assert not await coverage_maintenance._fill_once(aware_sessions)


async def test_refresh_repairs_in_batches_then_fills(aware_sessions, coverage, monkeypatch):
    answers = [5, 5, 2]

    async def repair(sessions, limit):
        return answers.pop(0)

    fills = []

    async def fill_once(sessions):
        fills.append(True)
        return len(fills) < 3

    monkeypatch.setattr(coverage_maintenance, "_repair", repair)
    monkeypatch.setattr(coverage_maintenance, "_fill_once", fill_once)
    assert await coverage_maintenance.refresh_coverage_hours(aware_sessions, limit=5) == 12
    assert answers == [] and len(fills) == 3


async def test_refresh_logs_a_failure_by_type_and_keeps_the_count(
    aware_sessions, coverage, monkeypatch, caplog
):
    async def repair(sessions, limit):
        return 1

    async def fill_once(sessions):
        raise ValueError("synthetic detail")

    monkeypatch.setattr(coverage_maintenance, "_repair", repair)
    monkeypatch.setattr(coverage_maintenance, "_fill_once", fill_once)
    assert await coverage_maintenance.refresh_coverage_hours(aware_sessions, limit=5) == 1
    assert "Coverage hour refresh failed: ValueError" in caplog.text
    assert "synthetic detail" not in caplog.text


async def test_refresh_needs_cells_and_a_sane_limit(aware_sessions, monkeypatch):
    monkeypatch.setattr(coverage_maintenance, "_repair", pytest.fail)
    assert await coverage_maintenance.refresh_coverage_hours(aware_sessions) == 0
    for limit in (0, 10_001):
        with pytest.raises(ValueError, match="1–10000"):
            await coverage_maintenance.refresh_coverage_hours(aware_sessions, limit=limit)


def test_coverage_hour_ranges_and_bounds():
    runs = coverage_maintenance.runs([BASE + 2 * HOUR, BASE, BASE + HOUR, BASE + 5 * HOUR])
    assert runs == [(BASE, BASE + 3 * HOUR), (BASE + 5 * HOUR, BASE + 6 * HOUR)]
    last = datetime.max.replace(tzinfo=UTC)
    assert coverage_maintenance._shift(last, HOUR) == last
    assert coverage_maintenance._shift(
        datetime.min.replace(tzinfo=UTC), -HOUR
    ) == datetime.min.replace(tzinfo=UTC)
    assert coverage_maintenance.utc_hour(BASE + timedelta(minutes=59)) == BASE
    clause = coverage_maintenance._within(
        CoverageHour.bucket, [(None, None), (BASE, None), (None, BASE)]
    )
    sql = clause.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
    # An unbounded range matches every hour; a one-sided range keeps only its bound.
    assert str(sql) == (
        "1 = 1 OR coverage_hours.bucket >= '2026-04-06 12:00:00.000000' "
        "OR coverage_hours.bucket < '2026-04-06 12:00:00.000000'"
    )


# Step packets.


@pytest.fixture
def steps(aware_sessions, monkeypatch):
    """Packets available and the fence granted; packet reads and writes recorded."""
    for name in ("available", "fence"):
        monkeypatch.setitem(
            sqlite_operations.OPERATIONS,
            f"app.services.readers.step_maintenance.{name}",
            sqlite_operations.granted,
        )
    calls = {"read": [], "write": []}

    async def read(session, lo, hi):
        calls["read"].append((lo, hi))
        return {lo: ("[packet]", "digest")}

    async def write(session, bucket, packet, digest, seen):
        calls["write"].append((bucket, packet, digest, seen))

    monkeypatch.setattr(step_maintenance, "_read", read)
    monkeypatch.setattr(step_maintenance, "write", write)
    return calls


async def test_step_repair_rebuilds_the_newest_dirty_known_hours(aware_sessions, steps):
    assert await step_maintenance._repair(aware_sessions, 10) == 0  # never filled
    await add(
        aware_sessions,
        StepProjectionState(id=1, filled_from=BASE, ready=False),
        StepHour(bucket=BASE - HOUR, revision=2, built_revision=1),  # the fill's
        StepHour(bucket=BASE, revision=2, built_revision=1),
        StepHour(bucket=BASE + HOUR, revision=1, built_revision=0),
        StepHour(bucket=BASE + 4 * HOUR, revision=3, built_revision=3, method="x", digest="d"),
        StepHour(
            bucket=BASE + 6 * HOUR,
            revision=1,
            built_revision=1,
            method=step_maintenance.METHOD,
            samples=[],
            digest="d",
        ),  # current
    )
    assert await step_maintenance._repair(aware_sessions, 2) == 2
    assert steps["read"] == [(BASE + HOUR, BASE + 2 * HOUR), (BASE + 4 * HOUR, BASE + 5 * HOUR)]
    assert steps["write"] == [
        (BASE + HOUR, "[packet]", "digest", 1),
        (BASE + 4 * HOUR, "[packet]", "digest", 3),
    ]
    steps["read"].clear()
    steps["write"].clear()
    assert await step_maintenance._repair(aware_sessions, 10) == 3
    assert steps["read"] == [(BASE, BASE + 2 * HOUR), (BASE + 4 * HOUR, BASE + 5 * HOUR)]
    # An hour the snapshot had no packet for gets the empty packet.
    assert steps["write"][1] == (BASE + HOUR, *step_maintenance.EMPTY, 1)


async def test_step_repair_after_the_fill_covers_every_hour(aware_sessions, steps):
    await add(
        aware_sessions,
        StepProjectionState(id=1, ready=True),
        StepHour(bucket=BASE - 9 * HOUR, revision=2, built_revision=1),
    )
    assert await step_maintenance._repair(aware_sessions, 10) == 1
    async with aware_sessions.begin() as session:
        await session.execute(StepHour.__table__.delete())
    assert await step_maintenance._repair(aware_sessions, 10) == 0


async def test_step_fill_plans_a_chunk_below_the_cursor(aware_sessions, steps, monkeypatch):
    newest = BASE + timedelta(minutes=40)
    starts = []

    async def newest_start(session, before):
        starts.append(before)
        return newest if before is None or newest < before else None

    monkeypatch.setattr(step_maintenance, "_newest_start", newest_start)
    await add(aware_sessions, StepHour(bucket=BASE, revision=4, built_revision=4))
    assert await step_maintenance._fill_once(aware_sessions)
    # A row can touch hours up to PACKED_SPAN after its start's: the chunk reaches that far,
    # and down to the newest start's hour.
    top = BASE + PACKED_SPAN + HOUR
    lo = BASE
    assert steps["read"] == [(lo, top)]
    assert steps["write"] == [(BASE, "[packet]", "digest", 4)]
    async with aware_sessions() as session:
        state = await session.get(StepProjectionState, 1)
    assert state.filled_from == lo and not state.ready
    # Below the cursor no row starts: the fill is complete.
    assert not await step_maintenance._fill_once(aware_sessions)
    assert starts == [None, lo]
    assert await step_maintenance.fill_is_ready(aware_sessions)
    assert not await step_maintenance._fill_once(aware_sessions)


async def test_a_step_cursor_moved_by_another_builder_is_left_alone(
    aware_sessions, steps, monkeypatch
):
    async def newest_start(session, before):
        async with aware_sessions.begin() as other:
            other.add(StepProjectionState(id=1, filled_from=BASE, ready=False))
        return BASE

    monkeypatch.setattr(step_maintenance, "_newest_start", newest_start)
    assert not await step_maintenance._fill_once(aware_sessions)
    assert steps["write"] == []


async def test_step_writes_give_up_while_writers_hold_the_fence(aware_sessions, monkeypatch):
    monkeypatch.setattr(step_maintenance, "FENCE_TRIES", 3)
    monkeypatch.setattr(step_maintenance, "FENCE_WAIT", 0)

    async def store(session):
        return "stored"

    assert await step_maintenance._fenced(aware_sessions, store) is None  # SQLite: held
    monkeypatch.setitem(
        sqlite_operations.OPERATIONS,
        "app.services.readers.step_maintenance.fence",
        sqlite_operations.granted,
    )
    assert await step_maintenance._fenced(aware_sessions, store) == "stored"


async def test_step_refresh_gates_logs_and_counts(aware_sessions, steps, monkeypatch, caplog):
    for limit in (0, 169):
        with pytest.raises(ValueError, match="1–168"):
            await step_maintenance.refresh_step_hours(aware_sessions, limit=limit)
    fills = []

    async def repair(sessions, limit):
        return 4

    async def fill_once(sessions):
        fills.append(len(fills))
        if len(fills) == 3:
            raise RuntimeError("synthetic detail")
        return True

    monkeypatch.setattr(step_maintenance, "_repair", repair)
    monkeypatch.setattr(step_maintenance, "_fill_once", fill_once)
    assert await step_maintenance.refresh_step_hours(aware_sessions) == 4
    assert fills == [0, 1, 2]
    assert "Step hour refresh failed: RuntimeError" in caplog.text
    assert "synthetic detail" not in caplog.text
    monkeypatch.setitem(
        sqlite_operations.OPERATIONS,
        "app.services.readers.step_maintenance.available",
        sqlite_operations.denied,
    )
    assert await step_maintenance.refresh_step_hours(aware_sessions) == 0
    assert fills == [0, 1, 2]


def test_step_hour_ranges_and_bounds():
    runs = step_maintenance.runs([BASE + HOUR, BASE, BASE + 3 * HOUR])
    assert runs == [(BASE, BASE + 2 * HOUR), (BASE + 3 * HOUR, BASE + 4 * HOUR)]
    last, first = datetime.max.replace(tzinfo=UTC), datetime.min.replace(tzinfo=UTC)
    assert step_maintenance._shift(last, HOUR) == last
    assert step_maintenance._shift(first, -HOUR) == first


async def test_revisions_cover_the_half_open_range(aware_sessions):
    await add(
        aware_sessions,
        StepHour(bucket=BASE - HOUR, revision=1),
        StepHour(bucket=BASE, revision=2),
        StepHour(bucket=BASE + HOUR, revision=3),
    )
    async with aware_sessions() as session:
        found = await step_maintenance._revisions(session, BASE, BASE + HOUR)
        assert found == {BASE: 2}
        assert await session.scalar(select(StepHour.revision).where(StepHour.bucket == BASE)) == 2
