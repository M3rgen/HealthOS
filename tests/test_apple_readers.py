"""Apple step, sleep, sample and workout readers with synthetic records."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from apple_norm_records import hae_metric, hae_workout, quantity, sleep, stamp, workout
from derived_records import sleep as google_sleep
from derived_records import store as store_google
from sqlalchemy import func, select

from app.core.providers import APPLE, GARMIN, GOOGLE, garmin_record_key
from app.models.apple import AppleRawRecord
from app.models.health import SleepSession, Steps
from app.models.state import RawHealthData
from app.services.interpretation.google_daily_readers import read_sleep
from app.services.providers import apple_archive, apple_readers, apple_sleep, apple_workouts
from app.services.providers.apple_normalize import normalize_records
from app.services.providers.garmin_sleep_values import sleep_days as garmin_sleep_days
from app.services.readers import DashboardSources, daily_window

DAY = date(2042, 11, 13)
DST_DAY = date(2042, 10, 26)
ZONE = ZoneInfo("Europe/Brussels")
BAND, PHONE = "Fixture Orchard Watch", "Fixture Orchard iPhone"


def at(hour, minute=0, *, day=DAY, zone=ZONE):
    return datetime.combine(day, datetime.min.time(), zone).replace(hour=hour, minute=minute)


async def ingest(sessions, *records):
    async with sessions.begin() as session:
        new = await apple_archive.write_records(session, records)
        await normalize_records(session, new)


@pytest.mark.parametrize(
    "quantities, with_stages, expected",
    [
        ({}, False, {}),
        ({"awake": 9}, False, {}),
        ({"totalSleep": 6.5, "awake": 2}, False, {DAY: 23400}),
        ({"totalSleep": 0, "awake": 9}, False, {DAY: 0}),
        ({"awake": 9}, True, {DAY: 10800}),
    ],
    ids=["in-bed", "awake", "asleep", "explicit-zero", "alongside-stages"],
)
async def test_bed_bounds_do_not_supply_a_missing_asleep_quantity(
    sessions, quantities, with_stages, expected
):
    await ingest(
        sessions,
        hae_metric(
            "sleep_analysis",
            "hr",
            {
                "inBedStart": stamp(at(0)),
                "inBedEnd": stamp(at(9)),
                "inBed": 9,
                "source": BAND,
                **quantities,
            },
        ),
    )
    if with_stages:
        await ingest(sessions, sleep("AsleepCore", at(1), at(4), source=BAND))
    window = daily_window(DAY, 1, ZONE)
    async with sessions() as session:
        raw_count = await session.scalar(select(func.count()).select_from(AppleRawRecord))
        assert raw_count == 1 + with_stages
        duration, awake = (
            await session.execute(
                select(SleepSession.duration_seconds, SleepSession.awake_seconds).where(
                    SleepSession.start_time == at(0).astimezone(UTC)
                )
            )
        ).one()
        total = quantities.get("totalSleep")
        assert duration == (Decimal.from_float(total * 3600) if total is not None else None)
        assert awake == (quantities["awake"] * 3600 if "awake" in quantities else None)
        assert await apple_sleep.sleep_days(session, window.start, window.stop, ZONE) == expected


@pytest.mark.parametrize(
    ("day", "pieces", "stays"),
    [
        (DAY, ((-1, 22, 0, 0, 6, 0),), ((0, 1, 480),)),
        (DAY, ((0, 8, 0, 0, 15, 0),), ((0, 1, 420),)),
        (DAY, ((0, 7, 30, 0, 12, 0), (0, 18, 0, 0, 19, 30)), ((0, 1, 270), (1, 2, 90))),
        (DAY, ((0, 2, 0, 0, 4, 0), (0, 6, 0, 0, 7, 30)), ((0, 1, 120), (1, 2, 90))),
        (DST_DAY, ((-1, 23, 0, 0, 7, 0),), ((0, 1, 540),)),
        (DAY, ((-1, 21, 30, -1, 23, 30), (0, 0, 0, 0, 5, 30)), ((0, 2, 450),)),
        (DAY, ((0, 0, 0, 0, 1, 0), (0, 2, 0, 0, 3, 0)), ((0, 1, 60), (1, 2, 60))),
        (DAY, ((-1, 21, 0, -1, 23, 0), (0, 1, 0, 0, 3, 0)), ((0, 1, 120), (1, 2, 120))),
    ],
    ids=[
        "overnight",
        "daytime",
        "same-day-two",
        "two-hour-gap",
        "dst",
        "stages",
        "exact-one-hour",
        "two-hour-gap-across-midnight",
    ],
)
async def test_apple_wake_days_match_actual_garmin_and_fitbit_readers(sessions, day, pieces, stays):
    intervals = [
        (at(h1, m1, day=day + timedelta(days=d1)), at(h2, m2, day=day + timedelta(days=d2)))
        for d1, h1, m1, d2, h2, m2 in pieces
    ]
    await ingest(
        sessions,
        *(
            sleep(("AsleepCore", "AsleepREM")[i % 2], a, b, source=BAND)
            for i, (a, b) in enumerate(intervals)
        ),
    )
    spans = [
        (intervals[left][0].astimezone(UTC), intervals[right - 1][1].astimezone(UTC), minutes)
        for left, right, minutes in stays
    ]
    async with sessions.begin() as session:
        session.add_all(
            [
                SleepSession(
                    provider=GARMIN,
                    google_data_point_id=garmin_record_key("sleep", f"fixture-{i}"),
                    source_record_id=f"sleep:fixture-{i}",
                    start_time=start,
                    end_time=end,
                    duration_seconds=minutes * 60,
                    awake_seconds=0,
                )
                for i, (start, end, minutes) in enumerate(spans)
            ]
        )
    await store_google(
        sessions,
        "sleep",
        *(
            google_sleep(f"fabricated-sleep-{i}", a, b, summary={"minutesAsleep": minutes})
            for i, (a, b, minutes) in enumerate(spans)
        ),
    )
    window = daily_window(day, 2, ZONE)
    async with sessions() as session:
        groups = [item async for item in apple_sleep.sleep_sessions(session, window.stop)]
        assert [(item.start, item.end, item.seconds) for item in groups] == [
            (a, b, minutes * 60) for a, b, minutes in spans
        ]
        expected: dict[date, int] = {}
        for _, end, minutes in spans:
            wake_day = end.astimezone(ZONE).date()
            expected[wake_day] = expected.get(wake_day, 0) + minutes * 60
        assert await apple_sleep.sleep_days(session, window.start, window.stop, ZONE) == expected
        assert await garmin_sleep_days(session, window.start, window.stop, ZONE) == expected
        reads = {}
        await read_sleep(session, window, ZONE, DashboardSources(), reads)
        assert {
            key: item["sleep_seconds"].value for key, item in reads["FITBIT"].days.items()
        } == expected
        assert await session.scalar(
            select(func.count()).select_from(SleepSession).where(SleepSession.provider == GARMIN)
        ) == len(stays)
        assert await session.scalar(
            select(func.count())
            .select_from(RawHealthData)
            .where(RawHealthData.data_type == "sleep")
        ) == len(stays)
        bounds = await apple_readers.archive_bounds(session, "sleep", day, ZONE)
        assert (bounds.earliest, bounds.latest) == (min(expected), max(expected))


@pytest.mark.parametrize(
    ("first_end_minute", "gap", "previous_seconds", "ending_seconds"),
    [
        (0, timedelta(hours=2), 7200, 12600),
        (30, timedelta(minutes=59, seconds=59), 0, 19800),
        (30, timedelta(hours=1), 7200, 12600),
    ],
    ids=["two-hours", "one-second-below", "exactly-one-hour"],
)
async def test_sleep_gap_controls_wake_day_at_page_boundary(
    sessions, first_end_minute, gap, previous_seconds, ending_seconds
):
    previous = DAY - timedelta(days=1)
    first_end = at(23, first_end_minute, day=previous)
    next_start = first_end + gap
    await ingest(
        sessions,
        sleep("AsleepDeep", first_end - timedelta(hours=2), first_end, source=BAND),
        sleep("AsleepREM", next_start, next_start + timedelta(hours=3, minutes=30), source=BAND),
    )
    async with sessions() as session:
        before = daily_window(previous, 1, ZONE)
        ending = daily_window(DAY, 1, ZONE)
        assert await apple_sleep.sleep_days(session, before.start, before.stop, ZONE) == (
            {previous: previous_seconds} if previous_seconds else {}
        )
        assert await apple_sleep.sleep_days(session, ending.start, ending.stop, ZONE) == {
            DAY: ending_seconds
        }
        bounds = await apple_readers.archive_bounds(session, "sleep", previous, ZONE)
        edge = previous if previous_seconds else None
        assert (bounds.earliest, bounds.latest) == (edge, edge)


async def test_sleep_sums_asleep_union_and_keeps_best_source_or_summary(sessions):
    now = at(1)
    edge = at(7)
    await ingest(
        sessions,
        sleep("InBed", at(0), at(11), source=BAND),
        sleep("AsleepCore", now, at(5), source=BAND),
        sleep("AsleepDeep", at(3), edge, source=BAND),
        sleep("Awake", edge, at(8), source=BAND),
        sleep("Asleep", now, at(4), source=PHONE),
        hae_metric(
            "sleep_analysis",
            "hr",
            {
                "sleepStart": stamp(now),
                "sleepEnd": stamp(edge),
                "totalSleep": 5.25,
                "awake": 0.5,
                "source": BAND,
            },
        ),
    )
    async with sessions() as session:
        window = daily_window(DAY, 1, ZONE)
        assert await apple_sleep.sleep_days(session, window.start, window.stop, ZONE) == {
            DAY: 21600
        }
        groups = [item async for item in apple_sleep.sleep_sessions(session, window.stop)]
        assert sorted((item.seconds, item.end.hour) for item in groups if item.device == BAND) == [
            (18900, edge.astimezone(UTC).hour),
            (21600, at(8).astimezone(UTC).hour),
        ]


async def test_steps_choose_overlaps_combine_distinct_channel_hours_and_flush(sessions):
    await ingest(
        sessions,
        quantity("StepCount", 413, "count", at(7), at(8), source=BAND),
        quantity("StepCount", 211, "count", at(7), at(8), source=PHONE),
        quantity("StepCount", 129, "count", at(8), at(9), source=PHONE),
        hae_metric("step_count", "count", {"date": stamp(at(10)), "qty": 513, "source": BAND}),
    )
    async with sessions.begin() as session:
        window = daily_window(DAY, 1, ZONE)
        session.add_all(
            [
                Steps(
                    provider=GOOGLE,
                    google_data_point_id="fixture:relay:step",
                    count=953,
                    start_time=at(7).astimezone(UTC),
                    end_time=at(9).astimezone(UTC),
                ),
                Steps(
                    provider=APPLE,
                    google_data_point_id="fixture:excluded:step",
                    count=933,
                    start_time=at(7).astimezone(UTC),
                    end_time=at(8).astimezone(UTC),
                    is_quarantined=True,
                ),
                Steps(
                    provider=APPLE,
                    google_data_point_id="fixture:pending:step",
                    count=17,
                    source_record_id="export:fixture:pending",
                    device=PHONE,
                    start_time=at(9).astimezone(UTC),
                    end_time=at(9).astimezone(UTC),
                ),
            ]
        )
        values, hours = await apple_readers.daily_values(session, window, ZONE, ("steps",))
        assert values == {DAY: {"steps": 1072}}
        assert hours[7:11] == [413, 129, 17, 513]
        assert not session.new and not session.dirty
        assert await session.scalar(select(func.count()).select_from(Steps)) == 7


async def test_daily_steps_repeat_dst_hour_and_history_uses_exclusive_end(sessions):
    today = DST_DAY
    start, end = at(0, day=today), at(0, day=today + timedelta(days=1))
    await ingest(sessions, quantity("StepCount", 625, "count", start, end, source=BAND))
    async with sessions() as session:
        window = daily_window(today, 1, ZONE)
        days, hours = await apple_readers.daily_values(session, window, ZONE, ("steps",))
        assert days == {today: {"steps": 625}}
        assert hours[2] == 50 and sum(hours) == 625
        bounds = await apple_readers.archive_bounds(session, "steps", DAY, ZONE)
        assert (bounds.earliest, bounds.latest) == (today, today)


async def test_scalar_values_and_heart_samples_remain_source_scoped(sessions):
    await ingest(
        sessions,
        quantity("RestingHeartRate", 51, "count/min", at(6), source=BAND),
        quantity("RestingHeartRate", 57, "count/min", at(16), source=BAND),
        quantity("HeartRateVariabilitySDNN", 33, "ms", at(8), source=BAND),
        quantity("HeartRateVariabilitySDNN", 45, "ms", at(9), source=BAND),
        quantity("OxygenSaturation", "0.91", "%", at(8), source=BAND),
        quantity("OxygenSaturation", "0.97", "%", at(9), source=BAND),
        quantity("HeartRate", 67, "count/min", at(8), source=BAND),
        quantity("HeartRate", 83, "count/min", at(8, 2), source=BAND),
        hae_metric("heart_rate", "count/min", {"Avg": 94, "date": stamp(at(8)), "source": BAND}),
    )
    async with sessions() as session:
        window = daily_window(DAY, 1, ZONE)
        days, hours = await apple_readers.daily_values(
            session, window, ZONE, ("resting_bpm", "hrv_ms", "spo2")
        )
        assert days == {DAY: {"resting_bpm": 57, "hrv_ms": 39, "spo2": 94}} and hours is None
        assert await apple_readers.heart_rate_samples(session, window.start, window.stop) == [
            (at(8).astimezone(UTC), 67),
            (at(8, 2).astimezone(UTC), 83),
        ]


async def test_export_and_hae_workout_copies_keep_export_without_deleting_rows(sessions):
    await ingest(
        sessions,
        workout("Running", at(13), at(13, 29), source=BAND, duration="29", durationUnit="min"),
        hae_workout(
            {
                "id": "fixture-run",
                "name": "Running",
                "start": stamp(at(13)),
                "end": stamp(at(13, 29)),
            }
        ),
        hae_workout(
            {"id": "fixture-yoga", "name": "Yoga", "start": stamp(at(16)), "end": stamp(at(16, 35))}
        ),
    )
    async with sessions() as session:
        window = daily_window(DAY, 1, ZONE)
        rows = await apple_workouts.workouts(session, window.start, window.stop)
        assert [(row["exercise_type"], row["duration_seconds"]) for row in rows] == [
            ("Running", 1740),
            ("Yoga", 2100),
        ]
        assert await session.scalar(select(func.count()).select_from(AppleRawRecord)) == 3
