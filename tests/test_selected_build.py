"""Private selected-day evidence before cache activation."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from apple_norm_records import quantity
from apple_norm_records import sleep as apple_sleep
from derived_records import manual, sleep, steps, store, summary
from garmin_records import daily_steps, daily_summary, heart_rate, store_page
from sqlalchemy import event, insert, literal_column, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession
from test_apple_readers import at as apple_at
from test_apple_readers import ingest
from test_apple_step_buckets import ORDINARY, _read, _send
from test_eligibility import DAY as ELIGIBILITY_DAY
from test_eligibility import seed as seed_eligibility
from test_host_health_read import DAY, NOW, apple_raw_id, at, google_raw_id, host_read, settings

from app.core.plugin_evidence_codec import evidence_for
from app.core.providers import APPLE, DEMO, GARMIN, GOOGLE
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.health import RestingHeartRate, SleepSession, Steps
from app.models.state import RawHealthData
from app.services.archive import record_flag
from app.services.dashboard_views import active_readers, selected_read
from app.services.dashboard_views.selected_build import selected_build_context
from app.services.dashboard_views.sleep_sessions import (
    SleepChoiceQuery,
    choose_main_sleep,
    sleep_view,
)
from app.services.interpretation import canonical_daily, derived, google_daily_readers
from app.services.interpretation.canonical_daily import canonical_day
from app.services.interpretation.canonical_types import prepared_day_inputs
from app.services.interpretation.interpretation_inputs import BudgetError
from app.services.providers import apple_sleep as apple_sleep_reader
from app.services.providers import ingestion_readers
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers import (
    DailyInputBudget,
    DailyInputPreparation,
    DashboardQuery,
    PluginReaders,
)

RESTING = "daily-resting-heart-rate"


async def test_candidate_day_preserves_conflicts_and_contributor_ids(sessions, clock):
    await store(sessions, RESTING, summary(RESTING, "first", DAY, beatsPerMinute=61))
    clock.advance(minutes=1)
    await store(sessions, RESTING, summary(RESTING, "second", DAY, beatsPerMinute=57))
    # An unparseable value leaves the second FITBIT candidate in place.
    await store(sessions, RESTING, summary(RESTING, "unparsed", DAY, beatsPerMinute="invalid"))
    deleted = summary(RESTING, "deleted", DAY, beatsPerMinute=73)
    await store(sessions, RESTING, deleted)
    await ingest(
        sessions,
        quantity("HeartRateVariabilitySDNN", "0.04", "s", at(8)),
        quantity("HeartRateVariabilitySDNN", "0.06", "s", at(9)),
    )
    await store_page(sessions, "steps", [daily_steps(DAY, steps=5700)], NOW)
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.google_data_point_id == deleted["name"])
            .values(source_deleted_at=NOW)
        )
        await normalize_window(session, DAY, DAY)
        session.add(
            RestingHeartRate(
                google_data_point_id="synthetic-projection",
                source_record_id=f"resting-heart-rate:{DAY}",
                provider=GARMIN,
                timestamp=at(10),
                bpm=66,
            )
        )
    async with sessions() as session:
        context = selected_build_context(settings())
        result = await context.build(session, DAY, "UTC")
        legacy = await canonical_day(session, DAY, "UTC")
        raw = {
            row.google_data_point_id.rsplit("/", 1)[-1]: google_raw_id(row)
            for row in await session.scalars(select(RawHealthData))
        }
        apple = tuple(
            sorted(apple_raw_id(row) for row in await session.scalars(select(AppleRawRecord)))
        )

    assert result.selection_key == context.selection_key
    resting = result.selected["resting_bpm"]
    assert resting.selected.provider == GOOGLE
    assert (resting.value, resting.rival_records, resting.evidence) == (
        57,
        1,
        evidence_for((raw["second"],)),
    )
    assert [(item.provider, item.value) for item in resting.alternatives] == [(GARMIN, 66)]
    google = next(row for row in result.streams if row.provider == GOOGLE)
    assert (google.state, google.value, google.uncertainties) == (
        "conflict",
        None,
        ["conflicting_values", "missing_observations"],
    )
    for observation in google.observations:
        assert observation.evidence_id == raw[observation.record.rsplit("/", 1)[-1]]
    assert deleted["name"] not in {item.record for item in google.observations}
    assert legacy["streams"][0]["state"] == "conflict"
    assert all("evidence_id" not in row for row in legacy["streams"][0]["observations"])
    assert result.selected["steps"].evidence.ids[0].startswith("raw.garmin.")
    hrv = result.selected["hrv_ms"]
    assert (hrv.value, hrv.definition, hrv.evidence) == (50, "SDNN", evidence_for(apple))
    (stream,) = [row for row in result.streams if row.provider == APPLE]
    (observation,) = stream.observations
    assert (stream.value, observation.value, stream.time_basis) == (50, 50, "civil_day_samples")
    assert observation.evidence == hrv.evidence
    assert observation.evidence_members == apple
    assert observation.evidence_id is None
    projection = next(
        row for row in result.streams if row.provider == GARMIN and row.metric == "resting_bpm"
    )
    assert projection.observations[0].evidence_id.startswith("projection.garmin.")
    assert result.selected["spo2"].value is None and result.selected["spo2"].evidence.count == 0
    assert result.input_rows == 11  # Four Google, four Apple, three Garmin inputs.
    assert result.input_bytes > 0


async def test_candidate_main_sleep_matches_choice_and_total(sessions):
    await store(
        sessions,
        "sleep",
        sleep("night", start=at(0) - timedelta(hours=2), end=at(4)),
        sleep("daytime", start=at(12), end=at(14)),
    )
    await ingest(sessions, apple_sleep("AsleepCore", at(6), at(9)))
    configured = settings()
    query = DashboardQuery(DAY, 1, "UTC")
    context = selected_build_context(configured)
    plugin, _ = await host_read(sessions, "sleep_sessions")
    async with sessions.begin() as session:
        rule = await context.build(session, DAY, "UTC")
        view = (await sleep_view(session, query=query, settings=configured))["days"][0]
        additional = next(row["key"] for row in view["sessions"] if row["role"] == "additional")
        assert rule.sleep.main_session_key == view["sessions"][0]["key"]
        assert rule.sleep.main_by == "rule"
        await choose_main_sleep(
            session, query=SleepChoiceQuery(DAY, "UTC", additional, "main"), settings=configured
        )
        user = await context.build(session, DAY, "UTC")
        await choose_main_sleep(
            session, query=SleepChoiceQuery(DAY, "UTC", additional, "auto"), settings=configured
        )
        reset = await context.build(session, DAY, "UTC")

    assert user.sleep.state == "listed" and user.sleep.main_by == "user"
    assert user.sleep.main_session_key == additional and not user.sleep.choice_stale
    assert rule.sleep == reset.sleep
    assert len({row.key for row in user.sleep.sessions}) == 2
    assert {row.session_id for row in user.sleep.sessions} == {
        row["session_id"] for row in plugin["rows"]
    }
    assert all(
        row.key.startswith("sleep.") and row.session_id.startswith("s.")
        for row in user.sleep.sessions
    )
    assert {row.key: row.role for row in user.sleep.sessions}[additional] == "main"
    selected = user.selected["sleep_seconds"]
    assert user.sleep.total_seconds == selected.value == view["total_seconds"] == 28800
    assert [(item.provider, item.value) for item in selected.alternatives] == [(APPLE, 10800)]
    assert selected.evidence == evidence_for(
        key for row in user.sleep.sessions for key in row.evidence.ids
    )
    assert all(row.evidence.digest != selected.evidence.digest for row in user.sleep.sessions)


async def test_build_reads_core_once_without_plugin_callbacks(sessions, monkeypatch):
    end = at(0) + timedelta(minutes=5)
    fixture = steps("across-midnight", 200, start=at(0) - timedelta(minutes=5), end=end)
    await store(sessions, "steps", fixture)
    calls = []

    async def unavailable(*args, **kwargs):
        raise AssertionError("plugin call during private day build")

    monkeypatch.setattr(PluginReaders, "daily_observations", unavailable)
    monkeypatch.setattr(active_readers, "current_readers", unavailable)
    archive = ingestion_readers.GOOGLE_ARCHIVE

    async def traced(*args, **kwargs):
        calls.append("google")
        return await archive.traced_daily(*args, **kwargs)

    monkeypatch.setattr(
        ingestion_readers,
        "ARCHIVES",
        (replace(archive, traced_daily=traced), *ingestion_readers.ARCHIVES[1:]),
    )
    collected = selected_read.collect_days

    async def collect(*args, **kwargs):
        calls.append("collection")
        return await collected(*args, **kwargs)

    monkeypatch.setattr(selected_read, "collect_days", collect)
    context = selected_build_context(settings(apple=False))
    budget = DailyInputBudget(1, 16 * 1024 * 1024)
    async with sessions() as session:
        with pytest.raises(BudgetError, match="input_budget_exceeded"):
            await context.build(session, DAY, "UTC", budget=DailyInputBudget(50_000, 1))
        assert calls == []  # Refuse before the traced payload reader starts.
        candidate = await context.build(session, DAY, "UTC", budget=budget)
        assert calls == ["collection", "google"]
        before = await context.build(session, DAY - timedelta(days=1), "UTC", budget=budget)

    assert candidate.scope.read_archives == ("google", "garmin", "demo", "manual")
    assert dict(candidate.scope.skipped) == {
        "apple": "disabled",
        "fit": "no_daily_reader",
        "plugin_readers": "not_cached",
    }
    assert candidate.input_rows == before.input_rows == len(budget.inputs) == 1
    assert candidate.input_bytes == before.input_bytes == budget.size
    assert candidate.selected["steps"].value == before.selected["steps"].value == 100
    assert set(candidate.selected) == {"sleep_seconds", "steps", "hrv_ms", "spo2", "resting_bpm"}


@pytest.mark.parametrize(
    ("iana", "timed", "expected", "allocated"),
    [
        (False, 0, 2400, False),
        (True, 0, 2400, True),
        (False, 170, 2400, False),
        (False, 3200, 3200, True),
    ],
    ids=["daily-only", "allocated-daily", "daily-wins", "timed-wins"],
)
async def test_apple_step_basis_follows_winning_chart(sessions, iana, timed, expected, allocated):
    await _send(sessions, ORDINARY, 2400, iana=iana)
    if timed:
        await ingest(
            sessions,
            quantity(
                "StepCount", timed, "count", apple_at(8, day=ORDINARY), apple_at(9, day=ORDINARY)
            ),
        )

    totals, chart = await _read(sessions, ORDINARY)
    async with sessions() as session:
        result = await selected_build_context(settings()).build(session, ORDINARY, "Europe/Paris")

    (stream,) = [row for row in result.streams if row.metric == "steps"]
    assert stream.value == totals[ORDINARY] == expected
    assert any(value is not None for value in chart) is allocated
    assert (stream.time_basis, stream.state) == (
        ("interval_allocation", "estimated") if allocated else ("civil_day_summary", "measured")
    )
    assert stream.observations[0].evidence == result.selected["steps"].evidence


@pytest.mark.parametrize("excluded_hour", [8, 9], ids=["tied", "newer"])
async def test_manual_budget_includes_excluded_rows_and_deduplicates_days(sessions, excluded_hour):
    older = await manual(sessions, 65, at(7))
    eligible = await manual(sessions, 70, at(8))
    excluded = await manual(sessions, 80, at(excluded_hour))
    await manual(sessions, 90, at(0) + timedelta(days=2))
    async with sessions.begin() as session:
        await record_flag(session, excluded, "test", True)

    context = selected_build_context(settings())
    ledger = DailyInputBudget(2, 1024)
    async with sessions() as session:
        with pytest.raises(BudgetError, match="input_budget_exceeded"):
            await context.build(session, DAY, "UTC", budget=DailyInputBudget(1, 1024))
        day = await context.build(session, DAY, "UTC", budget=ledger)
        following = await context.build(session, DAY + timedelta(days=1), "UTC", budget=ledger)

    assert set(ledger.inputs) == {("manual_measurements", value) for value in (eligible, excluded)}
    assert day.input_rows == following.input_rows == 2
    assert day.input_bytes == following.input_bytes == ledger.size > 0
    (profile,) = day.manual_profile
    assert profile.value == 70
    assert [item.record for item in profile.observations] == [str(eligible)]

    async with sessions.begin() as session:
        for value in (older, eligible):
            await record_flag(session, value, "test", True)
    async with sessions() as session:
        for rejected in (DailyInputBudget(0, 0), DailyInputBudget(3, 0)):
            with pytest.raises(BudgetError, match="input_budget_exceeded"):
                await context.build(session, DAY, "UTC", budget=rejected)
            assert not rejected.inputs and rejected.size == 0
        empty = await context.build(session, DAY, "UTC")
    assert empty.input_rows == 3 and empty.input_bytes > day.input_bytes
    assert empty.manual_profile == []


async def test_mixed_provider_budget_refuses_before_decoding(sessions, monkeypatch):
    await store(sessions, "steps", steps("mixed", 123, at(7), at(8)))
    await ingest(sessions, quantity("RestingHeartRate", 61, "count/min", at(8)))
    context = selected_build_context(settings())
    decoded = []
    decode = google_daily_readers.step_window

    def track_decode(*args, **kwargs):
        decoded.append(True)
        return decode(*args, **kwargs)

    monkeypatch.setattr(google_daily_readers, "step_window", track_decode)
    rejected = DailyInputBudget(1, 1024 * 1024)
    async with sessions() as session:
        with pytest.raises(BudgetError, match="input_budget_exceeded"):
            await context.build(session, DAY, "UTC", budget=rejected)
        assert not decoded and not rejected.inputs and rejected.size == 0
        day = await context.build(session, DAY, "UTC")
    assert decoded and day.input_rows == 3
    assert (day.selected["steps"].value, day.selected["resting_bpm"].value) == (123, 61)


async def test_google_budget_includes_every_excluded_raw_candidate(sessions):
    await seed_eligibility(sessions)
    context = selected_build_context(settings(apple=False))
    async with sessions() as session:
        raw_ids = (await session.scalars(select(RawHealthData.id))).all()
        budget = DailyInputBudget(len(raw_ids) - 1, 1024 * 1024)
        # Falling one row short must refuse before tracing the fixture's placeholder hashes.
        with pytest.raises(BudgetError, match="input_budget_exceeded"):
            await context.build(session, ELIGIBILITY_DAY, "UTC", budget=budget)
    assert not budget.inputs and budget.size == 0


@pytest.mark.parametrize("kind", ["AsleepCore", "night"])
@pytest.mark.parametrize("excluded_by", ["quarantine", "invalid-interval"])
async def test_apple_sleep_budget_includes_excluded_projections(sessions, kind, excluded_by):
    async with sessions.begin() as session:
        session.add(
            SleepSession(
                provider=APPLE,
                google_data_point_id="synthetic-sleep",
                source_record_id=f"export:synthetic:{kind}",
                start_time=at(8),
                end_time=at(9) if excluded_by == "quarantine" else at(7),
                duration_seconds=3600,
                is_quarantined=excluded_by == "quarantine",
            )
        )

    context = selected_build_context(settings())
    async with sessions() as session:
        with pytest.raises(BudgetError, match="input_budget_exceeded"):
            await context.build(session, DAY, "UTC", budget=DailyInputBudget(0, 0))
        day = await context.build(session, DAY, "UTC")
    assert day.input_rows == 1 and day.input_bytes > 0
    assert day.selected["sleep_seconds"].value is None


async def test_apple_sleep_checks_budget_before_reading_widened_range(sessions, monkeypatch):
    edge = at(0) - timedelta(days=1)
    await ingest(
        sessions,
        apple_sleep("AsleepCore", edge - timedelta(hours=1), edge - timedelta(minutes=1)),
        apple_sleep("AsleepCore", edge + timedelta(minutes=30), edge + timedelta(hours=13)),
        apple_sleep("AsleepCore", edge + timedelta(hours=13), at(1)),
    )
    decoded = []
    decode = apple_sleep_reader.sleep_stage

    def track_stage(key):
        decoded.append(key)
        return decode(key)

    monkeypatch.setattr(apple_sleep_reader, "sleep_stage", track_stage)
    context = selected_build_context(settings())
    rejected = DailyInputBudget(4, 1024 * 1024)
    async with sessions() as session:
        with pytest.raises(BudgetError, match="input_budget_exceeded"):
            await context.build(session, DAY, "UTC", budget=rejected)
        assert len(decoded) == 2 and not rejected.inputs
        day = await context.build(session, DAY, "UTC")
    assert day.input_rows == 6 and day.sleep.total_seconds == 91740


@pytest.mark.parametrize("cap", [6, 7])
async def test_apple_widened_sleep_and_hrv_admit_in_metric_order(sessions, monkeypatch, cap):
    edge = at(0) - timedelta(days=1)
    await ingest(
        sessions,
        apple_sleep("AsleepCore", edge - timedelta(hours=1), edge - timedelta(minutes=1)),
        apple_sleep("AsleepCore", edge + timedelta(minutes=30), edge + timedelta(hours=13)),
        apple_sleep("AsleepCore", edge + timedelta(hours=13), at(1)),
        quantity("HeartRateVariabilitySDNN", 41, "ms", at(8)),
    )
    await store(sessions, "sleep", sleep("night", at(2), at(7)))
    # One Google candidate and four initial sleep inputs fit, leaving too little for HRV.
    # Two more sleep inputs are needed in the wider window. HRV fits when sleep is refused.
    monkeypatch.setattr(canonical_daily, "MAX_INPUT_RECORDS", cap)
    configured = settings().model_copy(update={"source_precedence_health": "HEALTH_KIT,FITBIT"})
    async with sessions() as session:
        day = await selected_build_context(configured).build(session, DAY, "UTC")
    sleep_cell, hrv = (day.selected[name] for name in ("sleep_seconds", "hrv_ms"))
    if cap == 6:
        assert day.input_rows == 3
        assert ("apple.sleep_seconds", "input_budget_exceeded") in day.scope.skipped
        assert (sleep_cell.value, sleep_cell.selected.provider) == (18000, GOOGLE)
        assert (hrv.value, hrv.selected.provider, hrv.evidence.count) == (41, APPLE, 1)
    else:
        assert day.input_rows == 7
        assert ("apple.hrv_ms", "input_budget_exceeded") in day.scope.skipped
        assert (sleep_cell.value, sleep_cell.selected.provider) == (91740, APPLE)
        assert hrv.value is None


async def check_google_steps_refusal(sessions, time_machine):
    from app.services.umay.codex_health import read_health

    time_machine.move_to(NOW, tick=False)
    point = steps("over-budget", 75, start=at(8))
    await store(sessions, "steps", point | {"synthetic_padding": "x" * (16 * 1024 * 1024)})
    await ingest(sessions, quantity("HeartRateVariabilitySDNN", 41, "ms", at(8)))

    query = {"action": "daily", "start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    result = await read_health(sessions, query, settings=settings())
    [item] = result["derived"]["days"]
    assert item["state"] == "current"
    built = item["result"]
    assert built["input_rows"] == 2
    assert dict(built["scope"]["skipped"])["google.steps"] == "input_budget_exceeded"
    assert all(stream["provider"] != GOOGLE for stream in built["streams"])
    [day] = result["days"]
    assert day["steps"] == 75
    assert day["selection"]["steps"]["value"] is None
    assert day["selection"]["steps"]["missing_reason"] == "input_budget_exceeded"
    hrv = day["selection"]["hrv_ms"]
    assert (hrv["value"], hrv["definition"], hrv["selected"]["provider"]) == (41, "SDNN", APPLE)
    assert hrv["evidence"]["count"] == 1


async def test_google_steps_refusal_leaves_apple_hrv_evidence(sessions, time_machine):
    await check_google_steps_refusal(sessions, time_machine)


@pytest.mark.parametrize(
    ("kind", "metric", "fields"),
    [
        ("sleep", "sleep_seconds", {}),
        (RESTING, "resting_bpm", {"beatsPerMinute": 59}),
        ("daily-heart-rate-variability", "hrv_ms", {"rmssd": 33}),
        ("daily-oxygen-saturation", "spo2", {"averagePercentage": 96}),
    ],
)
async def test_google_refusal_excludes_only_its_metric_stream(
    sessions, monkeypatch, kind, metric, fields
):
    candidates = [
        sleep(f"night-{i}", at(1), at(4))
        if kind == "sleep"
        else summary(kind, str(i), DAY, **fields)
        for i in range(3)
    ]
    await store(sessions, kind, *candidates)
    await ingest(sessions, quantity("HeartRateVariabilitySDNN", 41, "ms", at(8)))
    monkeypatch.setattr(canonical_daily, "MAX_INPUT_RECORDS", 2)
    async with sessions() as session:
        built = await selected_build_context(settings()).build(session, DAY, "UTC")
    assert dict(built.scope.skipped)[f"google.{metric}"] == "input_budget_exceeded"
    assert all(stream.provider != GOOGLE for stream in built.streams)
    hrv = built.selected["hrv_ms"]
    assert (hrv.value, hrv.selected.provider, hrv.evidence.count) == (41, APPLE, 1)


async def test_all_apple_metrics_can_be_refused_while_apple_is_enabled(sessions, monkeypatch):
    await store(sessions, "steps", steps("in-budget", 75, start=at(8)))
    await ingest(
        sessions,
        quantity("StepCount", 100, "count", at(7)),
        apple_sleep("AsleepCore", at(1), at(6)),
        quantity("RestingHeartRate", 65, "count/min", at(8)),
        quantity("HeartRateVariabilitySDNN", 41, "ms", at(8)),
        quantity("OxygenSaturation", 0.96, "%", at(8)),
    )
    monkeypatch.setattr(canonical_daily, "MAX_INPUT_RECORDS", 1)
    async with sessions() as session:
        day = await selected_build_context(settings()).build(session, DAY, "UTC")
    skipped = dict(day.scope.skipped)
    assert "apple" not in day.scope.read_archives and "apple" not in skipped
    assert {key: value for key, value in skipped.items() if key.startswith("apple.")} == {
        f"apple.{metric}": "input_budget_exceeded" for metric in day.selected
    }


def _resting(day, moment, label, *, quarantined=False, suffix=""):
    return {
        "provider": GARMIN,
        "google_data_point_id": f"synthetic-resting-{label}",
        "source_record_id": f"resting-heart-rate:{day}{suffix}",
        "timestamp": moment,
        "bpm": 65,
        "is_quarantined": quarantined,
    }


def _demo_steps(day, moment, label, *, quarantined=False):
    return {
        "provider": DEMO,
        "google_data_point_id": f"synthetic-demo-{label}",
        "source_record_id": f"steps:{day}",
        "start_time": moment,
        "end_time": moment + timedelta(minutes=10),
        "count": 17,
        "is_quarantined": quarantined,
    }


async def _seed_preparation_sources(sessions):
    following = DAY + timedelta(days=1)
    await store(sessions, "steps", steps("across-day", 40, at(23), at(1) + timedelta(days=1)))
    await store(sessions, RESTING, summary(RESTING, "google", DAY, beatsPerMinute=58))
    await store_page(sessions, "steps", [daily_steps(DAY, steps=5700)], NOW)
    rollup = daily_summary(DAY)
    rollup["heartRate"]["restingValue"] = None
    await store_page(sessions, "daily-summaries", [rollup], NOW)
    await store_page(sessions, "heart-rate", [heart_rate(DAY), heart_rate(following)], NOW)
    await store_page(
        sessions, "hrv", [{"calendarDate": str(DAY), "hrvSummary": {"lastNightAvg": 40}}], NOW
    )
    await manual(sessions, 70, at(7) - timedelta(days=5))
    await manual(sessions, 71, at(7) - timedelta(days=5))
    rejected = [
        await manual(sessions, 72, at(7) - timedelta(days=5)),
        await manual(sessions, 80, at(9)),
        await manual(sessions, 25, at(7), metric="body_fat"),
    ]
    edge = at(0) - timedelta(days=1)
    await ingest(
        sessions,
        apple_sleep("AsleepCore", edge - timedelta(hours=1), edge - timedelta(minutes=1)),
        apple_sleep("AsleepCore", edge + timedelta(minutes=30), edge + timedelta(hours=13)),
        apple_sleep("AsleepCore", edge + timedelta(hours=13), at(1)),
    )
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        for identifier in rejected:
            await record_flag(session, identifier, "test", True)
        session.add_all(
            [
                RestingHeartRate(**_resting(DAY, at(9), "suffix", suffix=":not-a-day")),
                RestingHeartRate(**_resting(following, at(1) + timedelta(days=1), "legacy")),
                RestingHeartRate(
                    **_resting(following, at(2) + timedelta(days=1), "excluded", quarantined=True)
                ),
                Steps(**_demo_steps(following, at(2) + timedelta(days=1), "competing")),
            ]
        )


@pytest.mark.parametrize("apple", [False, True])
async def test_prepared_days_match_single_day_bytes_and_budget(sessions, apple):
    await _seed_preparation_sources(sessions)
    context = selected_build_context(settings(apple=apple))
    first, last = DAY - timedelta(days=1), DAY + timedelta(days=1)
    days = (first, DAY, last)
    expected, ledger = [], DailyInputBudget(50000, 16 * 1024 * 1024)
    async with sessions() as session, database(session).readonly(session, repeatable=True):
        for day in days:
            item = await context.build(session, day, "UTC", budget=ledger)
            expected.append(item.model_dump(mode="json", exclude_unset=True))
    assert expected[1]["selected"]["hrv_ms"]["value"] == 40
    assert expected[1]["selected"]["sleep_seconds"]["value"] == (91740 if apple else None)
    assert expected[2]["selected"]["resting_bpm"]["value"] == 65
    assert expected[2]["selected"]["steps"]["value"] == 20
    assert expected[2]["selected"]["steps"]["alternatives"][0]["value"] == 17
    assert len(expected[1]["manual_profile"][0]["observations"]) == 2
    for metric in ("resting_bpm", "hrv_ms"):
        (published,) = [
            stream
            for stream in expected[1]["streams"]
            if stream["metric"] == metric and stream["provider"] == GARMIN
        ]
        assert published["observations"][0]["evidence_id"].startswith("raw.garmin.")
    assert expected[2]["selected"]["resting_bpm"]["evidence"]["ids"][0].startswith(
        "projection.garmin."
    )
    prepared_ledger = DailyInputBudget(50000, 16 * 1024 * 1024)

    async def with_ledger(session, day, timezone, **kwargs):
        assert prepared_day_inputs(session, day, timezone, context.selection_key) is not None
        return await context.build(session, day, timezone, budget=prepared_ledger, **kwargs)

    cached = replace(context, build=with_ledger)
    assert await derived.build_range(sessions, first, last, "UTC", context=cached) == 3
    async with sessions() as session:
        actual = await derived.derived_range(session, first, last, "UTC", context=cached)
    assert json.dumps([day["result"] for day in actual["days"]]) == json.dumps(expected)
    assert prepared_ledger.inputs == ledger.inputs and prepared_ledger.size == ledger.size


@pytest.mark.parametrize(("day", "hours"), [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
async def test_prepared_civil_bounds_match_both_dst_transitions(sessions, day, hours):
    zone = ZoneInfo("Europe/Paris")
    stop = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
    await store(
        sessions, "steps", steps("dst", 100, stop - timedelta(hours=1), stop + timedelta(hours=1))
    )
    async with sessions.begin() as session:
        for label, wake in (("before", stop - timedelta(minutes=1)), ("at", stop)):
            session.add(
                SleepSession(
                    provider=DEMO,
                    google_data_point_id=f"synthetic-dst-{label}",
                    source_record_id=f"sleep:{label}",
                    start_time=wake - timedelta(hours=1),
                    end_time=wake,
                    duration_seconds=3600,
                )
            )
    context = selected_build_context(settings(apple=False))
    following = day + timedelta(days=1)
    async with sessions() as session:
        expected = [await context.build(session, item, zone.key) for item in (day, following)]
    assert expected[0].day_seconds == hours * 3600
    assert [item.selected["sleep_seconds"].value for item in expected] == [3600, 3600]
    assert [item.input_rows for item in expected] == [2, 2]
    await derived.build_range(sessions, day, following, zone.key, context=context)
    async with sessions() as session:
        actual = await derived.derived_range(session, day, following, zone.key, context=context)
    assert [item["result"] for item in actual["days"]] == [
        item.model_dump(mode="json", exclude_unset=True) for item in expected
    ]


@pytest.mark.parametrize("copies", [1, 2])
async def test_prepared_direct_metrics_keep_raw_and_trace_queries_per_occupied_metric(
    sessions, copies
):
    async with sessions.begin() as session:
        for index in range(copies):
            session.add(RestingHeartRate(**_resting(DAY, at(7), index, quarantined=True)))
            session.add(Steps(**_demo_steps(DAY, at(8), index, quarantined=index > 0)))
    statements = []

    def trace(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement)

    engine = sessions.kw["bind"].sync_engine
    context = selected_build_context(settings(apple=False))
    event.listen(engine, "before_cursor_execute", trace)
    try:
        await derived.build_range(sessions, DAY, DAY + timedelta(days=1), "UTC", context=context)
    finally:
        event.remove(engine, "before_cursor_execute", trace)
    metadata = [
        sql
        for sql in statements
        if sql.startswith("WITH prepared_days") and "manual_measurements" not in sql
    ]
    raw = [sql for sql in statements if "FROM garmin_raw_records JOIN" in sql]
    traced = [
        sql
        for sql in statements
        if "FROM (WITH daily_inputs" in sql
        or "FROM steps" in sql
        and "ORDER BY steps.source_record_id" in sql
    ]
    assert len(metadata) == 5, metadata
    assert len(raw) == 2, raw
    assert len(traced) == 2, traced
    async with sessions() as session:
        actual = await derived.derived_range(session, DAY, DAY, "UTC", context=context)
    result = actual["days"][0]["result"]
    assert result["input_rows"] == 2 * copies
    assert result["selected"]["steps"]["value"] == 17
    assert result["selected"]["resting_bpm"]["value"] is None


async def test_prepared_budget_refuses_before_decoding(sessions, monkeypatch):
    await store(sessions, "steps", steps("prepared-mixed", 123, at(7), at(8)))
    await ingest(sessions, quantity("RestingHeartRate", 61, "count/min", at(8)))
    async with sessions.begin() as session:
        session.add(Steps(**_demo_steps(DAY, at(9), "budget")))
    context = selected_build_context(settings())
    exact = DailyInputBudget(4, 1024 * 1024)
    async with sessions() as session:
        original = await context.build(session, DAY, "UTC", budget=exact)
    decoded = []
    decode = google_daily_readers.step_window
    streams = []
    stream = AsyncSession.stream

    async def track_stream(session, query, **kwargs):
        cursor = await stream(session, query, **kwargs)
        if kwargs.get("execution_options", {}).get("yield_per") == 1000:
            streams.append(cursor)
        return cursor

    def track_decode(*args, **kwargs):
        decoded.append(True)
        return decode(*args, **kwargs)

    monkeypatch.setattr(google_daily_readers, "step_window", track_decode)
    monkeypatch.setattr(AsyncSession, "stream", track_stream)
    async with sessions() as session:
        for parent in (DailyInputBudget(3, exact.size), DailyInputBudget(4, exact.size - 1)):
            with pytest.raises(BudgetError, match="input_budget_exceeded"):
                await context.build(session, DAY, "UTC", budget=parent)
            assert not parent.inputs and parent.size == 0
            assert streams and all(cursor.closed for cursor in streams)
    assert not decoded

    observed = []

    async def capped(session, day, timezone, **kwargs):
        parent = DailyInputBudget(4, exact.size)
        if day == DAY:
            for refusal in (DailyInputBudget(3, exact.size), DailyInputBudget(4, exact.size - 1)):
                before = len(decoded)
                with pytest.raises(BudgetError, match="input_budget_exceeded"):
                    await context.build(session, day, timezone, budget=refusal, **kwargs)
                assert not refusal.inputs and refusal.size == 0 and len(decoded) == before
                assert all(cursor.closed for cursor in streams)
                observed.append(True)
        result = await context.build(session, day, timezone, budget=parent, **kwargs)
        if day == DAY:
            assert prepared_day_inputs(session, day, timezone, context.selection_key) is not None
            assert parent.inputs == exact.inputs and parent.size == exact.size
        return result

    await derived.build_range(
        sessions, DAY, DAY + timedelta(days=1), "UTC", context=replace(context, build=capped)
    )
    async with sessions() as session:
        result = await derived.derived_range(session, DAY, DAY, "UTC", context=context)
    assert observed == [True, True]
    assert result["days"][0]["result"] == original.model_dump(mode="json", exclude_unset=True)


@pytest.mark.parametrize("memberships", [4096, 4097])
async def test_preparation_overflow_uses_bounded_daily_fallback(sessions, monkeypatch, memberships):
    async with sessions.begin() as session:
        await session.execute(
            insert(RestingHeartRate),
            [_resting(DAY, at(8), index, quarantined=True) for index in range(memberships)],
        )
    context = selected_build_context(settings(apple=False))
    already, last = DAY + timedelta(days=1), DAY + timedelta(days=16)
    await derived.build_range(sessions, already, already, "UTC", context=context)
    calls, peaks, requested = {}, [], []
    collect = DailyInputPreparation.collect

    async def measured(self, session, statement):
        try:
            return await collect(self, session, statement)
        finally:
            peaks.append(self.count)

    async def prepare(session, days, timezone):
        requested.append(set(days))
        return await context.prepare(session, days, timezone)

    async def build(session, day, timezone, **kwargs):
        calls[day] = prepared_day_inputs(session, day, timezone, context.selection_key) is not None
        return await context.build(session, day, timezone, **kwargs)

    monkeypatch.setattr(DailyInputPreparation, "collect", measured)
    candidate = replace(context, build=build, prepare=prepare)
    assert await derived.build_range(sessions, DAY, last, "UTC", context=candidate) == 16
    assert calls[DAY] == (memberships == 4096) and calls[last]
    assert already not in calls and already not in requested[0]
    assert requested[1] == {last} and max(peaks) == 4096
    async with sessions() as session:
        original = await context.build(session, DAY, "UTC")
        actual = await derived.derived_range(session, DAY, DAY, "UTC", context=context)
    assert original.input_rows == memberships
    assert actual["days"][0]["result"] == original.model_dump(mode="json", exclude_unset=True)


async def test_preparation_db_error_falls_back_to_day_and_recovers_next_chunk(
    sessions, monkeypatch
):
    collect = DailyInputPreparation.collect
    calls = []

    async def fail_once(self, session, statement):
        calls.append(statement)
        if len(calls) == 2:
            await session.execute(select(literal_column("synthetic_missing_candidate_column")))
        return await collect(self, session, statement)

    context = selected_build_context(settings(apple=False))
    prepared = []

    async def build(session, day, timezone, **kwargs):
        if prepared_day_inputs(session, day, timezone, context.selection_key) is not None:
            prepared.append(day)
        return await context.build(session, day, timezone, **kwargs)

    monkeypatch.setattr(DailyInputPreparation, "collect", fail_once)
    last = DAY + timedelta(days=16)
    assert (
        await derived.build_range(sessions, DAY, last, "UTC", context=replace(context, build=build))
        == 17
    )
    assert prepared == [last] and len(calls) == 11
    async with sessions() as session:
        rows = (
            await session.scalars(select(derived.DerivedDay).order_by(derived.DerivedDay.day))
        ).all()
    assert all(row.revision == row.built_revision and row.build_count == 1 for row in rows)
    assert not any(derived.build_failed(row.result) for row in rows)


@pytest.mark.parametrize("dialect", [sqlite.dialect(), postgresql.asyncpg.dialect()])
async def test_prepared_candidate_sql_projects_only_metadata(monkeypatch, dialect):
    from types import SimpleNamespace

    class Bound:
        def get_bind(self):
            return SimpleNamespace(dialect=dialect)

    statements = []

    async def capture(_preparation, _session, query):
        assert len(query.selected_columns) == 6
        statements.append(
            str(query.compile(dialect=dialect, compile_kwargs={"render_postcompile": True}))
        )
        return True

    monkeypatch.setattr(DailyInputPreparation, "collect", capture)
    context = selected_build_context(settings(apple=False))
    days = (DAY, DAY + timedelta(days=2))
    assert set(await context.prepare(Bound(), days, "Europe/Paris")) == set(days)
    assert len(statements) == 9
    assert all("prepared_days" in statement and "VALUES" in statement for statement in statements)
    assert all("source_record_id =" in statement for statement in statements[4:8])
    assert all(
        "manual_measurements.measured_at < prepared_days.stop" in statement
        for statement in statements[:4]
    )
    assert all(
        "raw_json" not in statement and "garmin_raw_records" not in statement
        for statement in statements
    )


async def test_all_entry_points_read_one_selection_key(sessions, monkeypatch, time_machine):
    from contextlib import asynccontextmanager

    import httpx
    from fastapi import FastAPI
    from sqlalchemy import func

    from app.api import dashboard
    from app.cli import derived_retry
    from app.core import config
    from app.db import session as database_session
    from app.models.derived import DerivedDay
    from app.runtime import build_runtime
    from app.services.interpretation import derived
    from app.services.umay.codex_health import read_health

    time_machine.move_to(NOW, tick=False)
    configured = settings()
    context = selected_build_context(configured)
    method = f"source-daily/15:{context.selection_key}"
    first = DAY - timedelta(days=16)
    runtime = build_runtime(configured, sessions)
    try:
        async with sessions.begin() as session:
            await derived.register_range(session, first, DAY, "UTC", context=context)
        assert await runtime.derived.run() == 16
        async with sessions() as session:
            rows = (await session.scalars(select(DerivedDay).order_by(DerivedDay.day))).all()
            assert [row.build_count for row in rows] == [1] * 16 + [0]
            assert {row.method for row in rows} == {method}

        application = FastAPI()
        application.state.settings = configured
        application.include_router(dashboard.router)
        application.dependency_overrides[dashboard.baseline_sessions] = lambda: sessions
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://test"
        ) as client:
            response = await client.get("/api/dashboard/baseline", params={"end_date": str(DAY)})
        assert response.status_code == 200 and response.json()["state"] == "ready"

        query = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
        before = select(func.sum(DerivedDay.build_count))
        async with sessions() as session:
            builds = await session.scalar(before)
        reply = await read_health(sessions, query | {"action": "daily"}, settings=configured)
        assert reply["selection_key"] == reply["derived"]["selection_key"] == context.selection_key
        result = await read_health(sessions, query | {"action": "sleep"}, settings=configured)
        assert "error" not in result
        async with sessions() as session:
            assert await session.scalar(before) == builds
            assert set(await session.scalars(select(DerivedDay.method))) == {method}

        async with sessions.begin() as session:
            await session.execute(
                update(DerivedDay).where(DerivedDay.day == DAY).values(result={"build_error": {}})
            )

        @asynccontextmanager
        async def lifespan(settings_arg, *_):
            assert settings_arg is configured
            yield sessions

        monkeypatch.setattr(config, "get_settings", lambda: configured)
        monkeypatch.setattr(database_session, "database_lifespan", lifespan)
        assert (await derived_retry._run(DAY, DAY, "UTC", True))["candidates"] == 1
        assert (await derived_retry._run(DAY, DAY, "UTC", False))["succeeded"] == 1
        async with sessions() as session:
            row = await session.get(DerivedDay, (DAY, "UTC", method))
            assert row.result["selection_key"] == context.selection_key
    finally:
        await runtime.shutdown()


async def check_direct_budget_refusal(sessions, time_machine):
    import httpx
    from fastapi import FastAPI

    from app.api import dashboard
    from app.services.umay.codex_health import read_health

    time_machine.move_to(NOW, tick=False)
    configured = settings(apple=False).model_copy(
        update={"source_precedence_health": "GARMIN,FITBIT"}
    )
    await store(sessions, "sleep", sleep("night", at(1), at(7)))
    await store(sessions, "steps", steps("walk", 75, start=at(8)))
    await store(sessions, RESTING, summary(RESTING, "google", DAY, beatsPerMinute=59))
    async with sessions.begin() as session:
        session.add(
            RestingHeartRate(
                provider=GARMIN,
                google_data_point_id="synthetic-garmin-resting",
                source_record_id=f"resting-heart-rate:{DAY}",
                timestamp=at(9),
                bpm=61,
            )
        )
    application = FastAPI()
    application.state.settings = configured
    application.include_router(dashboard.router)
    application.dependency_overrides[dashboard.baseline_sessions] = lambda: sessions

    async def session_override():
        async with sessions() as session:
            yield session

    application.dependency_overrides[dashboard.get_session] = session_override
    query = {"start_date": str(DAY), "end_date": str(DAY), "timezone": "UTC"}
    params = {"end_date": str(DAY), "timezone": "UTC"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        baseline = await client.get("/api/dashboard/baseline", params=params)
        view = await client.get("/api/dashboard", params=params | {"days": 1})
        previous_sleep = await read_health(
            sessions, query | {"action": "sleep"}, settings=configured
        )
        assert baseline.status_code == view.status_code == 200 and baseline.json()["rows"]
        assert previous_sleep["total_summaries"] == 1

        payload = daily_summary(DAY) | {"synthetic_padding": "x" * (16 * 1024 * 1024)}
        await store_page(sessions, "daily-summaries", [payload], at(10))

        after = await client.get("/api/dashboard/baseline", params=params)
        assert after.status_code == 200 and after.content == baseline.content
        after = await client.get("/api/dashboard", params=params | {"days": 1})
        assert after.status_code == 200 and after.content == view.content
        current_sleep = await read_health(
            sessions, query | {"action": "sleep"}, settings=configured
        )
        assert json.dumps(current_sleep) == json.dumps(previous_sleep)

    result = await read_health(sessions, query | {"action": "daily"}, settings=configured)
    [item] = result["derived"]["days"]
    assert item["state"] == "current"
    assert ("garmin.resting_bpm", "input_budget_exceeded") in map(
        tuple, item["result"]["scope"]["skipped"]
    )
    [day] = result["days"]
    assert day["resting_bpm"] == 61
    assert day["selection"]["resting_bpm"]["value"] == 59
    assert day["selection"]["resting_bpm"]["selected"]["provider"] == GOOGLE
    assert day["selection"]["sleep_seconds"]["value"] == day["sleep_seconds"] == 21600
    assert day["selection"]["steps"]["value"] == day["steps"] == 75


async def test_direct_budget_refusal_preserves_legacy_routes(sessions, time_machine):
    await check_direct_budget_refusal(sessions, time_machine)


async def test_key_change_ignores_old_success_and_failure(sessions):
    from app.models.derived import DerivedDay
    from app.services.interpretation import derived

    await store(sessions, "steps", steps("fixed", 23, start=at(8)))
    first = DAY - timedelta(days=1)
    original = selected_build_context(settings())
    revised = selected_build_context(settings().model_copy(update={"healthos_sources": "google"}))

    async def fail(*args):
        raise ValueError("synthetic")

    await derived.build_range(sessions, first, DAY, "UTC")  # two genuine v12 successes
    await derived.build_range(sessions, first, first, "UTC", context=replace(original, build=fail))
    await derived.build_range(sessions, DAY, DAY, "UTC", context=original)
    previous = (
        select(DerivedDay.__table__)
        .where(DerivedDay.method != f"source-daily/15:{revised.selection_key}")
        .order_by(DerivedDay.day, DerivedDay.method)
    )
    async with sessions() as session:
        before = (await session.execute(previous)).all()
    assert original.selection_key != revised.selection_key
    assert (await derived.retry_failed_range(sessions, first, DAY, "UTC", context=revised))[
        "candidates"
    ] == 0
    assert await derived.build_range(sessions, first, DAY, "UTC", context=revised) == 2
    assert await derived.build_range(sessions, first, DAY, "UTC", context=revised) == 0
    async with sessions() as session:
        card = await derived.derived_range(session, first, DAY, "UTC", context=revised)
        assert (await session.execute(previous)).all() == before
    assert card["method_version"] == "source-daily/15"
    assert card["selection_key"] == revised.selection_key
    assert [item["state"] for item in card["days"]] == ["current", "current"]
    assert card["days"][1]["result"]["selected"]["steps"]["value"] == 23
