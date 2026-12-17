"""Individual sleep evidence follows the core wake-day winner and time boundaries."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from apple_norm_records import hae_metric
from apple_norm_records import sleep as apple_sleep
from derived_records import sleep as google_sleep
from derived_records import store
from garmin_records import store_page
from sqlalchemy import select
from test_apple_readers import ingest
from test_host_health_read import DAY, NOW, apple_raw_id, at, google_raw_id, host_read, settings

from app.core.providers import APPLE, DEMO, GARMIN, GOOGLE, HEALTH_KIT
from app.models.apple import AppleRawRecord
from app.models.health import SleepSession
from app.models.state import RawHealthData
from app.services.dashboard_views import dashboard_data
from app.services.identities import Policy
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers import DashboardQuery, health_evidence


async def test_two_apple_daytime_sleeps_and_overlapping_summary_stay_distinct(sessions):
    summary = hae_metric(
        "sleep_analysis",
        "hr",
        {
            "sleepStart": at(9).isoformat(),
            "sleepEnd": at(11).isoformat(),
            "totalSleep": 1.25,
            "source": "Synthetic summary",
        },
    )
    await ingest(
        sessions,
        apple_sleep("AsleepCore", at(9), at(10)),
        apple_sleep("AsleepREM", at(14), at(16)),
        summary,
    )
    page, trace = await host_read(sessions, "sleep_sessions")
    rows = page["rows"]
    assert [(row["start"][11:16], row["end"][11:16], row["value"]) for row in rows] == [
        ("09:00", "10:00", 3600),
        ("09:00", "11:00", 4500),
        ("14:00", "16:00", 7200),
    ]
    assert [row["method_version"] for row in rows] == [
        "apple/sleep/stages/1",
        "apple/sleep/summary/1",
        "apple/sleep/stages/1",
    ]
    assert all(row["selected"] == {"source": HEALTH_KIT, "provider": APPLE} for row in rows)
    assert all(
        row["definition"] == "estimated_asleep_duration" and row["unit"] == "s" for row in rows
    )
    assert all(
        row["wake_date"] == DAY.isoformat() and row["evidence"]["count"] == 1 for row in rows
    )
    async with sessions() as session:
        board = await dashboard_data(
            session, query=DashboardQuery(DAY, 1, "UTC"), settings=settings()
        )
    assert board["days"][0]["sleep_seconds"] == 11700
    assert sum(row["value"] for row in rows) == 15300
    coverage, _ = await host_read(sessions, "sleep_sessions", coverage=True)
    assert coverage["coverage"]["closed_with_value"] == 1
    assert {item["method_version"]: item["days"] for item in coverage["selections"]} == {
        "apple/sleep/stages/1": 1,
        "apple/sleep/summary/1": 1,
    }
    assert coverage["evidence"]["count"] == len(trace.rows) == 3
    for row in rows:
        assert row["session_id"] == "s." + health_evidence.digest(
            "session",
            [
                APPLE,
                HEALTH_KIT,
                row["start"],
                row["end"],
                row["evidence"]["digest"],
                row["method_version"],
            ],
        )


async def test_apple_widening_uses_only_complete_session_and_contains_no_duplicates(sessions):
    midnight = at(0) - timedelta(days=1)
    points = [
        (midnight - timedelta(hours=2), midnight - timedelta(minutes=20)),
        (midnight + timedelta(minutes=5), midnight + timedelta(hours=8)),
        (midnight + timedelta(hours=8, minutes=25), midnight + timedelta(hours=17)),
        (midnight + timedelta(hours=17, minutes=22), at(4)),
    ]
    await ingest(sessions, *(apple_sleep("AsleepCore", begin, end) for begin, end in points))
    page, _ = await host_read(sessions, "sleep_sessions")
    [row] = page["rows"]
    async with sessions() as session:
        ids = tuple(
            sorted(apple_raw_id(raw) for raw in await session.scalars(select(AppleRawRecord)))
        )
    assert row["start"] == health_evidence.instant(points[0][0])
    assert row["end"] == health_evidence.instant(at(4))
    assert row["value"] == sum((end - begin).total_seconds() for begin, end in points)
    assert row["evidence"]["ids"] == ids
    assert len(ids) == 4


@pytest.mark.parametrize("transitions", [(3, 23), (10, 25)])
async def test_google_wake_index_dst_and_exact_midnight_keep_original_spans(sessions, transitions):
    month, length = transitions
    day = date(2044, month, 31)
    day -= timedelta(days=(day.weekday() + 1) % 7)
    zone = ZoneInfo("Europe/Brussels")
    first = datetime.combine(day, datetime.min.time(), zone).astimezone(UTC)
    next_day = day + timedelta(days=1)
    stop = datetime.combine(next_day, datetime.min.time(), zone).astimezone(UTC)
    assert (stop - first).total_seconds() == length * 3600
    start = first - timedelta(hours=2)
    end = first + timedelta(hours=5)
    await store(
        sessions,
        "sleep",
        google_sleep("first-midnight", start, first),
        google_sleep(
            "crosses-start", start + timedelta(minutes=20), end, summary={"minutesAsleep": 80}
        ),
        google_sleep("next-midnight", stop - timedelta(hours=1), stop),
    )
    result, _ = await host_read(
        sessions, "sleep_sessions", first=day, zone=zone.key, cutoff=stop + timedelta(days=2)
    )
    async with sessions() as session:
        expected = {
            row.google_data_point_id.rsplit("/", 1)[-1]: google_raw_id(row)
            for row in await session.scalars(select(RawHealthData))
        }
    midnight, crosses = result["rows"]
    assert midnight["end"] == health_evidence.instant(first) and midnight["value"] == 7200
    assert midnight["assumptions"] == ("awake_unknown",)
    assert midnight["evidence"]["ids"] == (expected["first-midnight"],)
    assert crosses["start"] == health_evidence.instant(start + timedelta(minutes=20))
    assert crosses["end"] == health_evidence.instant(end) and crosses["value"] == pytest.approx(
        4800
    )
    assert crosses["evidence"]["ids"] == (expected["crosses-start"],)
    assert all(row["method_version"] == "google/sleep/estimate/1" for row in result["rows"])
    following, _ = await host_read(
        sessions, "sleep_sessions", first=next_day, zone=zone.key, cutoff=stop + timedelta(days=2)
    )
    [row] = following["rows"]
    assert row["end"] == health_evidence.instant(stop)
    assert row["wake_date"] == next_day.isoformat()
    assert row["evidence"]["ids"] == (expected["next-midnight"],)


def garmin_body(day, start, end, seconds, awake):
    return {
        "calendarDate": str(day),
        "sleepStartTimestampGMT": int(start.timestamp() * 1000),
        "sleepEndTimestampGMT": int(end.timestamp() * 1000),
        "sleepTimeSeconds": seconds,
        "awakeSleepSeconds": awake,
    }


async def test_negative_garmin_input_leaves_neighbour_and_then_allows_google_fallback(sessions):
    preceding = DAY - timedelta(days=1)
    primary = garmin_body(DAY, at(0) - timedelta(hours=2), at(6), 18410, 110)
    second = garmin_body(preceding, at(7), at(8), 2750, 50)
    await store_page(sessions, "sleep", [primary], NOW)
    await store_page(sessions, "sleep", [second], NOW + timedelta(seconds=1))
    await store(
        sessions, "sleep", google_sleep("relay", at(2), at(4), source={"platform": HEALTH_KIT})
    )
    async with sessions.begin() as session:
        await normalize_window(session, preceding, DAY)
    first, trace = await host_read(sessions, "sleep_sessions")
    assert [row["value"] for row in first["rows"]] == [18300, 2700]
    assert all(row["selected"] == {"source": GARMIN, "provider": GARMIN} for row in first["rows"])
    assert all(row.evidence.validation_branch == "sleep" for row in trace.rows)
    await store_page(
        sessions,
        "sleep",
        [{**primary, "awakeSleepSeconds": "-1e-1000"}],
        NOW + timedelta(minutes=1),
    )
    # Pending raw changes cannot switch the winning snapshot.
    pending, _ = await host_read(sessions, "sleep_sessions")
    assert pending == first
    async with sessions.begin() as session:
        await normalize_window(session, preceding, DAY)
    result, _ = await host_read(sessions, "sleep_sessions", until=DAY + timedelta(days=2))
    [row] = result["rows"]
    assert row == first["rows"][1]
    assert result["coverage"]["missing_days"] == ((DAY + timedelta(days=1)).isoformat(),)
    await store_page(
        sessions,
        "sleep",
        [{**second, "awakeSleepSeconds": "-1e-1000"}],
        NOW + timedelta(minutes=2),
    )
    async with sessions.begin() as session:
        await normalize_window(session, preceding, DAY)
    fallback, _ = await host_read(sessions, "sleep_sessions")
    [row] = fallback["rows"]
    assert row["selected"] == {"source": HEALTH_KIT, "provider": GOOGLE}
    assert row["value"] == 7200


@pytest.mark.parametrize("count", [256, 257])
async def test_session_ceiling_applies_to_the_winning_rows_only(sessions, count):
    async with sessions.begin() as session:
        session.add_all(
            SleepSession(
                provider=DEMO,
                google_data_point_id=f"synthetic:demo:sleep:{index}",
                source_record_id=f"sleep:{DAY}:{index}",
                duration_seconds=20,
                awake_seconds=0,
                start_time=at(0) + timedelta(minutes=index),
                end_time=at(0) + timedelta(minutes=index, seconds=20),
            )
            for index in range(count)
        )
    policy = Policy(health=(DEMO, "FITBIT"))
    if count == 256:
        page, _ = await host_read(sessions, "sleep_sessions", policy=policy)
        assert len(page["rows"]) == 256
        assert "next_cursor" not in page
        assert all(row["method_version"] == "demo/sleep/normalized/1" for row in page["rows"])
        assert all(
            row["evidence"]["ids"][0].startswith("projection.demo.sleep.") for row in page["rows"]
        )
    else:
        with pytest.raises(ValueError, match="^metric_output_budget$"):
            await host_read(sessions, "sleep_sessions", policy=policy)
        await store(
            sessions,
            "sleep",
            google_sleep("first-source", at(0), at(1), source={"platform": "FITBIT"}),
        )
        page, _ = await host_read(
            sessions, "sleep_sessions", policy=Policy(health=("FITBIT", DEMO))
        )
        assert len(page["rows"]) == 1 and page["rows"][0]["selected"]["provider"] == GOOGLE


async def test_encoded_answer_ceiling_does_not_return_partial_sessions(sessions):
    async with sessions.begin() as session:
        session.add_all(
            SleepSession(
                provider=APPLE,
                google_data_point_id=f"synthetic:apple:{group}:{fragment}",
                source_record_id=f"export:{group}:{fragment}:core",
                device=f"Synthetic group {group}",
                start_time=at(0) + timedelta(minutes=fragment),
                end_time=at(0) + timedelta(minutes=fragment + 1),
            )
            for group in range(40)
            for fragment in range(64)
        )
    with pytest.raises(ValueError, match="^metric_output_budget$"):
        await host_read(sessions, "sleep_sessions")
