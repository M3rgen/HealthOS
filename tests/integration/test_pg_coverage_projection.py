"""Coverage hour cells against real migrations, triggers and archive writers.

Every archive here is generated: random rows of projected types (a normalized table of their
own, the shared scalar table, a daily type) and of heart rate, which stays on the raw reader;
several sources, rows quarantined or marked deleted, normalized rows quarantined, supersession
links in and out of force. The report read from built cells must equal the raw reader's in every
zone; a write the builder has not seen yet must send the window back to the raw reader. No value
comes from a recorded measurement.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from derived_records import point
from sqlalchemy import func, insert, select, text, update

from app.core.providers import GOOGLE
from app.google_health.data_types import supported_data_types
from app.models.coverage_projection import CoverageDirty, CoverageHour, CoverageProjectionState
from app.models.health import EnergyExpenditure, ScalarMetric
from app.models.identity_tables import RawHealthDataSupersession, RawSourceDevice
from app.models.state import RawHealthData
from app.services.readers import coverage_maintenance
from app.services.shared.query_ranges import CivilDateRange
from app.services.synchronization import coverage_projected, retrieval_coverage

pytestmark = pytest.mark.integration

FIRST = date(2026, 3, 16)
LAST = date(2026, 3, 31)  # Europe's spring change (29 March) inside the window
KINDS = ("active-energy-burned", "activity-level", "heart-rate", "daily-vo2-max")
ZONES = ("UTC", "Europe/Brussels", "America/New_York", "Asia/Kolkata")
SOURCES = (
    {"platform": "FITBIT", "device": {"displayName": "Synthetic band"}},
    {"platform": "GARMIN", "device": {"displayName": "Synthetic watch"}},
    {"platform": "FITBIT"},
    {"platform": 1.0},  # jsonb equal to {"platform": 1}, yet another source once decoded
    {"platform": 1},
)
PAYLOAD = {
    "active-energy-burned": {"energy": {"kcal": 1}},
    "activity-level": {"level": "LIGHT"},
    "heart-rate": {"beatsPerMinute": 61},
    "daily-vo2-max": {"vo2Max": 40},
}


def expected_served(zone: str) -> list[str]:
    # Heart rate is never projected. Kolkata's local midnight is not a whole UTC hour: the raw
    # reader answers, except for the daily type, whose days are UTC dates.
    if zone == "Asia/Kolkata":
        return ["daily-vo2-max"]
    return sorted(set(KINDS) - {"heart-rate"})


def raw_row(rng: random.Random, kind: str, index: int) -> RawHealthData:
    name = f"{kind}-{index}"
    at = datetime.combine(FIRST, datetime.min.time(), UTC) + timedelta(
        days=rng.randint(-1, 16), minutes=rng.randint(0, 1439)
    )
    if rng.random() < 0.2:  # several sources starting at one instant: ordered by digest
        at = at.replace(minute=0)
    return RawHealthData(
        id=uuid.uuid4(),
        data_type=kind,
        google_data_point_id=name,
        raw_json=point(kind, name, PAYLOAD[kind], rng.choice(SOURCES)),
        payload_hash=f"h-{name}",
        source_start_time=at,
        source_end_time=at + timedelta(minutes=1),
        first_seen_at=at,
        last_seen_at=at,
        is_quarantined=rng.random() < 0.08,
        source_deleted_at=at + timedelta(days=1) if rng.random() < 0.08 else None,
    )


def link(old: RawHealthData, new: RawHealthData, fingerprints=("fp", "fp")):
    return RawHealthDataSupersession(
        old_raw_id=old.id,
        new_raw_id=new.id,
        data_type=old.data_type,
        old_google_data_point_id=old.google_data_point_id,
        new_google_data_point_id=new.google_data_point_id,
        reason="duplicate",
        old_fingerprint=fingerprints[0],
        new_fingerprint=fingerprints[1],
        same_reading=True,
        new_payload_hash=new.payload_hash,
    )


def quarantined_normalized(raw: RawHealthData):
    at = raw.source_start_time
    assert at is not None
    if raw.data_type == "active-energy-burned":
        return EnergyExpenditure(
            google_data_point_id=raw.google_data_point_id,
            provider=GOOGLE,
            start_time=at,
            end_time=at + timedelta(minutes=1),
            kcal=1,
            is_quarantined=True,
        )
    return ScalarMetric(
        data_type=raw.data_type,
        google_data_point_id=raw.google_data_point_id,
        provider=GOOGLE,
        start_time=at,
        attributes={},
        is_quarantined=True,
    )


async def seed(sessions, rng: random.Random) -> dict[str, list[RawHealthData]]:
    rows: dict[str, list[RawHealthData]] = {}
    async with sessions.begin() as session:
        for kind in KINDS:
            rows[kind] = [raw_row(rng, kind, index) for index in range(rng.randint(40, 70))]
            session.add_all(rows[kind])
        await session.flush()
        for kind, kept in rows.items():
            for _ in range(len(kept) // 4):
                old, new = rng.sample(kept, 2)
                in_force = rng.random() < 0.7
                session.add(link(old, new, ("fp", "fp") if in_force else ("fa", "fb")))
                await session.flush()
            if kind in ("active-energy-burned", "activity-level"):
                for raw in rng.sample(kept, 3):
                    session.add(quarantined_normalized(raw))
    return rows


async def reports(sessions, zone: str, first: date = FIRST, last: date = LAST) -> dict:
    found = {}
    async with sessions() as session:
        for kind in KINDS:
            found[kind] = await retrieval_coverage.coverage_report(
                session,
                supported_data_types(""),
                kind,
                dates=CivilDateRange(first, last, zone),
            )
    return found


async def raw_reports(sessions, monkeypatch, zone: str, first=FIRST, last=LAST) -> dict:
    async def raw_only(*args, **kwargs):
        return None

    with monkeypatch.context() as patch:
        patch.setattr(retrieval_coverage, "projected_presence", raw_only)
        return await reports(sessions, zone, first, last)


def served(monkeypatch) -> list[str]:
    """The types whose presence the cells answered, recorded as reports run."""
    answered: list[str] = []
    original = coverage_projected.projected_presence

    async def spy(session, spec, window, lower, upper):
        found = await original(session, spec, window, lower, upper)
        if found is not None:
            answered.append(spec.name)
        return found

    monkeypatch.setattr(retrieval_coverage, "projected_presence", spy)
    return answered


async def build(sessions) -> None:
    for _ in range(200):
        await coverage_maintenance.refresh_coverage_hours(sessions, budget=30)
        async with sessions() as session:
            states = (await session.scalars(select(CoverageProjectionState))).all()
            dirty = await session.scalar(select(func.count()).select_from(CoverageDirty))
        if len(states) == len(KINDS) - 1 and all(state.ready for state in states) and not dirty:
            return
    raise AssertionError("the cells never became ready")


async def dirty_count(sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(CoverageDirty)) or 0


@pytest.mark.parametrize("seed_value", range(3))
async def test_cells_report_what_the_raw_reader_reports(pg_sessions, monkeypatch, seed_value):
    rng = random.Random(seed_value)
    rows = await seed(pg_sessions, rng)
    assert await dirty_count(pg_sessions)  # the seeding writes left their hours dirty
    await build(pg_sessions)
    for zone in ZONES:
        expected = await raw_reports(pg_sessions, monkeypatch, zone)
        with monkeypatch.context() as patch:
            answered = served(patch)
            assert await reports(pg_sessions, zone) == expected, zone
        assert sorted(answered) == expected_served(zone), zone
    report = (await reports(pg_sessions, "Europe/Brussels"))["activity-level"]["types"][0]
    assert report["exclusions"]["superseded"] and report["exclusions"]["quarantined"]
    assert len(report["source_regimes"]) > 1

    # Every writer of an input: the raw row, its normalized row, links, devices, holders.
    kept = rows["activity-level"]
    energy = rows["active-energy-burned"]
    heart = rows["heart-rate"]
    async with pg_sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.id == kept[0].id)
            .values(is_quarantined=not kept[0].is_quarantined)
        )
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.id == kept[1].id)
            .values(source_start_time=kept[1].source_start_time + timedelta(days=3, hours=5))
        )
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.id == kept[2].id)
            .values(raw_json=point("activity-level", "moved", PAYLOAD["activity-level"], {}))
        )
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.id == energy[0].id)
            .values(source_deleted_at=func.now())
        )
        session.add(quarantined_normalized(kept[3]))
        session.add(link(heart[0], heart[1]))
        session.add(link(kept[4], kept[5], ("fa", "fb")))
        await session.flush()
        for fingerprint in ("fa", "fb"):
            session.add(
                RawSourceDevice(
                    data_type="activity-level",
                    fingerprint=fingerprint,
                    device="one-device",
                    decided_at=datetime(2026, 3, 20, tzinfo=UTC),
                )
            )
        holders = (
            await session.scalars(
                select(RawHealthDataSupersession.new_raw_id).where(
                    RawHealthDataSupersession.data_type == "active-energy-burned"
                )
            )
        ).all()
        await session.execute(
            update(RawHealthData).where(RawHealthData.id == holders[0]).values(is_quarantined=True)
        )
    assert await dirty_count(pg_sessions)
    for zone in ZONES[:2]:
        expected = await raw_reports(pg_sessions, monkeypatch, zone)
        with monkeypatch.context() as patch:
            answered = served(patch)
            assert await reports(pg_sessions, zone) == expected, zone
        assert not {"activity-level", "active-energy-burned", "heart-rate"} & set(answered)
    await build(pg_sessions)
    for zone in ZONES:
        expected = await raw_reports(pg_sessions, monkeypatch, zone)
        with monkeypatch.context() as patch:
            answered = served(patch)
            assert await reports(pg_sessions, zone) == expected, zone
        assert sorted(answered) == expected_served(zone), zone


async def test_an_unchanged_refetch_dirties_nothing(pg_sessions):
    rows = await seed(pg_sessions, random.Random(7))
    await build(pg_sessions)
    async with pg_sessions.begin() as session:
        # What every sync does to a returned, unchanged record.
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.data_type.in_(KINDS))
            .values(last_seen_at=func.now(), updated_at=func.now())
        )
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.id == rows["heart-rate"][0].id)
            .values(raw_json=RawHealthData.raw_json)
        )
    assert await dirty_count(pg_sessions) == 0


async def test_a_writer_open_during_a_build_keeps_its_hours_dirty(pg_sessions, monkeypatch):
    rows = await seed(pg_sessions, random.Random(11))
    await build(pg_sessions)
    target = rows["activity-level"][0]
    async with pg_sessions() as writer:
        await writer.execute(
            update(RawHealthData)
            .where(RawHealthData.id == target.id)
            .values(source_deleted_at=func.now())
        )
        # The builder neither waits for the open writer nor sees its row.
        await asyncio.wait_for(
            coverage_maintenance.refresh_coverage_hours(pg_sessions, budget=5), timeout=20
        )
        await writer.commit()
    assert await dirty_count(pg_sessions)
    expected = await raw_reports(pg_sessions, monkeypatch, "UTC")
    with monkeypatch.context() as patch:
        answered = served(patch)
        assert await reports(pg_sessions, "UTC") == expected
    assert "activity-level" not in answered
    await build(pg_sessions)
    assert await reports(pg_sessions, "UTC") == expected


async def test_removing_cells_by_hand_forgets_the_fill(pg_sessions, monkeypatch):
    await seed(pg_sessions, random.Random(3))
    await build(pg_sessions)
    async with pg_sessions.begin() as session:
        await session.execute(
            CoverageHour.__table__.delete().where(CoverageHour.data_type == "activity-level")
        )
    async with pg_sessions() as session:
        assert not (await session.scalars(select(CoverageProjectionState))).all()
    expected = await raw_reports(pg_sessions, monkeypatch, "Europe/Brussels")
    with monkeypatch.context() as patch:
        answered = served(patch)
        assert await reports(pg_sessions, "Europe/Brussels") == expected
    assert not answered
    await build(pg_sessions)
    assert await reports(pg_sessions, "Europe/Brussels") == expected


async def test_trigger_appends_only_its_own_transaction_rows(pg_sessions):
    await seed(pg_sessions, random.Random(5))
    await build(pg_sessions)
    async with pg_sessions.begin() as session:
        await session.execute(
            insert(RawHealthData).values(
                id=uuid.uuid4(),
                data_type="steps",  # not projected: never dirty
                google_data_point_id="steps-x",
                raw_json=point("steps", "x", {"count": 1}),
                payload_hash="h-x",
                source_start_time=datetime(2026, 3, 20, tzinfo=UTC),
                source_end_time=datetime(2026, 3, 20, 0, 1, tzinfo=UTC),
                first_seen_at=datetime(2026, 3, 20, tzinfo=UTC),
                last_seen_at=datetime(2026, 3, 20, tzinfo=UTC),
            )
        )
        for name, start in (
            ("before-year-one", text("'0500-01-01 00:00:00+00 BC'::timestamptz")),
            ("in-range", datetime(2026, 3, 20, 7, 30, tzinfo=UTC)),
        ):
            await session.execute(
                insert(RawHealthData).values(
                    id=uuid.uuid4(),
                    data_type="activity-level",
                    google_data_point_id=name,
                    raw_json=point("activity-level", name, PAYLOAD["activity-level"]),
                    payload_hash=f"h-{name}",
                    source_start_time=start,
                    source_end_time=start,
                    first_seen_at=datetime(2026, 3, 20, tzinfo=UTC),
                    last_seen_at=datetime(2026, 3, 20, tzinfo=UTC),
                )
            )
        xact = await session.scalar(text("SELECT pg_current_xact_id()::text::bigint"))
        rows = (await session.execute(select(CoverageDirty))).all()
    assert [(row[0].xact, row[0].data_type, row[0].bucket) for row in rows] == [
        (xact, "activity-level", datetime(2026, 3, 20, 7, tzinfo=UTC))
    ]
    await build(pg_sessions)


async def test_bounded_step_reads_report_what_one_start_range_reported(pg_sessions, monkeypatch):
    """Steps (a metric, never in cells) count, stream and exclude the intervals meeting the
    window from closed index ranges; the reference reads one start range, as before."""
    from derived_records import BAND, PHONE, steps, store

    from app.services.readers.measurement_windows import raw_interval_window
    from app.services.synchronization import coverage_reading

    rng = random.Random(9)
    first = datetime.combine(FIRST, datetime.min.time(), UTC)
    spans = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=20), timedelta(days=3))
    records = []
    for index in range(150):
        start = first + timedelta(minutes=15 * rng.randrange(-6 * 96, 18 * 96))
        span = rng.choice(spans)
        source = rng.choice((BAND, PHONE))
        records.append(steps(f"s{index}", 4096 * rng.randrange(1, 4), start, start + span, source))
    await store(pg_sessions, "steps", *records)
    async with pg_sessions.begin() as session:
        ids = (
            await session.scalars(
                select(RawHealthData.id)
                .where(RawHealthData.data_type == "steps")
                .order_by(RawHealthData.google_data_point_id)
            )
        ).all()
        await session.execute(
            update(RawHealthData).where(RawHealthData.id.in_(ids[::7])).values(is_quarantined=True)
        )
    bounded = {zone: await reports_of(pg_sessions, "steps", zone) for zone in ZONES[:3]}

    def one_range(session, raw, start, stop):
        return (raw_interval_window("steps", raw, start, stop),)

    monkeypatch.setattr(coverage_reading, "step_window_parts", one_range)
    for zone, report in bounded.items():
        assert await reports_of(pg_sessions, "steps", zone) == report, zone
    (steps_report,) = bounded["UTC"]["types"]
    assert len(steps_report["source_regimes"]) == 2
    assert steps_report["exclusions"]["quarantined"]


async def reports_of(sessions, kind: str, zone: str) -> dict:
    async with sessions() as session:
        return await retrieval_coverage.coverage_report(
            session, supported_data_types(""), kind, dates=CivilDateRange(FIRST, LAST, zone)
        )


async def test_a_page_seen_again_unchanged_records_no_coverage_hour(pg_sessions, monkeypatch):
    """Since 0051 a record returned unchanged is not rewritten; its sighting goes to
    ``raw_health_data_seen``, which no cell reads. Through the real writer: the first page
    dirties its hours, the same page again leaves no dirty hour and keeps the cells readable;
    a new value dirties nothing either, a new source only that record's hour."""
    from derived_records import store

    from app.models.raw_seen import RawHealthDataSeen

    first = datetime.combine(FIRST, datetime.min.time(), UTC) + timedelta(days=2)

    def distance(index: int, millimeters: int = 1000):
        start = first + timedelta(hours=index)
        return point(
            "distance",
            f"d{index}",
            {
                "interval": {
                    "startTime": start.isoformat(),
                    "endTime": (start + timedelta(minutes=30)).isoformat(),
                },
                "millimeters": millimeters,
            },
        )

    page = [distance(index) for index in range(6)]
    await store(pg_sessions, "distance", *page)
    assert await dirty_count(pg_sessions)
    for _ in range(20):
        await coverage_maintenance.refresh_coverage_hours(pg_sessions, budget=30)
        if not await dirty_count(pg_sessions) and await coverage_maintenance.fill_is_ready(
            pg_sessions, "distance"
        ):
            break
    assert await dirty_count(pg_sessions) == 0
    expected = await reports_of(pg_sessions, "distance", "Europe/Brussels")

    await store(pg_sessions, "distance", *page)
    async with pg_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(RawHealthDataSeen)) == 6
    assert await dirty_count(pg_sessions) == 0
    with monkeypatch.context() as patch:
        answered = served(patch)
        assert await reports_of(pg_sessions, "distance", "Europe/Brussels") == expected
    assert answered == ["distance"]

    # A new value is a new payload (rewritten), but no cell reads values: nothing dirty.
    await store(pg_sessions, "distance", *page[:5], distance(5, millimeters=2000))
    assert await dirty_count(pg_sessions) == 0
    # A new source is read by the cells: only that record's hour.
    moved = distance(5, millimeters=2000) | {"dataSource": SOURCES[1]}
    await store(pg_sessions, "distance", *page[:5], moved)
    async with pg_sessions() as session:
        hours = (await session.scalars(select(CoverageDirty.bucket))).all()
    assert hours == [first + timedelta(hours=5)]
