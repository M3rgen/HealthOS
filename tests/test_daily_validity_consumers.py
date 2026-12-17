"""Daily consumers share measurement admission and deterministic evidence."""

from csv import DictReader
from datetime import date, timedelta
from decimal import Decimal, Inexact, Rounded, localcontext
from hashlib import sha256
from io import StringIO
from itertools import permutations
from json import dumps, loads
from math import copysign
from unittest.mock import patch
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from apple_norm_records import quantity
from apple_norm_records import sleep as apple_sleep
from derived_records import PHONE, T0, point, read, sleep, snapshot, steps, store, streams, summary
from interpretation_records import QUERY, call, resting
from source_change_surfaces import Cell, SurfaceContext, read_surfaces
from sqlalchemy import Text, cast, insert, literal, select
from support.coverage_fixtures import coverage_of
from support.daily_validity_google import _insert_exact
from support.daily_validity_sleep import add_projections, apple_settings, projection, scans
from support.health_transfer import receipts, started, tool
from support.selection_oracle import KeyedOracle
from test_apple_readers import ingest
from test_dashboard_explanation import board, board_client, explanation
from test_host_health_read import host_read

from app.core.plugin_evidence_codec import encode_json, evidence_for
from app.core.providers import garmin_record_key
from app.db.dialect import database
from app.google_health.data_types import supported_data_types
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import RestingHeartRate, Steps
from app.models.identity_tables import RawSourceDevice
from app.models.state import RawHealthData, RawJSON
from app.parsers.common import payload_hash
from app.services.dashboard_views import package_checks, selected_build_context
from app.services.dashboard_views.active_readers import CORE, ArchiveSelection
from app.services.dashboard_views.dashboard_daily import (
    CollectedDays,
    _metric_retry_order,
    collect_days,
    fill_daily_rows,
    set_status,
)
from app.services.dashboard_views.explanation_families import version_rows
from app.services.dashboard_views.explanation_history import raw_witnesses
from app.services.dashboard_views.explanation_metadata import Metadata
from app.services.dashboard_views.history_bounds import read_bounds
from app.services.dashboard_views.selected_build import _additional_streams
from app.services.dashboard_views.selected_read import SelectedDays, SelectedScope
from app.services.dashboard_views.sleep_sessions import sleep_view
from app.services.identities import Policy
from app.services.interpretation import google_daily_readers
from app.services.interpretation.canonical_daily import scientific_admission
from app.services.interpretation.dashboard_baseline import (
    DisplayedSelection,
    DisplayedSource,
    dashboard_baseline,
)
from app.services.interpretation.derived import build_range, derived_range
from app.services.providers import ARCHIVES_WITH_APPLE, apple_readers
from app.services.providers.apple_archive import write_records
from app.services.providers.apple_normalize import normalize_records
from app.services.readers import (
    ArchiveTrace,
    CalendarRead,
    DailyInputBudget,
    DailyInputLimit,
    DailyRead,
    DailyValue,
    DashboardQuery,
    DashboardSources,
    InputEvidence,
    daily_admission,
    daily_window,
    day_rows,
)
from app.services.shared import CivilDateRange
from app.services.synchronization.retrieval_coverage import coverage_report
from app.services.umay import codex_health
from app.services.umay.codex_health import read_health

DAY = date(2026, 9, 29)


def test_invalid_dashboard_cells_do_not_enter_source_precedence():
    fitbit = DailyRead(
        {
            DAY: {
                "resting_bpm": DailyValue(0, "FITBIT", "GOOGLE"),
                "steps": DailyValue(0, "FITBIT", "GOOGLE"),
            }
        }
    )
    apple = DailyRead(
        {
            DAY: {
                "resting_bpm": DailyValue(58, "HEALTH_KIT", "APPLE"),
                "steps": DailyValue(-4, "HEALTH_KIT", "APPLE"),
            }
        }
    )
    collected = CollectedDays(Policy(), [(fitbit, None), (apple, None)])
    resting = collected.resolve(DAY, "resting_bpm", include_alternatives=True)
    assert resting.measurement is apple.days[DAY]["resting_bpm"]
    assert resting.resolution.alternatives == ()
    steps = collected.resolve(DAY, "steps", include_alternatives=True)
    assert steps.measurement is fitbit.days[DAY]["steps"]
    assert steps.resolution.alternatives == ()


@pytest.mark.parametrize("today,status", [(DAY, "partial"), (DAY + timedelta(days=1), "complete")])
def test_observed_step_zero_counts_toward_completeness(today, status):
    day = DailyRead(
        {
            DAY: {
                "steps": DailyValue(0, "FITBIT", "GOOGLE"),
                "sleep_seconds": DailyValue(0, "FITBIT", "GOOGLE"),
                "resting_bpm": DailyValue(61, "FITBIT", "GOOGLE"),
                "hrv_ms": DailyValue(31, "FITBIT", "GOOGLE"),
                "spo2": DailyValue(97, "FITBIT", "GOOGLE"),
            }
        }
    )
    rows, _ = day_rows(DAY, 1, today)
    fill_daily_rows(
        CollectedDays(Policy(), [(day, None)]),
        rows,
        CalendarRead(DAY, ZoneInfo("UTC"), DashboardSources()),
    )
    set_status(rows)
    assert (rows[DAY]["steps"], rows[DAY]["sleep_seconds"], rows[DAY]["status"]) == (0, 0, status)


def check_budget_order():
    assert tuple(_metric_retry_order({"steps", "hrv_ms", "resting_bpm"})) == (
        "steps",
        "resting_bpm",
        "hrv_ms",
    )
    assert _metric_retry_order(("hrv_ms", "steps")) == ("hrv_ms", "steps")
    for identifiers in (("2", "1"), ("1", "2")):
        budget = DailyInputBudget(2, 20)
        for identifier in identifiers:
            with budget.scope("apple", "steps"):
                budget.add("raw", identifier, 10)
        trial = DailyInputBudget(2, 20, budget)
        with trial.scope("apple", "hrv_ms"):
            trial.add("raw", "1", 10)
        trial.commit()
        assert budget.member_rows() == (
            ("raw", "1", 10, ("apple.hrv_ms", "apple.steps")),
            ("raw", "2", 10, ("apple.steps",)),
        )
        assert (len(budget.inputs), budget.size) == (2, 20)
        with pytest.raises(DailyInputLimit, match="inconsistent_input_size"):
            trial.add("raw", "1", 11)
        with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
            trial.add("raw", "3", 1)

    row_limit = DailyInputBudget(1, 21)
    row_limit.add("raw", "1", 20)
    with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
        row_limit.add("raw", "2", 1)
    byte_limit = DailyInputBudget(2, 20)
    byte_limit.add("raw", "1", 20)
    with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
        byte_limit.add("raw", "2", 1)

    shared = DailyInputBudget(2, 20)
    shared.add("raw", "1", 10)
    shared.add("raw", "2", 10)
    parent = DailyInputBudget(2, 20, shared)
    nested = DailyInputBudget(2, 20, parent)
    nested.add("raw", "1", 10, scope="apple.steps")
    with pytest.raises(DailyInputLimit, match="input_budget_exceeded"):
        nested.add("raw", "3", 1)
    nested.commit()
    parent.commit()
    assert shared.member_rows() == (("raw", "1", 10, ("apple.steps",)), ("raw", "2", 10, ()))


@pytest.mark.parametrize("count,corrected", [(64, True), (65, True), (65, False)])
async def test_selected_sleep_recovers_only_admitted_members(sessions, count, corrected):
    await check_sleep_member_recovery(sessions, count, corrected)


async def check_sleep_member_recovery(sessions, count, corrected):
    await store(
        sessions,
        "sleep",
        *(sleep(f"admitted-{i:02}", T0, T0 + timedelta(hours=4)) for i in range(count)),
        sleep("correction", T0, T0 + timedelta(hours=1)),
    )
    if corrected or count == 65:
        await write_awake_correction(sessions, "3601s" if corrected else "0s")
    expected = {(64, True): 64, (65, True): 65, (65, False): 66}[count, corrected]
    return await assert_sleep_member_recovery(sessions, expected, corrected)


async def test_selected_sleep_recovers_after_real_awake_correction(sessions):
    await check_sleep_recovers_after_real_awake_correction(sessions)


async def check_sleep_recovers_after_real_awake_correction(sessions):
    before = await check_sleep_member_recovery(sessions, 65, True)
    await write_awake_correction(sessions, "0s")
    after = await assert_sleep_member_recovery(sessions, 66, False)
    assert before[0] == after[0] and before[1] != after[1]


async def write_awake_correction(sessions, duration):
    await store(
        sessions,
        "sleep",
        sleep(
            "correction",
            T0,
            T0 + timedelta(hours=1),
            stages=[{"stage": "awake", "duration": duration}],
        ),
    )


async def assert_sleep_member_recovery(sessions, expected, corrected):
    async with sessions() as session:
        rows = (await session.scalars(select(RawHealthData))).all()
    members = sorted(
        f"raw.google.{row.id}.{row.payload_hash}"
        for row in rows
        if not corrected or not row.google_data_point_id.endswith("/correction")
    )
    digest = sha256(dumps(["set", 1, members], separators=(",", ":")).encode()).hexdigest()
    settings = apple_settings("none")
    for _ in range(2):
        [result] = (
            await read_health(
                sessions, {"action": "sleep", "basis": "selected", **QUERY}, settings=settings
            )
        )["summaries"]
        assert result["state"] == "listed"
        assert result["total_seconds"] == 14400
        assert len(result["sessions"]) == result["total_evidence"]["count"] == expected
        assert result["total_evidence"]["complete"] is (expected <= 64)
        assert result["total_evidence"]["ids"] == members[:64]
        assert result["total_evidence"]["digest"] == KeyedOracle(settings).digest(digest)
    [stream] = streams(await read(sessions), "sleep_seconds")
    [correction] = [row for row in stream["observations"] if row["record"].endswith("/correction")]
    assert correction["value"] == (None if corrected else 3600)
    [changed] = [row for row in rows if row.google_data_point_id.endswith("/correction")]
    return changed.id, changed.payload_hash


async def test_canonical_zero_summary_is_diagnostic_and_valid_aliases_conflict(sessions):
    kind = "daily-heart-rate-variability"
    primary = "rootMeanSquareOfSuccessiveDifferencesMilliseconds"
    await store(sessions, kind, summary(kind, **{primary: 0, "rmssd": 31}))
    [stream] = streams(await read(sessions), "hrv_ms")
    assert stream["value"] == 31
    assert [
        (row["field"], row["value"], row.get("assumptions")) for row in stream["observations"]
    ] == [
        ("rmssd", 31, None),
        (primary, None, ["zero_measurement:rootMeanSquareOfSuccessiveDifferencesMilliseconds"]),
    ]
    await store(sessions, kind, summary(kind, **{primary: 30, "rmssd": 31}))
    [stream] = streams(await read(sessions), "hrv_ms")
    assert (stream["value"], stream["state"]) == (None, "conflict")


@pytest.mark.parametrize("scan", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_daily_order_consumer_parity(sessions, reverse, scan):
    await check_consumer_order(sessions, reverse, scan)


async def check_consumer_order(sessions, reverse, scan):
    async with sessions() as session:
        await scans(session, scan)
    try:
        check_budget_order()
        await check_apple_visit_order(sessions, reverse)
        await check_intraday_daily_coverage(sessions, reverse, reverse_insert=scan)
        await check_equal_sleep_ends(sessions, reverse)
    finally:
        async with sessions() as session:
            await scans(session, False)


async def check_apple_visit_order(sessions, reverse):
    visits = []
    identifiers = iter((3, 2, 1) if reverse else (1, 2, 3))

    async def scalar(session, window, budget, model, column):
        metric = {"bpm": "resting_bpm", "metrics": "hrv_ms", "spo2": "spo2"}[column.key]
        visits.append(metric)
        budget.add("apple", str(next(identifiers)), 10)

    zone = ZoneInfo("UTC")
    calendar = CalendarRead(DAY, zone, DashboardSources(metrics={"spo2", "resting_bpm", "hrv_ms"}))
    budget = DailyInputBudget(3, 30)
    async with sessions() as session, session.begin():
        with patch.object(apple_readers, "_preflight_scalar", scalar):
            await apple_readers.preflight_daily(
                session, daily_window(DAY, 1, zone), calendar, budget
            )
    assert visits == ["resting_bpm", "hrv_ms", "spo2"]
    assert (len(budget.inputs), budget.size) == (3, 30)
    assert [row[1] for row in budget.member_rows()] == ["1", "2", "3"]


@pytest.mark.parametrize("ranks", list(permutations((1, 2, 3))))
async def test_adjacent_steps_keep_exact_support_in_every_rank(sessions, ranks):
    await check_adjacent_steps_keep_exact_support_in_every_rank(sessions, ranks)


async def check_adjacent_steps_keep_exact_support_in_every_rank(sessions, ranks):
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = context.traps[Rounded] = True
        await check_intraday_daily_coverage(sessions, False, ranks=ranks)


async def check_intraday_daily_coverage(sessions, reverse, *, reverse_insert=False, ranks=None):
    first_cut = T0 + timedelta(milliseconds=2)
    last_cut = T0 + timedelta(seconds=86399, milliseconds=998)
    stop = T0 + timedelta(days=1)
    points = (
        steps("first", 1, T0, first_cut),
        steps("middle", 1, first_cut, last_cut),
        steps("last", 1, last_cut, stop),
    )
    if ranks is None:
        ranks = (3, 2, 1) if reverse else (1, 2, 3)
    identifiers = iter(ranks[::-1] if reverse_insert else ranks)
    column = RawHealthData.__table__.c.id
    # SQLAlchemy memoizes a column's default on the column at its first insert. Drop the
    # memo inside the patch so these ids apply, and restore it so later inserts in this
    # worker get the real default again.
    with (
        patch.dict(column.__dict__),
        patch.object(column.default, "arg", lambda _: UUID(int=next(identifiers))),
    ):
        column.__dict__.pop("_default_description_tuple", None)
        await store(sessions, "steps", *(points[::-1] if reverse_insert else points))
    [result] = (await call(sessions, "intraday", data_type="steps"))["summaries"]
    assert (result["day_seconds"], result["supported_seconds"], result["gap_seconds"]) == (
        86400,
        86400,
        0,
    )
    assert result["time_weighted_mean"] == 3.472222222222222e-05
    assert [row["record"] for row in result["evidence"]] == [
        "synthetic/steps/first",
        "synthetic/steps/middle",
        "synthetic/steps/last",
    ]
    for args in ({}, {"basis": "streams"}, {"basis": "selected"}):
        [baseline] = (await call(sessions, "baseline", metric="steps", **args))["summaries"]
        assert baseline["value"] == 3
        assert "incomplete_interval_coverage" not in baseline["reason_codes"]
    assert result["conflict_seconds"] == 0


async def test_daily_consumers_share_winner_and_missingness(sessions):
    await check_consumer_missingness(sessions)
    await check_support_threshold(sessions)


async def check_consumer_missingness(sessions):
    kind = "daily-resting-heart-rate"
    previous, first = DAY - timedelta(days=1), DAY - timedelta(days=2)
    following = DAY + timedelta(days=1)
    await store(
        sessions,
        kind,
        summary(kind, "fitbit-zero", beatsPerMinute=0),
        summary(kind, "relay-earlier", source=PHONE, beatsPerMinute=62),
        summary(kind, "relay-winner", source=PHONE, beatsPerMinute=61),
        summary(kind, "relay-z-rejected", source=PHONE, beatsPerMinute=-1),
        summary(kind, "first-zero", day=first, beatsPerMinute=0),
        summary(kind, "last-zero", day=following, beatsPerMinute=0),
    )
    await store(sessions, "steps", steps("observed-zero", 0, T0 - timedelta(days=1)))
    await ingest(sessions, quantity("RestingHeartRate", 58, "count/min", T0 + timedelta(hours=8)))
    context = SurfaceContext(apple_settings())
    async with sessions() as session:
        before = await snapshot(session)
        zone = ZoneInfo("UTC")
        for reader in (google_daily_readers, apple_readers):
            bound = await reader.archive_bounds(session, "heart", following, zone)
            assert (bound.earliest, bound.latest) == (DAY, DAY)
        for reader in (google_daily_readers, apple_readers):
            bound = await reader.archive_bounds(session, "heart", previous, zone)
            assert (bound.earliest, bound.latest) == (None, None)
        bound = await google_daily_readers.archive_bounds(session, "steps", following, zone)
        assert (bound.earliest, bound.latest) == (previous, previous)
    reading = await read_surfaces(sessions, "resting_bpm", previous, DAY, context)
    assert (
        reading.dashboard
        == reading.umay_daily
        == reading.plugin
        == {previous: Cell(None, None), DAY: Cell(Decimal(61), "HEALTH_KIT")}
    )
    assert reading.csv == reading.history == {previous: None, DAY: Decimal(61)}
    assert reading.alternatives == {previous: (), DAY: (("HEALTH_KIT", Decimal(58)),)}
    assert reading.selected_missing == {previous: True, DAY: False}
    assert reading.plugin_provider[DAY] == "GOOGLE"
    assert reading.plugin_evidence_count == {previous: 0, DAY: 1}
    assert reading.derived_selected[DAY]["method_version"] == "google/resting_bpm/beatsPerMinute/1"
    assert reading.derived_selected[DAY]["selected"] == {
        "source": "HEALTH_KIT",
        "provider": "GOOGLE",
    }
    assert reading.daily_selected[DAY]["value"] == 61
    assert reading.inventory["google", kind] == 6
    scope = coverage_of(await call(sessions, "coverage", data_type=kind), "resting_bpm")
    assert (scope["value_days"], scope["sampling"]["sample_count"]) == (1, 2)
    assert scope["exclusions"]["invalid_shape"] == 2
    async with board_client(sessions, sources="apple") as client:
        response = await board(client, days=3)
        rows = {row["date"]: row for row in response.json()["days"]}
        assert [
            (rows[str(day)]["steps"], rows[str(day)]["status"]) for day in (first, previous)
        ] == [(None, "empty"), (0, "missing")]
        exported = await client.get(
            "/api/dashboard/export.csv",
            params={"days": 2, "end_date": str(DAY), "evidence": "true"},
        )
        rows = list(DictReader(StringIO(exported.text.lstrip("﻿"))))
        assert [row["resting_bpm"] for row in rows] == ["61.0", ""]
        assert [loads(row["evidence_digest"])["resting_bpm"] for row in rows] == list(
            reversed(reading.plugin_digests)
        )
        response = await explanation(client, response, "resting_bpm")
        assert response.status_code == 200
        detail = response.json()
        assert detail["google_rivals"] == 1
        assert (detail["displayed"]["value"], detail["displayed"]["source"]) == (61, "HEALTH_KIT")
        assert [
            (row["value"], row["source"], row["provider"]) for row in detail["alternatives"]
        ] == [(58, "HEALTH_KIT", "APPLE")]
    for basis, values in ((None, [None, None]), ("streams", [None, None, 58]), ("selected", [61])):
        args = {"basis": basis} if basis else {}
        interpreted = await read_health(
            sessions,
            {"action": "baseline", "metric": "resting_bpm", **QUERY, **args},
            settings=context.settings,
        )
        assert (
            sorted((row["value"] for row in interpreted["summaries"]), key=lambda v: v or 0)
            == values
        )
        if basis == "selected":
            assert interpreted["summaries"][0]["statistics"]["count"] == 0
            assert "insufficient_baseline_days" in interpreted["summaries"][0]["reason_codes"]
    async with sessions() as session:
        assert await snapshot(session) == before

    await add_garmin_rest(sessions, following, 57)
    direct = following + timedelta(days=1)
    await ingest(
        sessions,
        *(
            quantity("RestingHeartRate", 58, "count/min", T0 + (day - DAY) + timedelta(hours=8))
            for day in (following, direct)
        ),
    )
    wins = await read_surfaces(sessions, "resting_bpm", following, direct, context)
    assert (
        wins.dashboard
        == wins.umay_daily
        == wins.plugin
        == {following: Cell(Decimal(57), "GARMIN"), direct: Cell(Decimal(58), "HEALTH_KIT")}
    )
    assert wins.plugin_provider == {following: "GARMIN", direct: "APPLE"}
    assert wins.alternatives == {following: (("HEALTH_KIT", Decimal(58)),), direct: ()}


@pytest.mark.parametrize("reverse", [False, True])
async def test_apple_equal_sleep_ends_keep_writer_order(sessions, reverse):
    await check_equal_sleep_ends(sessions, reverse)


async def check_equal_sleep_ends(sessions, reverse):
    start, stop = T0 + timedelta(hours=1), T0 + timedelta(hours=4)
    await add_projections(
        sessions,
        [
            projection("x", start, stop, source_record_id="hae:x:night", duration_seconds=10800),
            projection("y", start, stop, source_record_id="hae:y:night", duration_seconds=14400),
        ],
        reverse,
    )
    [result] = (
        await read_health(
            sessions, {"action": "sleep", "basis": "selected", **QUERY}, settings=apple_settings()
        )
    )["summaries"]
    assert result["state"] == "listed"
    assert result["total_seconds"] == 10800
    assert [(row["role"], row["asleep_seconds"]) for row in result["sessions"]] == [
        ("main", 10800),
        ("additional", 10800),
    ]
    assert result["main_session_id"] == result["sessions"][0]["session_id"]
    host, _ = await host_read(
        sessions, "sleep_sessions", first=DAY, include_roles=True, cutoff=T0 + timedelta(days=1)
    )
    assert host["coverage"]["closed_with_value"] == 1
    assert [row["session_id"] for row in host["rows"]] == sorted(
        row["session_id"] for row in host["rows"]
    )
    assert sorted((row["role"], row["value"]) for row in host["rows"]) == [
        ("additional", 10800),
        ("main", 10800),
    ]


async def test_daily_coverage_counts_alias_and_bad_source_independently(sessions):
    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        summary(kind, "bad-only", averagePercentage=0),
        summary(kind, "alias", source=PHONE, averagePercentage=-1, percentage=97),
    )
    async with sessions() as session:
        before = await snapshot(session)
    coverage = coverage_of(await call(sessions, "coverage", data_type=kind), "spo2")
    assert (coverage["value_days"], coverage["sampling"]["sample_count"]) == (1, 1)
    assert coverage["exclusions"]["invalid_shape"] == 1
    assert [row["platform"] for row in coverage["source_regimes"]] == ["HEALTH_KIT"]
    async with sessions() as session:
        assert await snapshot(session) == before


@pytest.mark.parametrize("count,state,listed", [(256, "listed", 256), (257, "over_limit", 0)])
async def test_selected_sleep_preserves_session_output_boundary(sessions, count, state, listed):
    await check_sleep_session_boundary(sessions, count, state, listed)


async def check_sleep_session_boundary(sessions, count, state, listed):
    await store(
        sessions,
        "sleep",
        *(sleep(f"session-{i:03}", T0, T0 + timedelta(hours=4)) for i in range(count)),
    )
    async with sessions() as session:
        [result] = (await sleep_view(session, query=DashboardQuery(DAY, 1, "UTC")))["days"]
    assert (result["total_seconds"], result["sessions_state"]) == (14400, state)
    assert len(result["sessions"]) == listed
    compact = (await call(sessions, "daily"))["derived"]
    assert compact["detail"] == "summary"
    [card] = compact["days"]
    sleep_summary = card["result"]["sleep"]
    assert (sleep_summary["state"], sleep_summary["total_seconds"]) == (state, 14400)
    assert "sessions" not in sleep_summary
    assert card["result"]["selected"]["sleep_seconds"]["evidence"]["count"] == count
    if count == 256:
        assert sleep_summary["session_count"] == 256
    else:
        assert "session_count" not in sleep_summary
    selected_reply = await call(sessions, "sleep", basis="selected")
    if count == 256:
        assert selected_reply["code"] == "response_budget_exceeded"
    else:
        [selected] = selected_reply["summaries"]
        assert selected["total_evidence"]["count"] == 257
        assert (selected["total_seconds"], selected["state"], selected["sessions"]) == (
            14400,
            "over_limit",
            [],
        )


@pytest.mark.parametrize(
    "operand,steps_expected,spo2_expected", [("-1e-1000", 9, 97), ("1e-1000", None, None)]
)
async def test_exact_operands_reach_raw_consumers(sessions, operand, steps_expected, spo2_expected):
    await check_exact_operands(sessions, operand, steps_expected, spo2_expected)


async def check_exact_operands(sessions, operand, steps_expected, spo2_expected):
    kind = "daily-oxygen-saturation"
    interval = {"startTime": T0.isoformat(), "endTime": (T0 + timedelta(hours=1)).isoformat()}
    async with sessions.begin() as session:
        await _insert_exact(
            session,
            "steps",
            point(
                "steps",
                "exact",
                {
                    "interval": interval,
                    "count": "probe",
                    "countSum": 9,
                },
            ),
            operand,
        )
        await _insert_exact(
            session, kind, summary(kind, "exact", averagePercentage="probe", percentage=97), operand
        )
    [intraday] = (await call(sessions, "intraday", data_type="steps"))["summaries"]
    assert intraday["evidence"][0]["value"] == steps_expected
    assert intraday["supported_seconds"] == (3600 if steps_expected == 9 else 0)
    canonical = await read(sessions)
    [step_stream] = streams(canonical, "steps")
    [oxygen_stream] = streams(canonical, "spo2")
    assert (step_stream["value"], oxygen_stream["value"]) == (steps_expected, spo2_expected)
    coverage = coverage_of(await call(sessions, "coverage", data_type=kind), "spo2")
    assert (coverage["value_days"], coverage["exclusions"]["invalid_shape"]) == (
        (1, 0) if spo2_expected == 97 else (0, 1)
    )


async def test_canonical_sleep_compares_exact_timed_stage_total(sessions):
    start = T0 + timedelta(hours=1)
    second = start + timedelta(milliseconds=100)
    stop = start + timedelta(milliseconds=300)
    await store(
        sessions,
        "sleep",
        sleep(
            "stage-exact",
            start,
            stop,
            summary={"minutesAsleep": "0.005"},
            stages=[
                {"type": "deep", "startTime": start.isoformat(), "endTime": second.isoformat()},
                {"type": "light", "startTime": second.isoformat(), "endTime": stop.isoformat()},
            ],
        ),
    )
    [stream] = streams(await read(sessions), "sleep_seconds")
    assert stream["value"] == 0.3
    assert stream["sleep"]["timeline_stage_seconds"] == {"deep": 0.1, "light": 0.2}
    assert stream["sleep"]["timed_asleep_seconds"] == 0.3
    assert stream["sleep"]["estimate_minus_timed_asleep_seconds"] == 0.0


@pytest.mark.parametrize("linked_value", [0, 62])
async def test_linked_device_collision_requires_two_contributing_streams(sessions, linked_value):
    await check_linked_device_collision(sessions, linked_value)


async def check_linked_device_collision(sessions, linked_value):
    kind = "daily-resting-heart-rate"
    sources = [
        {"platform": "FITBIT", "recordingMethod": "DERIVED", "device": {"displayName": name}}
        for name in ("Synthetic A", "Synthetic B")
    ]
    await store(
        sessions,
        kind,
        summary(kind, "a", source=sources[0], beatsPerMinute=61),
        summary(kind, "b", source=sources[1], beatsPerMinute=linked_value),
    )
    async with sessions.begin() as session:
        for source in sources:
            session.add(
                RawSourceDevice(
                    data_type=kind, fingerprint=payload_hash(source), device="d" * 64, decided_at=T0
                )
            )
    for args in ({}, {"basis": "streams"}):
        [row] = (await call(sessions, "baseline", metric="resting_bpm", **args))["summaries"]
        assert row["value"] == (61 if linked_value == 0 else None)
        assert ("same_device_multiple_streams" in row["reason_codes"]) is (linked_value == 62)


async def test_step_diagnostic_does_not_overlap_a_valid_interval(sessions):
    await check_step_diagnostic_overlap(sessions)


async def check_step_diagnostic_overlap(sessions):
    stop = T0 + timedelta(hours=1)
    await store(
        sessions,
        "steps",
        steps("tiny", 5e-324, T0 - timedelta(hours=3), stop),
        steps("valid", 20, T0, stop),
    )
    [stream] = streams(await read(sessions), "steps")
    assert stream["value"] == 20
    assert "overlapping_intervals" not in stream["uncertainties"]
    assert [row["value"] for row in stream["observations"]] == [None, 20]
    assert stream["observations"][0]["assumptions"] == ["numeric_overflow:interval_allocation"]


async def test_step_daily_total_overflow_remains_distinct(sessions):
    await check_step_daily_total_overflow(sessions)


async def check_step_daily_total_overflow(sessions):
    hour = timedelta(hours=1)
    await store(
        sessions,
        "steps",
        steps("a", "1e308", T0, T0 + hour),
        steps("b", "1e308", T0 + hour, T0 + 2 * hour),
    )
    [stream] = streams(await read(sessions), "steps")
    assert stream["value"] is None
    assert "numeric_overflow:daily_total" in stream["uncertainties"]
    assert [row["value"] for row in stream["observations"]] == [1e308, 1e308]


def test_rejected_traced_apple_cell_cannot_become_a_selected_stream():
    read = DailyRead({DAY: {"resting_bpm": DailyValue(0, "HEALTH_KIT", "APPLE")}})
    trace = ArchiveTrace(
        scalars={
            (DAY, "resting_bpm", "HEALTH_KIT"): InputEvidence(
                "example", (f"raw.apple.{UUID(int=1)}.{'a' * 64}",)
            )
        }
    )
    collected = CollectedDays(Policy(), [(read, trace)])
    assert collected.resolve(DAY, "resting_bpm").measurement is None
    assert _additional_streams(SelectedDays(collected, (), SelectedScope((), ())), DAY) == []


@pytest.mark.parametrize("count,extra", [(64, 1e100), (65, 1e100), (65, -1)])
async def test_selected_steps_expand_only_projected_members(sessions, count, extra):
    await check_selected_step_members(sessions, count, extra)


async def check_selected_step_members(sessions, count, extra):
    minute = timedelta(minutes=1)
    await store(
        sessions,
        "steps",
        *(steps(f"minute-{i:02}", 1, T0 + i * minute, T0 + (i + 1) * minute) for i in range(count)),
    )
    stats = await store(sessions, "steps", steps("raw-only", extra, T0 + timedelta(hours=5)))
    assert stats.normalized == 0
    async with sessions() as session:
        rows = (await session.scalars(select(RawHealthData))).all()
        built = await selected_build_context().build(session, DAY, "UTC")
    members = sorted(
        f"raw.google.{row.id}.{row.payload_hash}"
        for row in rows
        if not row.google_data_point_id.endswith("/raw-only")
    )
    digest = sha256(dumps(["set", 1, members], separators=(",", ":")).encode()).hexdigest()
    assert built.selected["steps"].value == count
    assert built.selected["steps"].evidence.count == count
    assert built.selected["steps"].evidence.digest == digest
    settings = apple_settings("none")
    [result] = (
        await read_health(
            sessions,
            {"action": "baseline", "basis": "selected", "metric": "steps", **QUERY},
            settings=settings,
        )
    )["summaries"]
    assert result["value"] == count
    assert sorted(row["record"] for row in result["evidence"]) == members
    assert result["evidence_digest"] == KeyedOracle(settings).digest(digest)


async def insert_retained_number(session, kind, record, spelling):
    body = literal(dumps(record).replace('"probe"', spelling), Text)
    await session.execute(
        insert(RawHealthData).values(
            data_type=kind,
            google_data_point_id=record["name"],
            raw_json=cast(body, RawJSON) if database(session).raw_json_respells_numbers else body,
            payload_hash=sha256(record["name"].encode()).hexdigest(),
            source_start_time=T0,
            source_end_time=T0 + timedelta(hours=1) if kind == "steps" else T0,
            first_seen_at=T0,
            last_seen_at=T0,
        )
    )


async def test_exact_summary_conflict_survives_method_partitioning(sessions):
    await check_exact_method_conflict(sessions)


async def check_exact_method_conflict(sessions):
    kind = "daily-resting-heart-rate"
    async with sessions.begin() as session:
        for name, value in (("a", "60.00000000000000001"), ("b", "60.00000000000000002")):
            await insert_retained_number(
                session,
                kind,
                summary(kind, name, measurementMethod="A", beatsPerMinute="probe"),
                value,
            )
    await store(sessions, kind, summary(kind, "c", measurementMethod="B", beatsPerMinute=57))
    async with sessions() as session:
        book = await scientific_admission(session, DAY, "UTC", metrics={"resting_bpm"})
    [stream_key] = list(book.streams)
    reductions = {
        term.details["measurementMethod"]: daily_admission.admission_for(
            book, stream_key, "scientific", term.key.method
        )
        for term in book.streams[stream_key].members
    }
    assert reductions["A"].value is None and reductions["A"].reasons == ("conflicting_values",)
    assert [member.operand for member in reductions["A"].members] == [
        Decimal("60.00000000000000001"),
        Decimal("60.00000000000000002"),
    ]
    assert reductions["B"].value == 57 and len(reductions["B"].members) == 1
    for args in ({}, {"basis": "streams"}):
        rows = (await call(sessions, "baseline", metric="resting_bpm", **args))["summaries"]
        by_method = {row["method_details"]["measurementMethod"]: row for row in rows}
        assert set(by_method) == {"A", "B"}
        assert by_method["A"]["value"] is None
        assert "conflicting_values" in by_method["A"]["reason_codes"]
        assert [row["value"] for row in by_method["A"]["evidence"]] == [60, 60]
        assert by_method["B"]["value"] == 57
        assert "conflicting_values" not in by_method["B"]["reason_codes"]


@pytest.mark.parametrize("kind", ["daily-oxygen-saturation", "steps"])
async def test_oversized_numeric_token_preserves_valid_neighbor(sessions, kind):
    await check_oversized_numeric_neighbor(sessions, kind)


async def check_oversized_numeric_neighbor(sessions, kind):
    if kind == "steps":
        bad = steps("bad", "probe")
        good = steps("good", 20, T0 + timedelta(hours=2))
    else:
        bad = summary(kind, "bad", averagePercentage="probe")
        good = summary(kind, "good", averagePercentage=97)
    async with sessions.begin() as session:
        await insert_retained_number(session, kind, bad, "9" * 5000)
    await store(sessions, kind, good)
    metric, value = ("steps", 20) if kind == "steps" else ("spo2", 97)
    coverage = coverage_of(await call(sessions, "coverage", data_type=kind), metric)
    assert (coverage["value_days"], coverage["sampling"]["sample_count"]) == (1, 1)
    assert coverage["exclusions"]["invalid_shape"] == 1
    [stream] = streams(await read(sessions), metric)
    assert stream["value"] == value
    assert sorted(row["value"] for row in stream["observations"] if row["value"] is not None) == [
        value
    ]
    if kind == "steps":
        [row] = (await call(sessions, "intraday", data_type=kind))["summaries"]
        assert [item["value"] for item in row["evidence"]] == [None, 20]
        assert row["supported_seconds"] == 3600


@pytest.mark.parametrize("reverse_rank", [False, True])
async def test_retrieval_regimes_are_invariant_to_scan_order(sessions, monkeypatch, reverse_rank):
    await check_retrieval_regime_order(sessions, monkeypatch, reverse_rank)


async def check_retrieval_regime_order(sessions, monkeypatch, reverse_rank=False):
    from derived_records import BAND
    from sqlalchemy import text
    from support.umay_sources import umay_source

    from app.services.synchronization import coverage_raw

    kind = "daily-resting-heart-rate"
    records = [
        summary(kind, "fitbit", beatsPerMinute=61),
        summary(kind, "relay", source=PHONE, beatsPerMinute=62),
        summary(kind, "no-value", source={"platform": "GOOGLE"}, beatsPerMinute=0),
    ]
    ranks = (3, 2, 1) if reverse_rank else (1, 2, 3)
    async with sessions.begin() as session:
        for record, identifier in zip(records, ranks, strict=True):
            await session.execute(
                insert(RawHealthData).values(
                    id=UUID(int=identifier),
                    data_type=kind,
                    google_data_point_id=record["name"],
                    raw_json=record,
                    payload_hash=payload_hash(record),
                    source_start_time=T0 + timedelta(days=3),
                    source_end_time=T0 + timedelta(days=3),
                    first_seen_at=T0,
                    last_seen_at=T0,
                )
            )
    decoded, reports = [], []
    original = coverage_raw.exact_json_loads

    def observe(*args, **kwargs):
        record = original(*args, **kwargs)
        decoded.append(record["name"])
        return record

    monkeypatch.setattr(coverage_raw, "exact_json_loads", observe)
    order = []
    for reverse in (False, True):
        async with sessions() as session:
            await scans(session, reverse)
            if database(session).raw_json_respells_numbers:
                # A deterministic opposing read order is imposed on the raw cursor.
                # Vary scan costs as well so the server can choose distinct access paths.
                await session.execute(
                    text("SET LOCAL enable_seqscan = " + ("off" if reverse else "on"))
                )
                await session.execute(
                    text("SET LOCAL enable_bitmapscan = " + ("on" if reverse else "off"))
                )
                original_stream = session.stream

                async def stream(
                    statement, *, original_stream=original_stream, reverse=reverse, **kwargs
                ):
                    if "civil_day" in statement.selected_columns:
                        column = RawHealthData.id
                        statement = statement.order_by(column.desc() if reverse else column.asc())
                    return await original_stream(statement, **kwargs)

                session.stream = stream
            decoded.clear()
            result = await coverage_report(
                session, supported_data_types(""), kind, dates=CivilDateRange(DAY, DAY, "UTC")
            )
            [reading] = result["types"]
            reports.append(reading["source_regimes"])
            order.append(tuple(decoded))
            assert reading["days"][0]["has_value"] is True
            assert reading["exclusions"]["invalid_shape"] == 1
        assert {row["platform"] for row in reports[-1]} == {"FITBIT", "HEALTH_KIT"}
    assert len(order[0]) == len(order[1]) == 3 and order[0] != order[1]
    assert reports[0] == reports[1]
    assert [row["platform"] for row in reports[0]] == ["HEALTH_KIT", "FITBIT"]
    keyed = coverage_of(await call(sessions, "coverage", data_type=kind), "resting_bpm")
    expected = [(source["platform"], umay_source(source)) for source in (PHONE, BAND)]
    assert [(row["platform"], row["source"]) for row in keyed["source_regimes"]] == expected


async def test_explanation_charges_witness_and_real_version_metadata(sessions):
    await check_explanation_metadata_charge(sessions)


async def check_explanation_metadata_charge(sessions):
    async with sessions.begin() as session:
        fresh = await write_records(
            session,
            [quantity("RestingHeartRate", 58, "count/min", T0)],
            now=T0 + timedelta(microseconds=123456),
        )
        await normalize_records(session, fresh)
    async with sessions() as session:
        raw = await session.scalar(select(AppleRawRecord))
        member = f"raw.apple.{raw.id}.{raw.body_sha256}"
        inputs = {(DAY, "resting_bpm"): InputEvidence("example", (member,))}
        query = version_rows(session, AppleRawRecord, {raw.id: None}, None)
        [row] = (await session.execute(query)).all()
        assert len(member.encode()) == 76
        metadata_bytes = 212 if database(session).raw_json_respells_numbers else 206
        assert len(encode_json(tuple(map(str, row)))) == metadata_bytes
        for limit in (76 + metadata_bytes, 75 + metadata_bytes):
            budget = DailyInputBudget(1, limit)
            assert not raw_witnesses(inputs, budget).refused
            meta = Metadata(budget)
            accepted = await meta.read(session, query, AppleRawRecord.__tablename__)
            if limit == 75 + metadata_bytes:
                assert accepted is None
            else:
                assert accepted == [tuple(row)]
                assert await meta.read(session, query, AppleRawRecord.__tablename__) == accepted
                assert (len(budget.inputs), budget.size) == (1, 76 + metadata_bytes)
                changed = query.add_columns(literal("different"))
                before = budget.inputs.copy(), budget.size, budget.member_rows()
                [(table, identity)] = budget.inputs
                with pytest.raises(
                    DailyInputLimit, match="input_budget_exceeded: inconsistent_input_size"
                ):
                    budget.add_encoding(table, identity, metadata_bytes + 1)
                assert await meta.read(session, changed, AppleRawRecord.__tablename__) is None
                assert (budget.inputs, budget.size, budget.member_rows()) == before
                assert await meta.read(session, query, AppleRawRecord.__tablename__) == accepted


async def add_garmin_rest(sessions, day, value, *, bind_backup=True, primary=False):
    source = f"resting-heart-rate:{day}"
    normalized = garmin_record_key("resting-heart-rate", str(day), "v2")
    async with sessions.begin() as session:
        bodies = {
            "daily-summaries": {"heartRate": {"restingValue": value if primary else 0}},
            "heart-rate": {"restingHeartRate": value},
        }
        raw = {
            kind: GarminRawRecord(
                kind=kind, key=str(day), body=body, body_sha256=payload_hash(body), first_seen_at=T0
            )
            for kind, body in bodies.items()
        }
        session.add_all(raw.values())
        await session.flush()
        session.add_all(
            [
                GarminDailyProjection(
                    source_record_id=source,
                    normalized_key=normalized,
                    raw_record_ids={
                        kind: row.id
                        for kind, row in raw.items()
                        if bind_backup or kind != "heart-rate"
                    },
                ),
                RestingHeartRate(
                    provider="GARMIN",
                    google_data_point_id=normalized,
                    source_record_id=source,
                    timestamp=T0 + (day - DAY),
                    bpm=value if primary else 70,
                ),
            ]
        )


async def check_support_threshold(sessions):
    kind = "daily-resting-heart-rate"
    target = DAY - timedelta(days=30)
    first = target - timedelta(days=14)
    missing = target - timedelta(days=1)
    await resting(sessions, [50] * 13 + [0, 51], start=first)
    for count in (13, 14):
        if count == 14:
            await store(
                sessions, kind, summary(kind, "eligible-neighbor", day=missing, beatsPerMinute=52)
            )
        for args in ({}, {"basis": "streams"}, {"basis": "selected"}):
            result = await call(
                sessions,
                "baseline",
                metric="resting_bpm",
                start_date=str(target),
                end_date=str(target),
                lookback_days=14,
                **args,
            )
            [row] = result["summaries"]
            assert row["value"] == 51 and row["support_days"] == count
            assert row["eligible"] is (count == 14)


@pytest.mark.parametrize("spelling", ['"-0"', "-0", "alias"])
async def test_intraday_step_evidence_normalizes_signed_zero(sessions, spelling):
    await check_step_evidence_zero(sessions, spelling)


async def check_step_evidence_zero(sessions, spelling):
    record = steps("signed-zero", -1 if spelling == "alias" else "-0")
    if spelling == "alias":
        record["steps"]["countSum"] = 9
        await store(sessions, "steps", record)
    else:
        from support.daily_admission import PROBE, retain

        record["steps"]["count"] = PROBE
        async with sessions.begin() as session:
            await retain(session, "steps", record, spelling, T0, T0 + timedelta(hours=1))
    [row] = (await call(sessions, "intraday", data_type="steps"))["summaries"]
    [evidence] = row["evidence"]
    assert evidence["field"] == "count"
    assert evidence["value"] == (9 if spelling == "alias" else 0)
    assert copysign(1, evidence["value"]) == 1
    assert row["supported_seconds"] == 3600


async def test_five_day_three_provider_parity(sessions):
    await check_five_day_parity(sessions)


async def check_five_day_parity(sessions):
    kind = "daily-resting-heart-rate"
    dates = [DAY + timedelta(days=offset) for offset in range(-1, 4)]
    await store(
        sessions,
        kind,
        *(
            summary(kind, day.isoformat(), day=day, beatsPerMinute=61 if day == DAY else 0)
            for day in dates
        ),
    )
    await add_garmin_rest(sessions, dates[1], 56, primary=True)
    await add_garmin_rest(sessions, dates[2], 57)
    await ingest(
        sessions,
        *(
            quantity("RestingHeartRate", 58, "count/min", T0 + (day - DAY) + timedelta(hours=8))
            for day in dates[1:4]
        ),
    )
    context = SurfaceContext(apple_settings())
    builds = await check_five_day_cache(sessions, dates, context)
    reading = await read_surfaces(sessions, "resting_bpm", dates[0], dates[-1], context)
    fixtures = [
        (None, None, None, (), None, (("GOOGLE", None),), False),
        (
            61,
            "FITBIT",
            "GOOGLE",
            (("GARMIN", 56), ("HEALTH_KIT", 58)),
            61,
            (("GOOGLE", 61), ("GARMIN", 56), ("APPLE", 58)),
            True,
        ),
        (
            57,
            "GARMIN",
            "GARMIN",
            (("HEALTH_KIT", 58),),
            None,
            (("GOOGLE", None), ("GARMIN", 57), ("APPLE", 58)),
            False,
        ),
        (58, "HEALTH_KIT", "APPLE", (), None, (("GOOGLE", None), ("APPLE", 58)), False),
        (None, None, None, (), None, (("GOOGLE", None),), False),
    ]
    async with sessions() as session:
        retrieved = await coverage_report(
            session,
            supported_data_types(""),
            kind,
            dates=CivilDateRange(dates[0], dates[-1], "UTC"),
        )
    [report] = retrieved["types"]
    assert report["exclusions"]["invalid_shape"] == 4
    package = package_checks.PackageDayContext.from_settings(context.settings, context.cutoff)
    async with sessions() as session:
        proofs = {
            row["date"]: row async for row in package_checks.iter_package_days(session, package)
        }
    assert list(proofs) == [str(day) for day in dates[1:4]]
    request = {
        "action": "baseline",
        "metric": "resting_bpm",
        "timezone": "UTC",
        "start_date": str(dates[0]),
        "end_date": str(dates[-1]),
    }
    baselines = [
        (await read_health(sessions, request | options, settings=context.settings))["summaries"]
        for options in ({}, {"basis": "streams"}, {"basis": "selected"})
    ]
    await check_five_day_delivery(sessions, request, context, reading)
    async with board_client(sessions, sources="apple") as client:
        csv = await client.get(
            "/api/dashboard/export.csv",
            params={"days": 5, "end_date": str(dates[-1]), "evidence": "true"},
        )
        csv_digests = {
            row["date"]: loads(row["evidence_digest"])["resting_bpm"]
            for row in DictReader(StringIO(csv.text.lstrip("\ufeff")))
        }
        for index, (day, fixture) in enumerate(zip(dates, fixtures, strict=True)):
            value, source, provider, alternatives, google, provider_values, present = fixture
            assert (
                reading.dashboard[day]
                == reading.umay_daily[day]
                == reading.plugin[day]
                == Cell(Decimal(value) if value is not None else None, source)
            )
            assert reading.csv[day] == reading.history[day] == value
            assert reading.plugin_provider[day] == provider
            assert reading.alternatives[day] == alternatives
            assert reading.selected_missing[day] is (value is None)
            assert dict(reading.derived_streams[day]) == dict(provider_values)
            assert reading.plugin_digests[index] == reading.plugin_digests_again[index]
            assert report["days"][index]["has_value"] is present
            default, streams_basis, selected = [
                [row for row in rows if row["date"] == str(day)] for rows in baselines
            ]
            assert [row["value"] for row in default] == [google]
            assert {row["provider"]: row["value"] for row in streams_basis} == dict(provider_values)
            assert [row["value"] for row in selected] == ([] if value is None else [value])
            response = await board(client, end_date=str(day))
            explanation_response = await explanation(client, response, "resting_bpm")
            assert explanation_response.status_code == 200
            result = explanation_response.json()
            assert (
                result["displayed"]["value"],
                result["displayed"]["source"],
                result["displayed"]["provider"],
            ) == (value, source, provider)
            assert [(row["source"], row["value"]) for row in result["alternatives"]] == list(
                alternatives
            )
            cell = builds[day].selected["resting_bpm"]
            assert cell.value == value
            if provider == "GARMIN":
                assert cell.method_version == "garmin/resting_bpm/raw_backup/1"
            digest = csv_digests[str(day)]
            assert digest == reading.plugin_digests[index] == cell.evidence.digest
            assert result["evidence"]["digest"] == digest
            assert reading.daily_selected[day]["evidence"]["digest"] == reading.umay_digests[index]
            await check_five_day_displayed_baseline(
                sessions, response.json(), day, value, context.settings
            )
            if proof := proofs.get(str(day)):
                assert proof["resting_bpm"] == value
                proof = proof["sources"]["resting_bpm"]
                winner = proof["selected"]
                assert (
                    winner["provider"],
                    winner["source"],
                    winner["method"],
                    evidence_for(winner["evidence_ids"]).digest,
                ) == (provider, source, cell.method_version, digest)
                assert [(row["source"], row["value"]) for row in proof["alternatives"]] == list(
                    alternatives
                )
            print(day, fixture, "CSV/host/build/cache/explanation/Umay/package evidence matched")


async def test_five_day_trend_comparison_and_coverage(sessions):
    await check_five_day_trend_comparison_and_coverage(sessions)


async def _seed_five_days(sessions):
    kind = "daily-resting-heart-rate"
    dates = [DAY + timedelta(days=offset) for offset in range(-1, 4)]
    await store(
        sessions,
        kind,
        *(
            summary(kind, day.isoformat(), day=day, beatsPerMinute=61 if day == DAY else 0)
            for day in dates
        ),
    )
    await add_garmin_rest(sessions, dates[1], 56, primary=True)
    await add_garmin_rest(sessions, dates[2], 57)
    await ingest(
        sessions,
        *(
            quantity("RestingHeartRate", 58, "count/min", T0 + (day - DAY) + timedelta(hours=8))
            for day in dates[1:4]
        ),
    )
    return dates


async def check_five_day_trend_comparison_and_coverage(sessions):
    """Closing-list row 7: every day of the five-day fixture as the dashboard endpoint.
    The dashboard's daily value (fill_daily_rows) and the history value (history_data)
    equal the literal oracle on every day up to the endpoint; the outer days are missing,
    never zero; the present values in order are [61, 57, 58]; the trend comparison has
    exactly the adjacent changes whose both endpoints exist (-4, +1). The coverage
    response's per-day presence is the Google archive's own (Sep 29 only, four invalid
    exclusions), separate from the dashboard's presence. The frontend reads null as
    missing (no zero fill)."""
    dates = await _seed_five_days(sessions)
    context = SurfaceContext(apple_settings())
    oracle = dict(zip(dates, (None, 61, 57, 58, None), strict=True))
    for endpoint in dates:
        reading = await read_surfaces(sessions, "resting_bpm", dates[0], endpoint, context)
        shown = [day for day in dates if day <= endpoint]
        for day in shown:
            expected = oracle[day]
            cell = reading.dashboard[day]
            assert cell.value == (Decimal(expected) if expected is not None else None), day
            assert reading.history[day] == expected, (endpoint, day)
        present = [reading.history[day] for day in shown if reading.history[day] is not None]
        assert present == [value for value in (61, 57, 58)][: len(present)]
        changes = [
            reading.history[right] - reading.history[left]
            for left, right in zip(shown, shown[1:], strict=False)
            if reading.history[left] is not None and reading.history[right] is not None
        ]
        assert changes == [-4, 1][: max(0, len(present) - 1)], (endpoint, changes)
    async with sessions() as session:
        retrieved = await coverage_report(
            session,
            supported_data_types(""),
            "daily-resting-heart-rate",
            dates=CivilDateRange(dates[0], dates[-1], "UTC"),
        )
    [report] = retrieved["types"]
    assert [day["has_value"] for day in report["days"]] == [False, True, False, False, False]
    assert report["exclusions"]["invalid_shape"] == 4
    dashboard_presence = [oracle[day] is not None for day in dates]
    assert dashboard_presence == [False, True, True, True, False]
    _frontend_reads_null_as_missing()


def _frontend_reads_null_as_missing():
    from pathlib import Path

    frontend = Path(__file__).resolve().parent.parent / "frontend" / "src"
    assert (
        "const isPresent = day => day.value != null;"
        in (frontend / "metric-history-content.js").read_text()
    )
    assert "first.resting_bpm == null ? '—'" in (frontend / "overview-cards.js").read_text()
    assert (
        "day.has_value == null ? text.value.unknown : day.has_value"
        in (frontend / "coverage.js").read_text()
    )


async def check_five_day_delivery(sessions, request, context, reading):
    daily = {name: request[name] for name in ("start_date", "end_date", "timezone")}
    daily["action"] = "daily"
    full = await read_health(sessions, daily, settings=context.settings)
    assert full["derived"]["detail"] == "full"
    card = full["derived"]
    selections = {row["date"]: row["selection"] for row in full["days"]}
    full_size = codex_health._daily_extra_size(card, selections)
    with (
        patch.object(codex_health, "DERIVED_BUDGET_BYTES", full_size - 1),
        patch.object(codex_health, "get_settings", lambda: context.settings),
    ):
        chat, browser, bridge = await started(sessions)
        compact, success = await tool(chat, bridge, daily)
    assert success and compact["derived"]["detail"] == "summary"
    [receipt] = receipts(browser)[-1]["calls"]
    assert (receipt["outcome"], receipt["counts"]["daily_summaries"]) == ("sent", 3)
    results = {item["date"]: item["result"] for item in compact["derived"]["days"]}
    assert results.keys() == {row["date"] for row in compact["days"]}
    for row in compact["days"]:
        day = date.fromisoformat(row["date"])
        value = row["resting_bpm"]
        assert (Decimal(str(value)) if value is not None else None) == reading.umay_daily[day].value
        assert row["selection"]["resting_bpm"] == reading.daily_selected[day]
        values = tuple(
            (
                stream["provider"],
                Decimal(str(stream["value"])) if stream["value"] is not None else None,
            )
            for stream in results[row["date"]]["streams"]
            if stream["metric"] == "resting_bpm"
        )
        assert values == reading.derived_streams[day]


async def check_five_day_displayed_baseline(sessions, board, day, value, settings):
    row = next(item for item in board["days"] if item["date"] == str(day))
    assert row["resting_bpm"] == value
    displayed = row["sources"]["resting_bpm"].get("selected")
    if displayed is None:
        assert value is None
        return
    claim = DisplayedSelection(
        board["selection_key"], {"resting_bpm": DisplayedSource.model_validate(displayed)}
    )
    indices = {}
    async with sessions() as session:
        baseline = await dashboard_baseline(
            session,
            day,
            "UTC",
            context=selected_build_context(settings),
            displayed=claim,
            row_indices=indices,
        )
    match = baseline["rows"][indices["resting_bpm"]]
    assert (match["metric"], match["value"]) == ("resting_bpm", value)
    if "evidence_digest" in match:
        assert match["evidence_digest"] == displayed["evidence_digest"]


async def check_five_day_cache(sessions, dates, context):
    build = selected_build_context(context.settings)
    first, last = dates[0], dates[-1]
    async with sessions() as session:
        direct = {day: await build.build(session, day, context.zone) for day in dates}
    for selected in (None, build):
        count = await build_range(sessions, first, last, context.zone, context=selected)
        assert count == len(dates)
        async with sessions() as session:
            cold = await derived_range(session, first, last, context.zone, context=selected)
        assert await build_range(sessions, first, last, context.zone, context=selected) == 0
        async with sessions() as session:
            assert await derived_range(session, first, last, context.zone, context=selected) == cold
        for day, item in zip(dates, cold["days"], strict=True):
            assert item["state"] == "current"
            if selected is not None:
                cached = item["result"]
                expected = direct[day].model_dump(mode="json", exclude_unset=True)
                assert cached["selected"] == expected["selected"]
                assert cached["streams"] == expected["streams"]
    return direct


async def test_bounds_and_status_match_admitted_days(sessions):
    await check_bounds_and_status_match_admitted_days(sessions)


async def check_bounds_and_status_match_admitted_days(sessions):
    kind = "daily-resting-heart-rate"
    dates = [DAY + timedelta(days=offset) for offset in (-1, 0, 1)]
    hour = timedelta(hours=1)
    await store(
        sessions,
        kind,
        *(
            summary(kind, str(day), day=day, beatsPerMinute=61 if day == DAY else 0)
            for day in dates
        ),
    )
    await store(
        sessions,
        "steps",
        *(steps(str(day), 0 if day == DAY else -1, T0 + (day - DAY)) for day in dates),
    )
    await store(
        sessions,
        "sleep",
        *(
            sleep(
                str(day),
                T0 + (day - DAY),
                T0 + (day - DAY) + hour,
                summary={"minutesAsleep": 0 if day == DAY else -1},
            )
            for day in dates
        ),
    )
    await ingest(
        sessions,
        quantity("RestingHeartRate", 58, "count/min", T0),
        quantity("StepCount", 0, "count", T0, T0 + hour),
        apple_sleep("AsleepCore", T0, T0 + hour),
    )
    await add_garmin_rest(sessions, DAY, 57)
    async with sessions.begin() as session:
        session.add(
            Steps(
                provider="GARMIN",
                google_data_point_id=garmin_record_key("steps", str(DAY), "v2"),
                source_record_id=f"steps:{DAY}",
                start_time=T0,
                end_time=T0 + hour,
                count=Decimal(0),
            )
        )
    async with sessions() as session:
        for metric, field, values in (
            ("heart", "resting_bpm", {"google": 61, "garmin": 57, "apple": 58}),
            ("steps", "steps", {"google": 0, "garmin": 0, "apple": 0}),
            ("sleep", "sleep_seconds", {"google": 0, "garmin": None, "apple": 3600}),
        ):
            await check_bound_prefixes(session, metric, field, values, dates)


async def check_bound_prefixes(session, metric, field, values, dates):
    zone = ZoneInfo("UTC")
    for archive in ARCHIVES_WITH_APPLE:
        if archive.archive_bounds is None:
            continue
        selection = ArchiveSelection((archive,), CORE)
        admitted = []
        for day in dates:
            calendar = CalendarRead(day, zone, DashboardSources(metrics=(field,)))
            collected = await collect_days(
                session, daily_window(day, 1, zone), Policy(), selection, calendar=calendar
            )
            value = collected.resolve(day, field).resolution.value
            assert value == (values[archive.name] if day == DAY else None)
            if value is not None:
                admitted.append(day)
            bounds = await archive.archive_bounds(session, metric, day, zone)
            assert (bounds.earliest, bounds.latest) == (
                min(admitted, default=None),
                max(admitted, default=None),
            )
    for day in dates:
        bounds = await read_bounds(session, metric, day, zone, ARCHIVES_WITH_APPLE)
        expected = DAY if day >= DAY else None
        assert (bounds.earliest, bounds.latest) == (expected, expected)


@pytest.mark.parametrize("basis", [None, "streams", "selected"])
async def test_rejected_step_span_leaves_one_microsecond_uncovered(sessions, basis):
    last = T0 + timedelta(days=1)
    gap = T0 + timedelta(milliseconds=2)
    after_gap = gap + timedelta(microseconds=1)
    tail = last - timedelta(milliseconds=2)
    await store(
        sessions,
        "steps",
        steps("first", 1, T0, gap),
        steps("rejected", -1, gap, after_gap),
        steps("middle", 1, after_gap, tail),
        steps("tail", 1, tail, last),
    )
    [intraday] = (await call(sessions, "intraday", data_type="steps"))["summaries"]
    assert (intraday["gap_seconds"], intraday["conflict_seconds"]) == (0.000001, 0)
    args = {"basis": basis} if basis is not None else {}
    [row] = (await call(sessions, "baseline", metric="steps", **args))["summaries"]
    assert row["value"] == 3
    assert "incomplete_interval_coverage" in row["reason_codes"]
