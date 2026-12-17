"""The built-in Apple reader participates in the normal dashboard and Umay reads."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from apple_norm_records import quantity, sleep, workout
from identity_records import HEART, STEPS, fitbit, iso, phone, steps, store
from sqlalchemy import func, select, text
from test_apple_readers import BAND, ingest

from app.api.dashboard import place_workouts
from app.core.config import Settings
from app.core.plugin_sdk import (
    ArchiveReaders,
    DailyRead,
    DailyValue,
    HeartRead,
    LegacySourceBinding,
)
from app.core.provider_scope import STATIC_READS
from app.core.providers import APPLE, GARMIN, GOOGLE, HEALTH_KIT
from app.google_health.data_types import REGISTRY
from app.models.apple import AppleRawRecord
from app.models.health import Steps
from app.models.state import RawHealthData
from app.services.dashboard_views import active_readers
from app.services.dashboard_views.dashboard import dashboard_data
from app.services.dashboard_views.dashboard_history import HistoryReading, history_data
from app.services.dashboard_views.dashboard_workouts import list_workouts
from app.services.identities import Policy, source_precedence
from app.services.identities.analytics_views import view_select
from app.services.readers import DashboardQuery
from app.services.readers.plugin_reading import BoundReader, PluginReaders
from app.services.umay.codex_chat_thread import HEALTH_TOOL, chat_thread_params
from app.services.umay.codex_health import read_health
from app.services.umay.health_transfer import describe_result
from app.services.umay.plugin_capabilities import APPLE_ARCHIVE_DEFINITION, EMPTY

DAY = date(2042, 11, 14)
ZONE = ZoneInfo("UTC")


def at(hour, minute=0, second=0):
    return datetime(2042, 11, 14, hour, minute, second, tzinfo=UTC)


def config(selection="apple", **values):
    return Settings(_env_file=None, app_env="test", healthos_sources=selection, **values)


@pytest.mark.parametrize("selection", ["google", "google,apple"])
@pytest.mark.parametrize("order", ["FITBIT,GARMIN,HEALTH_KIT", "GARMIN,FITBIT,HEALTH_KIT"])
def test_policy_uses_the_supplied_settings_even_when_they_differ_from_global(
    monkeypatch, selection, order
):
    global_settings = config("google", source_precedence_health="FITBIT,GARMIN,HEALTH_KIT")
    monkeypatch.setattr(source_precedence, "get_settings", lambda: global_settings)
    supplied = config(selection, source_precedence_health=order, source_precedence_activity=order)
    expected = tuple(order.split(","))
    assert active_readers.read_policy(None).health == ("FITBIT", "GARMIN", "HEALTH_KIT")
    policy = active_readers.read_policy(supplied)
    assert policy.health == policy.activity == expected


def relayed_band():
    source = phone("com.example.fixture.orchard")
    source["device"] = {"displayName": BAND, "formFactor": "WATCH"}
    return source


async def board(sessions, settings):
    async with sessions() as session:
        return await dashboard_data(
            session, query=DashboardQuery(DAY, 1, ZONE.key), settings=settings
        )


@pytest.mark.parametrize("enabled_first", [False, True])
async def test_selection_covers_dashboard_chart_history_workouts_and_cache(sessions, enabled_first):
    await ingest(
        sessions,
        quantity("StepCount", 387, "count", at(8), at(9), source=BAND),
        quantity("RestingHeartRate", 49, "count/min", at(6), source=BAND),
        sleep("AsleepCore", at(1), at(6), source=BAND),
        quantity("HeartRate", 70, "count/min", at(9), source=BAND),
        workout("Running", at(17), at(17, 29), source=BAND),
    )
    async with sessions() as session:
        for enabled in (enabled_first, not enabled_first, enabled_first):
            settings = config("apple" if enabled else "none")
            data = await board(sessions, settings)
            day = data["days"][0]
            assert day["steps"] == (387 if enabled else None)
            assert day["resting_bpm"] == (49 if enabled else None)
            assert day["sleep_seconds"] == (18000 if enabled else None)
            assert data["charts"]["steps"][8] == (387 if enabled else None)
            assert data["charts"]["heart_rate"][9] == (70 if enabled else None)
            if enabled:
                assert day["sources"]["steps"]["provider"] == APPLE
            history = await history_data(
                session, "steps", 1, ZONE.key, DAY, reading=HistoryReading(settings=settings)
            )
            assert history["earliest_date"] == (DAY if enabled else None)
            assert history["days"][0]["value"] == day["steps"]
            workouts = await list_workouts(session, DAY, ZONE, settings=settings)
            assert [row["provider"] for row in workouts] == ([APPLE] if enabled else [])


async def test_day_relay_wins_tied_code_and_setting_changes_platform(sessions, clock, monkeypatch):
    clock.now = at(23)
    await store(
        sessions,
        STEPS,
        steps(419, at(7), source=relayed_band()),
        steps(227, at(7), source=fitbit("Fixture Air")),
    )
    await ingest(sessions, quantity("StepCount", 713, "count", at(7), at(8), source=BAND))
    async with sessions.begin() as session:
        session.add(
            Steps(
                provider=GARMIN,
                google_data_point_id="fixture:garmin:steps",
                source_record_id=f"steps:{DAY.isoformat()}",
                start_time=at(0),
                end_time=at(23, 59),
                count=517,
            )
        )
    default = (await board(sessions, config()))["days"][0]
    assert default["steps"] == 227
    assert [item["provider"] for item in default["sources"]["steps"]["alternatives"]] == [
        GARMIN,
        GOOGLE,
        APPLE,
    ]
    assert default["sources"]["steps"]["source"] == "FITBIT"
    monkeypatch.setenv("SOURCE_PRECEDENCE_HEALTH", "HEALTH_KIT,FITBIT,GARMIN")
    selected = await board(sessions, config())
    day = selected["days"][0]
    assert day["steps"] == 419 and selected["charts"]["steps"][7] == 419
    assert day["sources"]["steps"]["provider"] == GOOGLE
    assert [(r["provider"], r["value"]) for r in day["sources"]["steps"]["alternatives"]] == [
        (APPLE, 713),
        (GOOGLE, 227),
        (GARMIN, 517),
    ]
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AppleRawRecord)) == 1
        assert await session.scalar(select(func.count()).select_from(RawHealthData)) == 2


async def test_relay_owns_its_minute_and_apple_fills_only_gaps(sessions, clock):
    clock.now = at(23)
    await store(
        sessions,
        HEART,
        {
            "dataSource": relayed_band(),
            "heartRate": {"sampleTime": {"physicalTime": iso(at(9))}, "beatsPerMinute": 63},
        },
        {
            "dataSource": relayed_band(),
            "heartRate": {"sampleTime": {"physicalTime": iso(at(9, 0, 20))}, "beatsPerMinute": 69},
        },
    )
    await ingest(
        sessions,
        quantity("HeartRate", 103, "count/min", at(9, 0, 30), source=BAND),
        quantity("HeartRate", 75, "count/min", at(10), source=BAND),
    )
    data = await board(sessions, config())
    assert data["charts"]["heart_rate"][9:11] == [66, 75]
    detail = data["charts"]["sources"]["heart_rate"]
    assert detail["source"] == HEALTH_KIT and detail["minutes_by_source"] == {HEALTH_KIT: 2}


@pytest.mark.parametrize("bpms", [(60, 100), (100, 60)])
@pytest.mark.parametrize("extra", ["apple", "plugin"])
async def test_another_reader_keeps_all_google_samples_in_the_winning_hour(
    sessions, clock, monkeypatch, bpms, extra
):
    clock.now = at(23)
    await store(
        sessions,
        HEART,
        *(
            {
                "dataSource": fitbit(f"Fixture Band {index}"),
                "heartRate": {"sampleTime": {"physicalTime": iso(at(9))}, "beatsPerMinute": bpm},
            }
            for index, bpm in enumerate(bpms)
        ),
    )
    settings = config("google,apple" if extra == "apple" else "google")
    before = (await board(sessions, settings))["charts"]["heart_rate"]
    assert before == [None] * 9 + [80] + [None] * 14

    if extra == "apple":
        await ingest(sessions, quantity("HeartRate", 90, "count/min", at(10)))
    else:

        async def heart(_call, _window):
            return HeartRead([(at(10), 90, "SYNTHETIC_SENSOR")], "SYNTHETIC_SENSOR")

        binding = LegacySourceBinding(
            "example.synthetic", "EXAMPLE", "synthetic:", "SYNTHETIC_SENSOR"
        )
        reader = BoundReader(binding, object(), ArchiveReaders("synthetic", heart_rate=heart))
        snapshot = active_readers.ReadSnapshot(PluginReaders([reader]), frozenset(), object())
        monkeypatch.setattr(active_readers, "current_readers", lambda: snapshot)

    after = (await board(sessions, settings))["charts"]["heart_rate"]
    assert after == before[:10] + [90] + before[11:]


async def test_apple_keeps_its_samples_when_it_wins_a_shared_minute(sessions, clock):
    clock.now = at(23)
    await ingest(
        sessions,
        quantity("HeartRate", 72, "count/min", at(9), source=BAND),
        quantity("HeartRate", 80, "count/min", at(9, 0, 20), source=BAND),
        quantity("HeartRate", 72, "count/min", at(9), source="Fixture Spare Watch"),
    )
    settings = config("google,apple", source_precedence_health="HEALTH_KIT,FITBIT,GARMIN")
    before = (await board(sessions, settings))["charts"]["heart_rate"]
    assert before[9] == 76
    await store(
        sessions,
        HEART,
        {
            "dataSource": fitbit("Fixture Band"),
            "heartRate": {"sampleTime": {"physicalTime": iso(at(9))}, "beatsPerMinute": 100},
        },
    )
    assert (await board(sessions, settings))["charts"]["heart_rate"] == before


def workout_row(source, provider, identifier, start, end):
    return dict(
        source_code=source,
        provider=provider,
        id=identifier,
        exercise_type="Fixture running",
        start_time=start,
        end_time=end,
    )


@pytest.mark.parametrize("include_relay", [False, True])
def test_activity_configuration_and_relay_folding_share_the_same_holder(monkeypatch, include_relay):
    def rows():
        values = [
            workout_row(GARMIN, GARMIN, "g", at(17), at(17, 40)),
            workout_row(HEALTH_KIT, APPLE, "a", at(17, 2), at(17, 34)),
        ]
        if include_relay:
            values.append(workout_row(HEALTH_KIT, GOOGLE, "r", at(17), at(17, 30)))
        return values

    first = place_workouts(rows(), Policy.from_settings(config()))
    assert [row["id"] for row in first if row["priority"] == "primary"] == ["g"]
    assert first[1]["group"] == "g"
    monkeypatch.setenv("SOURCE_PRECEDENCE_ACTIVITY", "HEALTH_KIT,FITBIT,GARMIN")
    flipped = place_workouts(rows(), Policy.from_settings(config()))
    winner = next(row for row in flipped if row["priority"] == "primary")
    assert winner["id"] == ("r" if include_relay else "a")
    assert all(row["group"] == winner["id"] for row in flipped if row is not winner)
    assert len(winner["alternatives"]) == len(flipped) - 1


async def test_monthly_list_keeps_relay_copy_alternative_and_unrelated_apple(sessions, clock):
    clock.now = at(23)
    await store(
        sessions,
        REGISTRY["exercise"],
        {
            "dataSource": relayed_band(),
            "exercise": {
                "exerciseType": "RUNNING",
                "interval": {"startTime": iso(at(17)), "endTime": iso(at(17, 33))},
            },
        },
    )
    await ingest(
        sessions,
        workout("Running", at(17), at(17, 32), source=BAND),
        workout("Cycling", at(17, 30), at(18, 17), source=BAND),
    )
    async with sessions() as session:
        rows = await list_workouts(session, DAY, ZONE, settings=config())
        assert await session.scalar(select(func.count()).select_from(AppleRawRecord)) == 2
    by_type = {item["exercise_type"]: item for item in rows}
    google, apple, cycle = (by_type[name] for name in ("RUNNING", "Running", "Cycling"))
    assert google["priority"] == cycle["priority"] == "primary"
    assert apple["priority"] == "secondary" and apple["group"] == google["id"]
    assert [item["provider"] for item in google["alternatives"]] == [APPLE]


async def test_direct_apple_steps_are_in_daily_values_only(sessions, monkeypatch, time_machine):
    """Update this documented read scope and its reference pages together if support expands."""
    time_machine.move_to(at(23), tick=False)
    settings = config()
    monkeypatch.setattr("app.services.providers.ingestion_readers.get_settings", lambda: settings)
    step_count = 157
    await ingest(
        sessions,
        quantity("StepCount", step_count, "count", at(8), at(9), source="Synthetic Orchard Source"),
    )

    dashboard_day = (await board(sessions, settings))["days"][0]
    assert dashboard_day["steps"] == step_count
    assert dashboard_day["sources"]["steps"]["provider"] == APPLE
    async with sessions() as session:
        assert (await session.execute(text(view_select("steps")))).all() == []

    bounds = {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "timezone": ZONE.key}
    inventory = await read_health(sessions, {"action": "inventory", "timezone": ZONE.key})
    records = await read_health(sessions, {"action": "records", "data_type": "steps", **bounds})
    daily = await read_health(sessions, {"action": "daily", **bounds}, settings=settings)
    assert inventory["streams"] == []
    assert records["records"] == []
    assert daily["days"][0]["steps"] == step_count
    cached = daily["derived"]["days"][0]["result"]
    assert [(row["provider"], row["value"]) for row in cached["streams"]] == [(APPLE, step_count)]
    assert (
        cached["selected"]["steps"]["evidence"]["digest"]
        == (daily["days"][0]["selection"]["steps"]["evidence"]["digest"])
    )
    dashboard_scope, derived_scope = daily["provider_scope"]["parts"]
    assert (
        dashboard_scope["surface"] == "dashboard_daily" and "apple" in dashboard_scope["included"]
    )
    assert derived_scope["surface"] == "derived_daily" and "apple" in derived_scope["included"]
    for part, surface in (
        (inventory["provider_scope"]["parts"][0], "archive_inventory"),
        (records["provider_scope"]["parts"][0], "archive_records"),
    ):
        assert part["surface"] == surface
        assert "apple" not in part["included"]
        assert {"provider": "apple", "reason": "not_read_by_surface"} in part["excluded"]
    assert "apple" not in STATIC_READS["analytics_views"]
    marked = {"archive_protocol": "bounded/1", "provider": "apple"}
    inventory = await read_health(sessions, {"action": "inventory", **marked})
    records = await read_health(
        sessions, {"action": "records", "data_type": "steps", **marked, **bounds}
    )
    (stream,) = inventory["streams"]
    (record,) = records["records"]
    assert stream["provider"] == record["provider"] == "apple"
    assert stream["data_type"] == record["data_type"] == "HKQuantityTypeIdentifierStepCount"
    assert record["payload"]["value"] == str(step_count)
    async with sessions() as session:
        raw = (await session.scalars(select(AppleRawRecord))).one()
    assert record["evidence_id"] == f"raw.apple.{raw.id}.{raw.body_sha256}"
    assert all(
        result["provider_scope"]["parts"][0]["included"] == ["apple"]
        for result in (inventory, records)
    )


async def test_umay_apple_definition_and_actual_built_in_daily_read(
    sessions, monkeypatch, time_machine
):
    time_machine.move_to(at(23), tick=False)
    settings = config()
    monkeypatch.setattr("app.services.providers.ingestion_readers.get_settings", lambda: settings)
    await ingest(sessions, quantity("HeartRateVariabilitySDNN", 41, "ms", at(7), source=BAND))
    arguments = {"action": "daily", "start_date": DAY.isoformat(), "end_date": DAY.isoformat()}
    result = await read_health(sessions, arguments, settings=settings)
    assert result["days"][0]["hrv_ms"] == 41
    assert result["days"][0]["hrv_definition"] == "SDNN"
    assert result["days"][0]["sources"]["hrv_ms"]["provider"] == APPLE
    receipt = describe_result(arguments, result, True)
    assert "days[].hrv_definition" in receipt["fields"]
    assert "SDNN" not in repr(receipt)
    assert "SDNN" in APPLE_ARCHIVE_DEFINITION and "HEALTH_KIT" in APPLE_ARCHIVE_DEFINITION
    assert APPLE_ARCHIVE_DEFINITION in HEALTH_TOOL["description"]
    assert chat_thread_params(EMPTY)["dynamicTools"] == [HEALTH_TOOL]


async def test_health_setting_changes_winning_minute_with_apple_and_fitbit(
    sessions, clock, monkeypatch
):
    clock.now = at(23)
    await store(
        sessions,
        HEART,
        {
            "dataSource": fitbit("Fixture Sport Band"),
            "heartRate": {"sampleTime": {"physicalTime": iso(at(9))}, "beatsPerMinute": 61},
        },
    )
    await ingest(sessions, quantity("HeartRate", 77, "count/min", at(9, 0, 14), source=BAND))
    result = await board(sessions, config())
    assert result["charts"]["heart_rate"][9] == 61
    monkeypatch.setenv("SOURCE_PRECEDENCE_HEALTH", "HEALTH_KIT,FITBIT,GARMIN")
    result = await board(sessions, config())
    assert result["charts"]["heart_rate"][9] == 77
    assert result["charts"]["sources"]["heart_rate"]["minutes_by_source"] == {HEALTH_KIT: 1}


@pytest.mark.parametrize("reverse", [False, True])
def test_apple_workout_does_not_connect_disjoint_higher_priority_workouts(reverse):
    rows = [
        workout_row(GARMIN, GARMIN, "g", at(10), at(10, 30)),
        workout_row("FITBIT", GOOGLE, "f", at(11), at(11, 30)),
        workout_row(HEALTH_KIT, APPLE, "a", at(10, 20), at(11, 10)),
    ]
    if reverse:
        rows.reverse()
    placed = place_workouts(rows, Policy.from_settings(config()))
    assert {row["id"]: (row["priority"], row["group"]) for row in placed} == {
        "g": ("primary", None),
        "f": ("primary", None),
        "a": ("secondary", "g"),
    }


def test_relay_match_keeps_its_direct_holder_when_garmin_misses_the_apple_copy():
    rows = [
        workout_row(GARMIN, GARMIN, "g", at(10), at(10, 30)),
        workout_row(HEALTH_KIT, GOOGLE, "r", at(10, 20), at(11, 20)),
        workout_row(HEALTH_KIT, APPLE, "a", at(10, 50), at(11, 20)),
    ]
    placed = place_workouts(rows, Policy.from_settings(config()))
    assert {row["id"]: (row["priority"], row["group"]) for row in placed} == {
        "g": ("primary", None),
        "r": ("primary", None),
        "a": ("secondary", "r"),
    }


async def test_dashboard_carries_hrv_definitions_for_winner_and_alternative(sessions, clock):
    clock.now = at(23)
    await store(
        sessions,
        REGISTRY["daily-heart-rate-variability"],
        {
            "dataSource": fitbit("Fixture HRV band"),
            "dailyHeartRateVariability": {
                "date": DAY.isoformat(),
                "rootMeanSquareOfSuccessiveDifferencesMilliseconds": 40,
            },
        },
    )
    off = config("google")
    before = await board(sessions, off)
    await ingest(sessions, quantity("HeartRateVariabilitySDNN", "0.05", "s", at(7), source=BAND))
    assert await board(sessions, off) == before
    assert (before["days"][0]["hrv_ms"], before["days"][0]["hrv_definition"]) == (40, "RMSSD")
    with_apple = (await board(sessions, config("google,apple")))["days"][0]
    assert (with_apple["hrv_ms"], with_apple["hrv_definition"]) == (40, "RMSSD")
    (alternative,) = with_apple["sources"]["hrv_ms"]["alternatives"]
    assert (alternative["provider"], alternative["value"], alternative["hrv_definition"]) == (
        APPLE,
        50,
        "SDNN",
    )
    prefer_apple = config("google,apple", source_precedence_health="HEALTH_KIT,FITBIT,GARMIN")
    apple_wins = (await board(sessions, prefer_apple))["days"][0]
    assert (apple_wins["hrv_ms"], apple_wins["hrv_definition"]) == (50, "SDNN")
    (alternative,) = apple_wins["sources"]["hrv_ms"]["alternatives"]
    assert (alternative["value"], alternative["hrv_definition"]) == (40, "RMSSD")


async def test_plugin_hrv_definition_is_unknown_when_selected_or_alternative(
    sessions, clock, monkeypatch
):
    clock.now = at(23)
    source, provider = "SYNTHETIC_SENSOR", "EXAMPLE"

    async def daily(_call, _window):
        return [DailyRead({DAY: {"hrv_ms": DailyValue(19, source, provider)}})]

    binding = LegacySourceBinding("example.synthetic", provider, "synthetic:", source)
    reader = BoundReader(binding, object(), ArchiveReaders("synthetic", daily=daily))
    snapshot = active_readers.ReadSnapshot(PluginReaders([reader]), frozenset(), object())
    monkeypatch.setattr(active_readers, "current_readers", lambda: snapshot)
    await ingest(sessions, quantity("HeartRateVariabilitySDNN", 31, "ms", at(7)))
    prefer_plugin = config(source_precedence_health=f"{source},HEALTH_KIT")
    selected = (await board(sessions, prefer_plugin))["days"][0]
    assert (selected["hrv_ms"], selected["hrv_definition"]) == (19, None)
    (alternative,) = selected["sources"]["hrv_ms"]["alternatives"]
    assert (alternative["value"], alternative["hrv_definition"]) == (31, "SDNN")

    prefer_apple = config(source_precedence_health=f"HEALTH_KIT,{source}")
    selected = (await board(sessions, prefer_apple))["days"][0]
    assert (selected["hrv_ms"], selected["hrv_definition"]) == (31, "SDNN")
    (alternative,) = selected["sources"]["hrv_ms"]["alternatives"]
    assert (alternative["value"], alternative["hrv_definition"]) == (19, None)
