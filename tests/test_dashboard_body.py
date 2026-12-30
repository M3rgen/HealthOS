"""The body series of a window: the profile's own records, with their source and origin."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest
from apple_norm_records import quantity
from derived_records import BAND, PHONE, manual, snapshot, store
from fastapi import FastAPI
from profile_records import measurement
from sqlalchemy import event, insert, update
from support.auth import BASE, build
from test_apple_precedence import config
from test_apple_readers import ingest

from app.api.dashboard import dashboard_settings, router
from app.core.providers import APPLE, DEMO, GOOGLE
from app.db.session import get_session
from app.models.health import Weight
from app.models.manual import ManualMeasurement
from app.services.archive.manual_flags import record_flag
from app.services.dashboard_views import dashboard_profile as dashboard_profile_module
from app.services.dashboard_views.dashboard_body import POINT_LIMIT
from app.services.dashboard_views.dashboard_profile import (
    BodyScope,
    body_readers,
    body_series,
    dashboard_profile,
)
from app.services.readers import DashboardSources, rows_by_instant
from app.services.umay import codex_health

END = date(2026, 9, 29)
NOW = datetime(2026, 9, 30, 12, tzinfo=UTC)
METRICS = ("height", "weight", "body_fat", "muscle")


def at(days_before_end, hour=12, minute=0):
    """A UTC instant on the civil (UTC) day ``END - days_before_end``."""
    day = END - timedelta(days=days_before_end)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


def google(kind, name, value, when, source=BAND):
    field = {"weight": "weightGrams", "height": "heightMillimeters", "body-fat": "percentage"}[kind]
    return measurement(kind, field, name, value, when, source)


async def demo_weight(sessions, kilograms, when, name):
    async with sessions.begin() as session:
        session.add(
            Weight(
                google_data_point_id=f"demo:weight:{name}",
                provider=DEMO,
                timestamp=when,
                kilograms=Decimal(kilograms),
            )
        )


@pytest.fixture
async def http(sessions, time_machine):
    time_machine.move_to(NOW, tick=False)
    app = FastAPI()
    app.include_router(router)

    async def override_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://localhost"
    ) as client:

        async def request(path, selection="google", **params):
            app.dependency_overrides[dashboard_settings] = lambda: config(selection)
            return await client.get(path, params=params)

        async def body(selection="google", **params):
            response = await request("/api/dashboard/body", selection, **params)
            assert response.status_code == 200, response.text
            return response.json()

        async def profile(end_date, selection="google", timezone="UTC"):
            response = await request(
                "/api/dashboard", selection, end_date=end_date, days=1, timezone=timezone
            )
            assert response.status_code == 200, response.text
            return response.json()["profile"]

        request.body, request.profile = body, profile
        yield request


def as_point(item):
    """A profile item in the series' point form."""
    if item is None:
        return None
    return {
        "measured_at": item["measured_at"],
        "value": item["value"],
        "source": item["source"],
        "origin": item["origin"],
        "uncertainties": item.get("uncertainties", []),
    }


def shown(series, stop=None):
    """The profile at ``stop`` as docs/reference/api.md tells a client to read it: the newest
    entry before it, where an unreadable one names what the profile shows instead."""
    entries = [(point, point) for point in series["points"]]
    entries += [(entry, entry["profile"]) for entry in series["unreadable"]]
    if series["before"] is not None:
        entries.append((series["before"], series["before"]))
    timed = [(datetime.fromisoformat(entry["measured_at"]), says) for entry, says in entries]
    timed = [(when, says) for when, says in timed if stop is None or when < stop]
    return max(timed, key=lambda item: item[0], default=(None, None))[1]


def day_end(day):
    return datetime.combine(day + timedelta(days=1), datetime.min.time(), UTC)


async def test_origin_stays_out_of_what_umay_receives(sessions, http):
    """The daily read's profile items have exactly the keys they had before ``origin``."""
    await store(sessions, "weight", google("weight", "w", 70000, at(1)))
    await store(sessions, "body-fat", google("body-fat", "a", 20, at(1)))
    await store(sessions, "body-fat", google("body-fat", "b", 21, at(1)))
    await manual(sessions, Decimal(40), at=at(1), metric="muscle")
    query = {"action": "daily", "start_date": str(END), "end_date": str(END)}
    daily = await codex_health.read_health(sessions, query, settings=config("google"))
    keys = {"metric", "value", "measured_at", "source"}
    assert {metric: set(item) for metric, item in daily["profile"].items()} == {
        "weight": keys,
        "body_fat": keys | {"uncertainties"},
        "muscle": keys,
    }
    profile = await http.profile(str(END))
    assert {metric: item["origin"] for metric, item in profile.items()} == {
        "weight": "device",
        "body_fat": "device",
        "muscle": "manual",
    }


async def test_empty_archive_lists_every_metric_without_points(http):
    data = await http.body()
    assert data == {
        "timezone": "UTC",
        "start_date": str(END + timedelta(days=1) - timedelta(days=59)),
        "end_date": str(END + timedelta(days=1)),
        "point_limit": POINT_LIMIT,
        "metrics": {
            metric: {"points": [], "before": None, "unreadable": [], "truncated": False}
            for metric in METRICS
        },
    }


async def test_each_source_with_its_origin_and_the_point_before_the_window(sessions, http):
    await store(sessions, "weight", google("weight", "w-old", 80000, at(9)))
    await store(sessions, "weight", google("weight", "w", 70000, at(1, 8)))
    await store(sessions, "height", google("height", "h", 1700, at(2)))
    await store(sessions, "body-fat", google("body-fat", "f", 20, at(0, 7)))
    await manual(sessions, Decimal("40.5"), at=at(1, 9), metric="muscle")
    await manual(sessions, Decimal("71.25"), at=at(0, 6), metric="weight")
    await ingest(sessions, quantity("BodyMass", "72.5", "kg", at(0, 10)))
    await demo_weight(sessions, "73.5", at(2, 10), "one")
    data = await http.body("apple,google", end_date=str(END), days=3)
    assert data["start_date"] == str(END - timedelta(days=2))
    weight = data["metrics"]["weight"]
    assert [(p["measured_at"], p["value"], p["source"], p["origin"]) for p in weight["points"]] == [
        (f"{END - timedelta(days=2)}T10:00:00Z", 73.5, "Örnek veri", "sample"),
        (f"{END - timedelta(days=1)}T08:00:00Z", 70.0, "Google", "device"),
        (f"{END}T06:00:00Z", 71.25, "Manuel", "manual"),
        (f"{END}T10:00:00Z", 72.5, "Apple Sağlık", "device"),
    ]
    assert weight["before"] == {
        "measured_at": f"{END - timedelta(days=9)}T12:00:00Z",
        "value": 80.0,
        "source": "Google",
        "origin": "device",
        "uncertainties": [],
    }
    assert data["metrics"]["height"]["points"][0]["value"] == 170.0
    assert data["metrics"]["body_fat"]["points"][0]["origin"] == "device"
    assert data["metrics"]["muscle"]["points"] == [
        {
            "measured_at": f"{END - timedelta(days=1)}T09:00:00Z",
            "value": 40.5,
            "source": "Manuel",
            "origin": "manual",
            "uncertainties": [],
        }
    ]
    # The same origins on the dashboard profile.
    profile = await http.profile(str(END), "apple,google")
    assert {metric: item["origin"] for metric, item in profile.items()} == {
        "weight": "device",
        "height": "device",
        "body_fat": "device",
        "muscle": "manual",
    }


async def test_test_entries_and_quarantined_weights_are_left_out(sessions, http):
    flagged = await manual(sessions, Decimal(90), at=at(0, 9))
    async with sessions.begin() as session:
        await record_flag(session, flagged, "test", True, "synthetic")
    await manual(sessions, Decimal(91), at=at(5, 9))
    await store(sessions, "weight", google("weight", "q", 92000, at(1)))
    await ingest(sessions, quantity("BodyMass", "93", "kg", at(0, 11)))
    async with sessions.begin() as session:
        await session.execute(
            update(Weight)
            .where((Weight.provider == APPLE) | (Weight.kilograms == 92))
            .values(is_quarantined=True)
        )
    weight = (await http.body("apple,google", end_date=str(END), days=3))["metrics"]["weight"]
    assert weight["points"] == []
    assert weight["before"]["value"] == 91.0 and weight["before"]["source"] == "Manuel"


async def test_google_conflict_and_a_negative_group_keep_the_profile_rules(sessions, http):
    await store(
        sessions,
        "weight",
        google("weight", "a", 70000, at(1)),
        google("weight", "b", 71000, at(1)),
    )
    await store(sessions, "body-fat", google("body-fat", "old", 20, at(2)))
    await store(sessions, "body-fat", google("body-fat", "neg", -5, at(1)))
    data = (await http.body(end_date=str(END), days=3))["metrics"]
    [conflict] = data["weight"]["points"]
    assert conflict["value"] is None and conflict["uncertainties"] == ["conflicting_values"]
    # A supplied negative is a group without a value; it hides nothing that is newer.
    assert [p["value"] for p in data["body_fat"]["points"]] == [20.0, None]
    assert data["body_fat"]["points"][1]["uncertainties"] == []


async def test_apple_counts_only_when_enabled_and_loses_a_tie(sessions, http):
    await ingest(sessions, quantity("BodyMass", "12.34", "kg", at(1)))
    off = (await http.body("google", end_date=str(END), days=3))["metrics"]["weight"]
    assert off["points"] == [] and off["before"] is None
    on = (await http.body("apple,google", end_date=str(END), days=3))["metrics"]["weight"]
    assert [(p["value"], p["source"], p["origin"]) for p in on["points"]] == [
        (12.34, "Apple Sağlık", "device")
    ]
    await store(sessions, "weight", google("weight", "tie", 23450, at(1)))
    tied = (await http.body("apple,google", end_date=str(END), days=3))["metrics"]["weight"]
    assert [(p["value"], p["source"]) for p in tied["points"]] == [(23.45, "Google")]


async def test_same_instant_across_sources_lists_one_winner(sessions, http):
    await store(sessions, "weight", google("weight", "g", 70000, at(1)))
    await demo_weight(sessions, "72", at(1), "tie")
    await manual(sessions, Decimal(71), at=at(1))
    weight = (await http.body(end_date=str(END), days=3))["metrics"]["weight"]
    assert [(p["value"], p["source"]) for p in weight["points"]] == [(71.0, "Manuel")]


async def test_sample_data_counts_only_when_its_archive_is_read(sessions):
    await demo_weight(sessions, "74", at(1), "one")
    async with sessions() as session:
        for sample in (True, False):
            readers = body_readers(DashboardSources(), BodyScope(sample=sample))
            series = await body_series(session, at(3), at(-1, 0), readers, 10)
            profile = await dashboard_profile(
                session, at(-1, 0), DashboardSources(), BodyScope(sample=sample)
            )
            assert [p.origin for p in series["weight"].points] == (["sample"] if sample else [])
            assert ("weight" in profile) is sample


async def test_projected_weight_seeks_by_provider_for_window_and_carry_in(sessions):
    async with sessions.begin() as session:
        await session.execute(
            insert(Weight),
            [
                dict(
                    google_data_point_id=f"unrelated-{i}",
                    provider=GOOGLE,
                    timestamp=at(0) - timedelta(minutes=i),
                    kilograms=Decimal(80),
                )
                for i in range(300)
            ],
        )
    await demo_weight(sessions, "74", at(0), "window")
    await ingest(sessions, quantity("BodyMass", "73", "kg", at(3)))

    queries = []

    def trace(conn, cursor, statement, params, context, many):
        if "WHERE weight.provider =" in statement:
            queries.append((statement, params))

    engine = sessions.kw["bind"].sync_engine
    async with sessions() as session:
        event.listen(engine, "before_cursor_execute", trace)
        try:
            readers = body_readers(DashboardSources(), BodyScope(apple=True, sample=True))
            result = await body_series(session, at(2, 0), at(-1, 0), readers, 10)
        finally:
            event.remove(engine, "before_cursor_execute", trace)
        weight = result["weight"]
        assert [(p.value, p.origin) for p in weight.points] == [(74.0, "sample")]
        assert weight.before is not None and weight.before.value == 73.0
        assert not weight.truncated
        if engine.dialect.name == "sqlite":
            assert {params[0] for _, params in queries} == {APPLE, DEMO}
            connection = await session.connection()
            for statement, params in queries:
                plan = await connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)
                assert any("(provider=? AND timestamp" in row[3] for row in plan), statement


async def test_window_edges_are_civil_days_of_the_requested_zone(sessions, http):
    # Istanbul is UTC+3: 20:30Z is still the 28th there, 21:30Z is already the 29th.
    await manual(sessions, Decimal(70), at=at(1, 20, 30))
    await manual(sessions, Decimal(71), at=at(1, 21, 30))
    istanbul = await http.body(end_date=str(END), days=1, timezone="Europe/Istanbul")
    weight = istanbul["metrics"]["weight"]
    assert istanbul["timezone"] == "Europe/Istanbul" and istanbul["start_date"] == str(END)
    assert [p["value"] for p in weight["points"]] == [71.0]
    assert weight["before"]["value"] == 70.0
    utc = (await http.body(end_date=str(END), days=1))["metrics"]["weight"]
    assert utc["points"] == [] and utc["before"]["value"] == 71.0
    earlier = (await http.body(end_date=str(END - timedelta(days=1)), days=1))["metrics"]
    assert [p["value"] for p in earlier["weight"]["points"]] == [70.0, 71.0]


MICROSECOND = timedelta(microseconds=1)


@pytest.mark.parametrize(
    ("zone", "day", "hours"),
    [
        ("Asia/Tokyo", date(2026, 9, 28), 24),  # east of UTC, no clock change
        ("America/Phoenix", date(2026, 9, 28), 24),  # west of UTC, no clock change
        ("Europe/Brussels", date(2026, 3, 29), 23),
        ("Europe/Brussels", date(2025, 10, 26), 25),
        ("America/New_York", date(2026, 3, 8), 23),
        ("America/New_York", date(2025, 11, 2), 25),
    ],
)
async def test_the_first_and_last_instant_of_a_civil_day(sessions, http, zone, day, hours):
    """Local midnight opens the day, the next one belongs to the next day, in every source."""
    first, following = (
        datetime.combine(midnight, datetime.min.time(), ZoneInfo(zone)).astimezone(UTC)
        for midnight in (day, day + timedelta(days=1))
    )
    assert following - first == timedelta(hours=hours)
    edges = (first - MICROSECOND, first, following - MICROSECOND, following)
    for index, when in enumerate(edges):
        await manual(sessions, Decimal(40 + index), at=when, metric="muscle")
        await store(sessions, "body-fat", google("body-fat", f"f{index}", 20 + index, when))
        # The sample wins the tie; the Google weight reader is asked by itself below.
        await store(sessions, "weight", google("weight", f"w{index}", 70000 + index * 1000, when))
        await demo_weight(sessions, 80 + index, when, f"s{index}")
    metrics = (await http.body(end_date=str(day), days=1, timezone=zone))["metrics"]
    for metric, base in (("muscle", 40), ("body_fat", 20), ("weight", 80)):
        series = metrics[metric]
        assert [p["value"] for p in series["points"]] == [base + 1, base + 2], metric
        assert series["before"]["value"] == base
    async with sessions() as session:
        [weight, *_] = body_readers(DashboardSources(), BodyScope())
        window = await weight.window(session, first, following, 9)
    assert [group.value for group in window.groups] == [72.0, 71.0]
    profile = await http.profile(str(day), timezone=zone)
    assert {metric: shown(metrics[metric]) for metric in profile} == {
        metric: as_point(item) for metric, item in profile.items()
    }


async def test_an_unreadable_record_erases_no_valid_point(sessions, http):
    """The reviewer's case: five valid body-fat records, then one whose value is broken."""
    for days, value in ((40, 21.1), (30, 20.9), (20, 20.7), (10, 20.5), (3, 20.3)):
        await store(sessions, "body-fat", google("body-fat", f"d{days}", value, at(days)))
    await store(sessions, "body-fat", google("body-fat", "bad", "broken", at(1)))
    values = [21.1, 20.9, 20.7, 20.5, 20.3]
    bad = {
        "measured_at": f"{END - timedelta(days=1)}T12:00:00Z",
        "source": "Google",
        "origin": "device",
        "profile": None,
    }
    fat = (await http.body(end_date=str(END), days=60))["metrics"]["body_fat"]
    assert [p["value"] for p in fat["points"]] == values
    assert fat["unreadable"] == [bad]
    assert fat["before"] is None and not fat["truncated"]
    for offset in range(60):
        day = END - timedelta(days=offset)
        profile = (await http.profile(str(day))).get("body_fat")
        assert (profile is None) is (offset < 2 or offset > 40)
        assert shown(fat, day_end(day)) == as_point(profile), day
    # Valid and unreadable records before the window: both are said.
    short = (await http.body(end_date=str(END), days=1))["metrics"]["body_fat"]
    assert short["points"] == [] and short["before"]["value"] == 20.3
    assert short["unreadable"] == [bad] and shown(short) is None
    # A later valid record ends it and leaves the history in place.
    await store(sessions, "body-fat", google("body-fat", "new", 20.1, at(0)))
    fat = (await http.body(end_date=str(END), days=60))["metrics"]["body_fat"]
    assert [p["value"] for p in fat["points"]] == [*values, 20.1]
    assert fat["unreadable"] == [bad] and shown(fat)["value"] == 20.1


async def test_an_unreadable_record_names_the_older_value_the_profile_shows(sessions, http):
    await store(sessions, "height", google("height", "old", 1700, at(3)))
    await store(sessions, "height", google("height", "bad", "broken", at(1)))
    await manual(sessions, Decimal(160), at=at(5), metric="height")
    height = (await http.body(end_date=str(END), days=3))["metrics"]["height"]
    # The valid Google record is still the one before the window; the profile shows the manual.
    assert height["points"] == [] and height["before"]["value"] == 170.0
    [entry] = height["unreadable"]
    assert entry["profile"]["value"] == 160.0 and entry["profile"]["origin"] == "manual"
    assert entry["profile"] == as_point((await http.profile(str(END)))["height"])
    # A manual entry at the same instant is what the profile shows: nothing is unreadable.
    await manual(sessions, Decimal(161), at=at(1), metric="height")
    height = (await http.body(end_date=str(END), days=3))["metrics"]["height"]
    assert [p["value"] for p in height["points"]] == [161.0] and height["unreadable"] == []


async def test_what_precedes_a_full_window_is_not_counted(sessions, http):
    """The final reviewer's case: exactly ``point_limit`` heights in the window and an
    unreadable one immediately before it."""
    first = at(1, 0)
    async with sessions.begin() as session:
        await session.execute(
            insert(ManualMeasurement),
            [
                dict(metric="height", value=170, measured_at=first + timedelta(minutes=index))
                for index in range(POINT_LIMIT)
            ],
        )
    await store(sessions, "height", google("height", "bad", "broken", first - MICROSECOND))
    await store(sessions, "height", google("height", "old", 1690, at(4)))
    height = (await http.body(end_date=str(END), days=2))["metrics"]["height"]
    assert len(height["points"]) == POINT_LIMIT and not height["truncated"]
    [entry] = height["unreadable"]
    assert datetime.fromisoformat(entry["measured_at"]) == first - MICROSECOND
    assert entry["profile"] is None and height["before"]["value"] == 169.0
    # One more time inside the window counts, readable or not.
    await store(sessions, "height", google("height", "in", "broken", at(0, 20)))
    height = (await http.body(end_date=str(END), days=2))["metrics"]["height"]
    assert len(height["points"]) == POINT_LIMIT - 1 and len(height["unreadable"]) == 1
    assert height["truncated"] and height["before"] is None


async def test_unreadable_records_count_towards_the_bound(sessions):
    for days in range(6):
        value = "broken" if days % 2 else 1700 + days
        await store(sessions, "height", google("height", f"h{days}", value, at(days)))
    await manual(sessions, Decimal(150), at=at(8), metric="height")
    async with sessions() as session:
        readers = body_readers(DashboardSources(), BodyScope())
        series = (await body_series(session, at(9), at(-1, 0), readers, 3))["height"]
    assert [p.value for p in series.points] == pytest.approx([170.2, 170.0])
    assert [(u.record.measured_at, u.profile.value) for u in series.unreadable] == [(at(1), 150.0)]
    assert series.truncated and series.before is None


async def seed_every_rule(sessions):
    """Twelve days of every source, tie, conflict and exclusion the profile knows."""
    await store(sessions, "weight", google("weight", "w9", 80000, at(9, 10)))
    await store(sessions, "weight", google("weight", "w5", 71000, at(5, 8)))
    await store(
        sessions,
        "weight",
        google("weight", "w2a", 70000, at(2, 8)),
        google("weight", "w2b", 70500, at(2, 8)),
        google("weight", "w2c", 69000, at(2, 8), PHONE),
    )
    await store(sessions, "height", google("height", "h9", 1700, at(9)))
    await store(sessions, "height", google("height", "h4", 1710, at(4)))
    await store(sessions, "body-fat", google("body-fat", "f7", 20, at(7)))
    await store(sessions, "body-fat", google("body-fat", "f3", -1, at(3)))
    await store(sessions, "body-fat", google("body-fat", "f2", "broken", at(2)))
    await store(sessions, "body-fat", google("body-fat", "f1", 19, at(1, 23, 59)))
    await store(sessions, "body-fat", google("body-fat", "f1x", "broken", at(1, 23, 59)))
    await store(sessions, "body-fat", google("body-fat", "f0", "broken", at(0)))
    await manual(sessions, Decimal(25), at=at(8), metric="body_fat")
    await store(sessions, "height", google("height", "h2", "broken", at(2)))  # manual shows
    await manual(sessions, Decimal("70.75"), at=at(5, 8))  # ties Google: manual wins
    await manual(sessions, Decimal(172), at=at(4), metric="height")  # ties Google height
    await manual(sessions, Decimal(41), at=at(6), metric="muscle")
    await manual(sessions, Decimal(42), at=at(6), metric="muscle")  # a manual conflict
    await manual(sessions, Decimal(43), at=at(1), metric="muscle")
    flagged = await manual(sessions, Decimal(99), at=at(0, 1))
    async with sessions.begin() as session:
        await record_flag(session, flagged, "test", True, "synthetic")
    await ingest(sessions, quantity("BodyMass", "68", "kg", at(6, 7)))
    await ingest(sessions, quantity("BodyMass", "68.5", "kg", at(2, 8)))  # loses to Google
    await ingest(sessions, quantity("BodyMass", "69.5", "kg", at(1, 6)))
    await ingest(sessions, quantity("BodyMass", "98", "kg", at(0, 2)))
    async with sessions.begin() as session:
        await session.execute(
            update(Weight).where(Weight.kilograms == 98).values(is_quarantined=True)
        )
    await demo_weight(sessions, "72", at(3, 9), "d3")
    await demo_weight(sessions, "72.5", at(8, 9), "d8")


async def test_the_last_point_of_every_series_is_the_profile_of_its_end_date(sessions, http):
    await seed_every_rule(sessions)
    for offset in range(-1, 12):
        end = END - timedelta(days=offset)
        profile = await http.profile(str(end), "apple,google")
        for days in (1, 3):
            series = (await http.body("apple,google", end_date=str(end), days=days))["metrics"]
            for metric in METRICS:
                assert shown(series[metric]) == as_point(profile.get(metric)), (end, days, metric)


async def test_every_day_of_one_series_shows_that_days_profile(sessions, http):
    await seed_every_rule(sessions)
    before = await snapshot_of(sessions)
    series = (await http.body("apple,google", end_date=str(END), days=11))["metrics"]
    assert sum(len(item["points"]) for item in series.values()) > 10
    assert {metric: len(item["unreadable"]) for metric, item in series.items()} == {
        "height": 1,
        "weight": 0,
        "body_fat": 2,
        "muscle": 0,
    }
    for offset in range(12):
        day = END - timedelta(days=offset)
        stop = day_end(day)
        profile = await http.profile(str(day), "apple,google")
        for metric in METRICS:
            assert shown(series[metric], stop) == as_point(profile.get(metric)), (day, metric)
    assert await snapshot_of(sessions) == before  # read-only


async def snapshot_of(sessions):
    async with sessions() as session:
        return await snapshot(session)


async def test_the_bound_keeps_the_newest_points_and_drops_before(sessions):
    for index in range(5):
        await manual(sessions, Decimal(70 + index), at=at(4 - index))
    await manual(sessions, Decimal(60), at=at(9))
    async with sessions() as session:
        readers = body_readers(DashboardSources(), BodyScope())
        bounded = (await body_series(session, at(6), at(-1, 0), readers, 3))["weight"]
        whole = (await body_series(session, at(6), at(-1, 0), readers, 5))["weight"]
    assert [p.value for p in bounded.points] == [72.0, 73.0, 74.0]
    assert bounded.truncated and bounded.before is None
    assert [p.value for p in whole.points] == [70.0, 71.0, 72.0, 73.0, 74.0]
    assert not whole.truncated and whole.before is not None and whole.before.value == 60.0


async def test_thousands_of_entries_give_a_bounded_answer_from_fixed_queries(sessions, http):
    statements = []

    def trace(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    engine = sessions.kw["bind"].sync_engine
    counts = []
    for first, rows in ((0, 3), (3, 2500)):
        # Every 200 minutes over 347 days, all inside the year-long window.
        async with sessions.begin() as session:
            await session.execute(
                insert(ManualMeasurement),
                [
                    dict(
                        metric="weight",
                        value=Decimal(60) + Decimal(index) / 100,
                        measured_at=at(1, 0) - timedelta(minutes=200 * index),
                    )
                    for index in range(first, rows)
                ],
            )
        statements.clear()
        event.listen(engine, "before_cursor_execute", trace)
        try:
            response = await http("/api/dashboard/body", end_date=str(END), days=366)
        finally:
            event.remove(engine, "before_cursor_execute", trace)
        assert response.status_code == 200, response.text
        counts.append(len(statements))
    weight = response.json()["metrics"]["weight"]
    assert len(weight["points"]) == POINT_LIMIT and weight["truncated"]
    assert weight["before"] is None
    assert weight["points"][-1]["measured_at"] == f"{END - timedelta(days=1)}T00:00:00Z"
    assert len(response.content) < 200 * 4 * (POINT_LIMIT + 1)
    # The truncated metric skips its reads before the window; nothing grows with the rows.
    assert counts[1] <= counts[0] <= 28, counts


def row(index, value, days=0):
    """A Google weight ``index`` minutes before noon; a negative one makes no group."""
    return google("weight", f"r{days}-{index}", value, at(days) - timedelta(minutes=index))


async def weight_series(sessions, limit=3):
    """The weight series of the last three days, and the profile at its end."""
    async with sessions() as session:
        readers = body_readers(DashboardSources(), BodyScope())
        series = await body_series(session, at(2, 0), at(-1, 0), readers, limit)
        profile = await dashboard_profile(session, at(-1, 0), DashboardSources())
    return series["weight"], profile["weight"]


async def test_the_row_bound_keeps_what_is_newer_than_the_rows_it_leaves_out(sessions):
    # Limit 3 allows 4 groups of 4 rows: 16 rows. Two valid, 20 invalid, one valid behind them.
    await store(sessions, "weight", row(0, 70000), row(5, 71000))
    await store(sessions, "weight", *(row(i, -1) for i in range(10, 30)))
    await store(sessions, "weight", row(60, 72000))
    await manual(sessions, Decimal(73), at=at(0) - timedelta(minutes=3))
    await manual(sessions, Decimal(74), at=at(1))
    series, profile = await weight_series(sessions)
    assert [p.value for p in series.points] == [71.0, 73.0, 70.0]
    assert series.truncated and series.before is None
    assert series.points[-1].profile_item() == profile


@pytest.mark.parametrize("extra", [0, 1])
async def test_exactly_the_allowed_rows_are_read_whole_and_one_more_is_cut(sessions, extra):
    # Limit 3 allows 16 rows in the window: a valid one at each end, invalid ones between.
    oldest = 15 + extra
    await store(sessions, "weight", *(row(i, -1) for i in range(1, oldest)))
    await store(sessions, "weight", row(0, 70000), row(oldest, 71000), row(0, 69000, days=5))
    series, profile = await weight_series(sessions)
    assert [p.value for p in series.points] == ([70.0] if extra else [71.0, 70.0])
    assert series.truncated is bool(extra)
    assert (series.before and series.before.value) == (None if extra else 69.0)
    assert series.points[-1].profile_item() == profile


async def test_a_cut_source_never_hides_behind_an_unreadable_weight(sessions, monkeypatch):
    """The reviewer's case: the sample weight at 12 minutes has no finite value, and what the
    profile shows then is a Google weight behind the row bound."""
    unreadable = Decimal("NaN")
    if sessions.kw["bind"].dialect.name == "sqlite":  # it cannot store the value
        unreadable, finite = Decimal(666), dashboard_profile_module.finite_number
        monkeypatch.setattr(
            dashboard_profile_module,
            "finite_number",
            lambda value: None if value == unreadable else finite(value),
        )
    await store(sessions, "weight", row(0, 70000), *(row(i, -1) for i in range(10, 30)))
    await store(sessions, "weight", row(60, 72000))
    await demo_weight(sessions, unreadable, at(0) - timedelta(minutes=12), "nan")
    series, profile = await weight_series(sessions)
    assert series.truncated and series.points[-1].profile_item() == profile
    entries = [(point.measured_at, point) for point in series.points]
    entries += [(entry.record.measured_at, entry.profile) for entry in series.unreadable]
    async with sessions() as session:
        for when, says in entries:
            actual = await dashboard_profile(session, when + MICROSECOND, DashboardSources())
            assert (says and says.profile_item()) == actual.get("weight"), when
    # With every row read, the unreadable time is listed and names that Google weight.
    whole, _ = await weight_series(sessions, limit=10)
    [entry] = whole.unreadable
    assert entry.profile is not None and entry.profile.value == 72.0


async def test_the_row_bound_never_splits_the_rows_of_one_instant(sessions):
    # Rows 16 and 17 are one conflicting instant: it is left out, not shown as one value.
    await store(sessions, "weight", row(0, 70000), *(row(i, -1) for i in range(1, 15)))
    twin = google("weight", "twin", 80000, at(0) - timedelta(minutes=20))
    await store(sessions, "weight", row(20, 79000), twin)
    series, _ = await weight_series(sessions)
    assert [p.value for p in series.points] == [70.0] and series.truncated


async def test_the_last_point_is_the_profile_behind_more_invalid_rows_than_the_bound(sessions):
    await store(sessions, "weight", *(row(i, -1) for i in range(20)))
    await store(sessions, "weight", row(30, 70000), row(40, 71000))
    series, profile = await weight_series(sessions)
    assert [p.profile_item() for p in series.points] == [profile] and profile["value"] == 70.0
    assert series.truncated and series.before is None


async def test_only_invalid_rows_in_the_window_leave_the_point_before_it(sessions):
    await store(sessions, "weight", *(row(i, -1) for i in range(20)))
    # Before the window too, more invalid rows than the first read of ``before`` takes.
    await store(sessions, "weight", *(row(i, -1, days=5) for i in range(120)))
    await store(sessions, "weight", row(0, 69000, days=9))
    series, profile = await weight_series(sessions)
    assert series.points == [] and not series.truncated
    assert series.before is not None and series.before.profile_item() == profile
    assert profile["value"] == 69.0


@pytest.mark.parametrize(
    "params",
    [
        {"days": 0},
        {"days": 367},
        {"days": "many"},
        {"end_date": "2026-10-02"},
        {"end_date": "2026-13-01"},
        {"timezone": "Mars/Base"},
        {"end_date": "0001-01-01", "days": 2},
    ],
)
async def test_parameters_are_checked_as_the_dashboard_checks_them(http, params):
    response = await http("/api/dashboard/body", **params)
    assert response.status_code == 422
    assert "input" not in response.text


async def test_the_longest_window_is_accepted(http):
    data = await http.body(end_date=str(END), days=366)
    assert data["start_date"] == str(END - timedelta(days=365))


def test_the_series_needs_the_same_login_as_its_neighbours(monkeypatch):
    from fastapi.testclient import TestClient

    application = build(monkeypatch)
    http = TestClient(application, base_url=BASE)
    for path in ("/api/dashboard/body", "/api/dashboard/measurements"):
        response = http.get(path)
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"


async def test_apple_conflicts_are_explicit_in_profile_series_and_prior_point(sessions, http):
    await ingest(
        sessions,
        quantity("BodyMass", "40", "kg", at(1)),
        quantity("BodyMass", "50", "kg", at(1)),
        quantity("BodyMass", "60", "kg", at(1)),
    )
    profile = (await http.profile(str(END), "apple,google"))["weight"]
    assert profile["value"] is None
    assert profile["uncertainties"] == ["conflicting_values"]
    series = (await http.body("apple,google", end_date=str(END), days=2))["metrics"]["weight"]
    [point] = series["points"]
    assert point == {key: value for key, value in profile.items() if key != "metric"}
    short = (await http.body("apple,google", end_date=str(END), days=1))["metrics"]["weight"]
    assert short["before"] == point


async def test_an_apple_conflict_cut_by_a_page_is_still_a_conflict(sessions, monkeypatch, http):
    monkeypatch.setattr(rows_by_instant, "FIRST_PAGE", 1)
    monkeypatch.setattr(rows_by_instant, "PAGE_GROWTH", 2)
    await ingest(
        sessions,
        quantity("BodyMass", "39", "kg", at(2)),
        quantity("BodyMass", "40", "kg", at(1)),
        quantity("BodyMass", "40", "kg", at(1), source="Synthetic scale"),
        quantity("BodyMass", "50", "kg", at(1)),
        quantity("BodyMass", "-5", "kg", at(0)),
    )
    profile = (await http.profile(str(END), "apple,google"))["weight"]
    assert profile["value"] is None and profile["uncertainties"] == ["conflicting_values"]
    earlier = (await http.profile(str(END - timedelta(days=2)), "apple,google"))["weight"]
    assert earlier["value"] == 39


async def test_negative_apple_weights_do_not_hide_or_conflict_with_valid_values(sessions, http):
    await ingest(
        sessions,
        quantity("BodyMass", "40", "kg", at(1)),
        quantity("BodyMass", "-5", "kg", at(1)),
        quantity("BodyMass", "-6", "kg", at(0)),
    )
    profile = (await http.profile(str(END), "apple,google"))["weight"]
    assert profile["value"] == 40
    series = (await http.body("apple,google", end_date=str(END), days=2))["metrics"]["weight"]
    [point] = series["points"]
    assert point["value"] == 40 and point["uncertainties"] == []
    assert point["measured_at"] == profile["measured_at"]


async def test_apple_duplicates_collapse_only_within_their_own_instant(sessions, http):
    await ingest(
        sessions,
        quantity("BodyMass", "40", "kg", at(1, 8)),
        quantity("BodyMass", "50", "kg", at(1, 8)),
        quantity("BodyMass", "40", "kg", at(1, 9)),
        quantity("BodyMass", "40", "kg", at(1, 9), source="Synthetic scale"),
        quantity("BodyMass", "40", "kg", at(1, 10)),
    )
    weight = (await http.body("apple,google", end_date=str(END), days=2))["metrics"]["weight"]
    assert [(p["value"], p["uncertainties"]) for p in weight["points"]] == [
        (None, ["conflicting_values"]),
        (40, []),
        (40, []),
    ]
    assert [point["measured_at"] for point in weight["points"]] == [
        at(1, hour).isoformat().replace("+00:00", "Z") for hour in (8, 9, 10)
    ]
    profile = (await http.profile(str(END), "apple,google"))["weight"]
    assert profile["value"] == 40
    assert profile["measured_at"] == weight["points"][-1]["measured_at"]
