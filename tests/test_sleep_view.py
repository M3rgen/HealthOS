"""Synthetic sleep intervals behind the dashboard's selected daily values."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from apple_norm_records import sleep as apple_sleep
from derived_records import DAY, PHONE, T0, sleep, store
from garmin_records import store_page
from test_apple_readers import ingest
from test_host_health_read import settings
from test_host_sleep_sessions import garmin_body
from test_manual_flags import client as client

from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
from app.core.providers import APPLE, GARMIN, GOOGLE, HEALTH_KIT
from app.services.dashboard_views import active_readers, dashboard_data, sleep_sessions
from app.services.identities import Policy
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers import DashboardQuery
from app.services.readers.plugin_reading import BoundReader, PluginReaders


def at(hour, minute=0):
    return T0 + timedelta(hours=hour, minutes=minute)


async def read_sleep(sessions, end_date=DAY, days=1, timezone="UTC", **options):
    query = DashboardQuery(end_date, days, timezone)
    async with sessions() as session:
        view = await sleep_sessions.sleep_view(session, query=query, **options)
        dashboard = await dashboard_data(session, query=query, **options)
    assert [(day["date"], day["total_seconds"]) for day in view["days"]] == [
        (day["date"], day["sleep_seconds"]) for day in dashboard["days"]
    ]
    return view["days"]


async def test_sleep_crossing_midnight_is_one_session_on_its_wake_day(sessions):
    await store(sessions, "sleep", sleep("midnight", at(-2, 30), at(6, 30)))
    waking, previous = await read_sleep(sessions, days=2)
    [row] = waking["sessions"]
    assert row["start_local"] == "2026-09-28T22:30:00+00:00"
    assert row["end_local"] == "2026-09-29T06:30:00+00:00"
    assert waking["date"] == "2026-09-29"
    assert previous["date"] == "2026-09-28"
    assert previous["sessions_state"] == "none"
    assert previous["total_seconds"] is None
    assert previous["sessions"] == []


async def test_daytime_main_sleep_is_chosen_by_the_rule(sessions):
    await store(
        sessions, "sleep", sleep("daytime", at(8), at(14, 30)), sleep("nap", at(18), at(19, 30))
    )
    [day] = await read_sleep(sessions)
    main, nap = day["sessions"]
    assert day["main_by"] == "rule"
    assert (main["start_local"][11:16], main["role"]) == ("08:00", "main")
    assert (nap["start_local"][11:16], nap["role"], nap["overlaps_main"]) == (
        "18:00",
        "additional",
        False,
    )


async def test_two_sleeps_on_one_local_day_are_listed_apart(sessions):
    await store(
        sessions, "sleep", sleep("early", at(0, 30), at(4, 30)), sleep("late", at(13), at(20))
    )
    [day] = await read_sleep(sessions)
    assert [
        (row["start_local"][11:16], row["end_local"][11:16], row["role"]) for row in day["sessions"]
    ] == [("13:00", "20:00", "main"), ("00:30", "04:30", "additional")]
    assert day["total_seconds"] == 11 * 3600


async def read_dst_session(sessions, start, end):
    start_time, end_time = datetime.fromisoformat(start), datetime.fromisoformat(end)
    await store(sessions, "sleep", sleep("dst", start_time, end_time))
    [day] = await read_sleep(sessions, end_time.date(), timezone="Europe/Brussels")
    assert day["date"] == end[:10]
    [row] = day["sessions"]
    assert (row["start_local"], row["end_local"]) == (start, end)
    return row


async def test_dst_spring_forward_night_keeps_elapsed_duration(sessions):
    row = await read_dst_session(sessions, "2026-03-28T23:00:00+01:00", "2026-03-29T07:00:00+02:00")
    assert row["elapsed_seconds"] == 25200


async def test_dst_fall_back_night_keeps_elapsed_duration(sessions):
    row = await read_dst_session(sessions, "2026-10-24T23:00:00+02:00", "2026-10-25T07:00:00+01:00")
    assert row["elapsed_seconds"] == 32400


async def test_short_sleeps_only_leave_the_day_without_a_main_sleep(sessions):
    await store(sessions, "sleep", sleep("short", at(1), at(2)))
    [day] = await read_sleep(sessions)
    [row] = day["sessions"]
    assert day["main_by"] is None
    assert row["role"] == "additional"


async def test_one_source_is_selected_and_others_are_counted_not_summed(sessions):
    await store(
        sessions,
        "sleep",
        sleep("selected", at(-1), at(7)),
        sleep("other-night", at(-2), at(6), source=PHONE),
        sleep("other-nap", at(13), at(14), source=PHONE),
    )
    [day] = await read_sleep(sessions)
    assert day["source"] == {"source": "FITBIT", "label": "Fitbit", "provider": GOOGLE}
    [row] = day["sessions"]
    assert row["start_local"] == "2026-09-28T23:00:00+00:00"
    assert row["end_local"] == "2026-09-29T07:00:00+00:00"
    assert day["total_seconds"] == 8 * 3600
    assert day["other_sources"] == [
        {
            "source": HEALTH_KIT,
            "label": "Apple Sağlık",
            "provider": GOOGLE,
            "value": 9 * 3600,
            "sessions": 2,
        }
    ]


async def test_apple_sessions_appear_only_when_apple_is_enabled(sessions):
    await ingest(sessions, apple_sleep("AsleepCore", at(9), at(15)))
    [disabled] = await read_sleep(sessions, settings=settings(apple=False))
    [enabled] = await read_sleep(sessions, settings=settings(apple=True))
    assert disabled["sessions_state"] == "none"
    assert enabled["source"] == {"source": HEALTH_KIT, "label": "Apple Sağlık", "provider": APPLE}
    [row] = enabled["sessions"]
    assert row["method_version"] == "apple/sleep/stages/1"
    assert row["asleep_seconds"] == 6 * 3600


async def test_garmin_sessions_are_listed_when_garmin_is_selected(sessions):
    await store(sessions, "sleep", sleep("other", at(1), at(7)))
    await store_page(sessions, "sleep", [garmin_body(DAY, at(1), at(6), 18000, 300)], at(10))
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    [day] = await read_sleep(sessions, policy=Policy(health=(GARMIN, "FITBIT")))
    assert day["source"] == {"source": GARMIN, "label": "Garmin", "provider": GARMIN}
    [row] = day["sessions"]
    assert row["asleep_seconds"] == 17700


def test_role_rule_tie_breaks_are_deterministic():
    base = sleep_sessions.SleepItem("a", GOOGLE, "FITBIT", at(4), at(8), 10800, (), "synthetic/1")
    longer = replace(base, key="b", start=at(3))
    later = replace(longer, key="d", start=at(4), end=at(9))
    smaller_key = replace(later, key="c")
    unknown = replace(base, key="e", asleep=None, start=at(-4))
    for items, expected in (
        ([base, longer], longer),
        ([longer, later], later),
        ([later, smaller_key], smaller_key),
        ([unknown, base], base),
        ([unknown], unknown),
    ):
        assert sleep_sessions.assign_roles(items, None) == sleep_sessions.Roles(
            expected, "rule", False
        )


async def test_sleep_endpoint_validates_like_the_dashboard(client, sessions):
    path = "/api/dashboard/sleep"
    for params in (
        {"days": 32},
        {"end_date": date.max.isoformat()},
        {"timezone": "Invalid/Zone"},
    ):
        assert (await client.get(path, params=params)).status_code == 422
    response = await client.get(path)
    assert response.status_code == 200
    view = response.json()
    assert view["main_sleep_rule"] == "main_sleep/1"
    assert view["end_date"] == datetime.now(UTC).date().isoformat()
    query = DashboardQuery(datetime.now(UTC).date(), 7, "UTC")
    async with sessions() as session:
        dashboard = await dashboard_data(session, query=query)
    assert [day["total_seconds"] for day in view["days"]] == [
        day["sleep_seconds"] for day in dashboard["days"]
    ]


async def test_an_additional_session_overlapping_the_main_sleep_is_marked(sessions):
    await store(sessions, "sleep", sleep("night", at(-1), at(7)), sleep("tail", at(6), at(8)))
    [day] = await read_sleep(sessions)
    assert day["main_by"] == "rule"
    assert [
        (row["start_local"][11:16], row["role"], row["overlaps_main"]) for row in day["sessions"]
    ] == [("23:00", "main", False), ("06:00", "additional", True)]


async def test_a_day_over_the_session_limit_lists_no_sessions(sessions):
    await store(
        sessions,
        "sleep",
        *(
            sleep(
                f"short-{i}", at(0) + timedelta(minutes=2 * i), at(0) + timedelta(minutes=2 * i + 1)
            )
            for i in range(257)
        ),
    )
    [fitbit] = await read_sleep(sessions)
    assert fitbit["sessions_state"] == "over_limit"
    assert fitbit["sessions"] == []
    assert fitbit["main_by"] is None
    assert fitbit["choice_stale"] is False

    await store(sessions, "sleep", sleep("phone", at(13), at(14), source=PHONE))
    [day] = await read_sleep(sessions, policy=Policy(health=("HEALTH_KIT", "FITBIT", "GARMIN")))
    assert day["source"]["source"] == HEALTH_KIT
    assert day["other_sources"] == [
        {
            "source": "FITBIT",
            "label": "Fitbit",
            "provider": GOOGLE,
            "value": fitbit["total_seconds"],
            "sessions": None,
        }
    ]


async def test_a_day_a_plugin_reader_wins_lists_only_its_daily_total(sessions, clock, monkeypatch):
    clock.now = at(23)

    async def daily(_call, _window):
        return [
            DailyRead({DAY: {"sleep_seconds": DailyValue(25200, "SYNTHETIC_SENSOR", "EXAMPLE")}})
        ]

    binding = LegacySourceBinding("example.synthetic", "EXAMPLE", "synthetic:", "SYNTHETIC_SENSOR")
    reader = BoundReader(binding, object(), ArchiveReaders("synthetic", daily=daily))
    snapshot = active_readers.ReadSnapshot(PluginReaders([reader]), frozenset(), object())
    monkeypatch.setattr(active_readers, "current_readers", lambda: snapshot)
    await store(sessions, "sleep", sleep("night", at(-1), at(7)))

    [day] = await read_sleep(sessions, policy=Policy(health=("SYNTHETIC_SENSOR", "FITBIT")))
    assert day["sessions_state"] == "daily_total_only"
    assert day["sessions"] == []
    assert day["main_by"] is None
    assert day["choice_stale"] is False
    assert day["source"]["source"] == "SYNTHETIC_SENSOR"
    assert day["source"]["provider"] == "EXAMPLE"
    assert day["total_seconds"] == 25200
    [other] = day["other_sources"]
    assert other["source"] == "FITBIT"
    assert other["sessions"] == 1


async def test_the_rule_ranks_by_utc_duration_across_a_dst_change(sessions):
    await store(
        sessions,
        "sleep",
        sleep(
            "wall",
            datetime.fromisoformat("2026-03-29T00:30+01:00"),
            datetime.fromisoformat("2026-03-29T08:30+02:00"),
        ),
        sleep(
            "utc",
            datetime.fromisoformat("2026-03-29T12:00+02:00"),
            datetime.fromisoformat("2026-03-29T19:30+02:00"),
        ),
    )
    [day] = await read_sleep(sessions, date(2026, 3, 29), timezone="Europe/Brussels")
    assert day["main_by"] == "rule"
    main, wall = day["sessions"]
    assert (main["start_local"][11:16], main["role"]) == ("12:00", "main")
    assert (wall["start_local"][11:16], wall["elapsed_seconds"], wall["role"]) == (
        "00:30",
        25200,
        "additional",
    )


def test_sleep_eligibility_uses_microseconds_before_display(monkeypatch):
    from app.services.dashboard_views import sleep_sessions as reader

    start = datetime(2026, 9, 29, tzinfo=UTC)
    item = reader.SleepItem(
        "test",
        "GARMIN",
        "GARMIN",
        start,
        start + timedelta(microseconds=1),
        0.000001,
        (),
        "test",
    )

    def display_only(_item):
        pytest.fail("Eligibility used the display conversion")

    monkeypatch.setattr(reader, "elapsed", display_only)
    assert reader.unchoosable_reason(item, [item]) is None
    assert reader.assign_roles([item], reader.LatestChoice(item.key, "main")).main == item
