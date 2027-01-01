"""Every interpretation action remains available through the injected archive reader."""

import base64
import hashlib
import json
import logging
import re
from asyncio import CancelledError, Event, create_task, current_task, get_running_loop
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from derived_records import DAY, T0, sleep, steps, store, summary
from garmin_records import daily_steps, daily_summary, store_page
from interpretation_records import QUERY, use_parent_cursor_state
from sqlalchemy import select
from support.archive_evidence import selection_tag
from support.selection_oracle import KeyedOracle

from app.core.config import Settings
from app.core.plugin_dispatch_errors import WorkerCapacity, WorkerUnavailable
from app.core.plugin_dispatch_port import InProcessDispatch
from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
from app.core.plugin_types import DEFAULT_BUDGETS
from app.core.plugin_wire import ReplyCode, WorkerCode
from app.models.derived import DerivedDay
from app.parsers.common import payload_hash
from app.services.archive import PluginArchiveError
from app.services.dashboard_views import active_readers
from app.services.interpretation import (
    DaySelections,
    health_interpretation,
    interpretation_inputs,
    interpretation_series,
)
from app.services.interpretation.interpretation_types import ACTIONS, Interpretation
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers import BoundReader, PluginReaders
from app.services.umay.codex_health import HEALTH_TOOL, read_health


@pytest.mark.parametrize("action", sorted(ACTIONS))
async def test_new_actions_are_advertised_and_return_typed_complete_json(sessions, action):
    arguments = dict(QUERY, action=action)
    if action == "relationship":
        arguments.update(metric="resting_bpm", other_metric="hrv_ms", lags=[0, 1])
    assert action in HEALTH_TOOL["inputSchema"]["properties"]["action"]["enum"]
    result = await read_health(sessions, arguments)
    assert result["schema_version"] == "2" and "error" not in result
    assert Interpretation.model_validate(result).action == action
    json.dumps(result, allow_nan=False)


async def test_selected_restart_and_streams_conflict(sessions):
    kind = "daily-oxygen-saturation"
    start = DAY - timedelta(days=2)
    records = [
        summary(kind, "first", start, averagePercentage=94, measurementMethod="fixture-one"),
        summary(
            kind,
            "middle",
            start + timedelta(days=1),
            averagePercentage=96,
            measurementMethod="fixture-two",
        ),
        summary(kind, "last", DAY, averagePercentage=94, measurementMethod="fixture-one"),
        summary(kind, "last-alt", DAY, averagePercentage=95, measurementMethod="fixture-one"),
    ]
    await store(sessions, kind, *records)
    args = dict(QUERY, action="baseline", start_date=str(start), end_date=str(DAY), metric="spo2")
    selected = await read_health(sessions, args | {"basis": "selected"})
    assert [row["date"] for row in selected["summaries"]] == [
        str(start),
        str(start + timedelta(days=1)),
        str(DAY),
    ]
    last = selected["summaries"][-1]
    assert last["support_days"] == 0
    assert "definition_or_method_break" in last["reason_codes"]
    assert last["evidence_digest"] and all(
        item["record"].startswith("raw.") for item in last["evidence"]
    )
    streams = await read_health(sessions, args | {"basis": "streams"})
    assert any("conflicting_values" in row["reason_codes"] for row in streams["summaries"])
    default = await read_health(sessions, args)
    cell = default["selected_interpretation"]["cells"][-1]
    assert cell["evidence_digest"] == last["evidence_digest"]
    assert cell["selected"]["provider"] == last["provider"] == "GOOGLE"


async def test_relationship_cursor_binds_basis_and_regime(sessions):
    kind = "daily-resting-heart-rate"
    await store(sessions, kind, summary(kind, "target", DAY, beatsPerMinute=57))
    args = dict(
        QUERY,
        action="relationship",
        metric="resting_bpm",
        other_metric="resting_bpm",
        lags=[0, 1],
        basis="selected",
        limit=1,
    )
    first = await read_health(sessions, args)
    cursor = first["next_cursor"]
    assert cursor
    assert (await read_health(sessions, args | {"cursor": cursor}))["summary_offset"] == 1
    assert (await read_health(sessions, args | {"cursor": cursor, "basis": "streams"}))[
        "code"
    ] == "cursor_query_mismatch"
    await store(sessions, kind, summary(kind, "later", DAY, beatsPerMinute=62))
    assert (await read_health(sessions, args | {"cursor": cursor}))["code"] == "stale_cursor"


@pytest.mark.parametrize(
    ("action", "query_hash", "snapshot"),
    [
        (
            "baseline",
            "447f369856acf77307e938b41d6406c4d92202a1c43e7f9a4bb2f020b76cf29b",
            "012c8f3f397a0d112ac7a8a95099df65fb9c79794ed44192db7f1ef7477347c4",
        ),
        (
            "analyze",
            "3c4f518a824833e8bed779c3015490d540acc44657e3b9c2a253395111ad04e4",
            "012c8f3f397a0d112ac7a8a95099df65fb9c79794ed44192db7f1ef7477347c4",
        ),
        (
            "relationship",
            "3618a0b6d30fad9c8f4e82287e176339d790ce0ee25b5cbfb939decc87728b34",
            "dee5aad9ae44441e83e17e0ae08eab1a1d5dd09ce1de644606d0fc5e5475a9ec",
        ),
    ],
)
async def test_default_actions_resume_cursors_issued_by_parent(
    sessions, monkeypatch, time_machine, action, query_hash, snapshot
):
    # Captured before the daily validity change with this fixture and a stable input fingerprint in
    # both runs.
    time_machine.move_to(datetime(2026, 10, 5, 12, tzinfo=UTC), tick=False)
    load = health_interpretation.load_inputs

    async def fixed_inputs(*args, **kwargs):
        result = await load(*args, **kwargs)
        result.fingerprint = "fixture-input-state"
        return result

    monkeypatch.setattr(health_interpretation, "load_inputs", fixed_inputs)
    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        summary(kind, "a", DAY, averagePercentage=94, measurementMethod="A"),
        summary(kind, "b", DAY, averagePercentage=96, measurementMethod="B"),
    )
    args = dict(QUERY, action=action, metric="spo2", limit=1, lookback_days=14)
    if action == "relationship":
        args.update(other_metric="spo2", lags=[0])

    def encoded(state):
        return base64.urlsafe_b64encode(
            json.dumps(["interpretation/2", query_hash, state, 1]).encode()
        ).decode()

    parent = encoded(snapshot)
    sealed_parent = encoded(selection_tag("cursor", snapshot))
    for old_cursor in (parent, sealed_parent):
        stale = await read_health(sessions, args | {"cursor": old_cursor})
        assert stale["code"] == "stale_cursor" and stale["reason_codes"] == ["stale_cursor"]
    states = []
    bind = health_interpretation.CursorBinding.snapshot

    def recorded(binding, state):
        states.append(list(state))
        return bind(binding, state)

    monkeypatch.setattr(health_interpretation.CursorBinding, "snapshot", recorded)
    first = await read_health(sessions, args)
    cursor = first["next_cursor"]
    # The new state is the parent's (its pinned digest above) plus both method identifiers,
    # sealed under the installation key; the query hash and the offset are the parent's.
    (state,) = states
    assert state[0] == "fixture-input-state"
    assert tuple(state[2]) == ("source-daily/14", "source-daily/15")
    # The signed summaries are the ones served, and they carry the current generation: the
    # fixture's two Google spo2 streams are labelled /14 in baseline and analyze (the
    # relationship summary names no method), never a parent label.
    assert first["summaries"] == state[1][:1]
    labels = re.findall(r'"source-daily/[0-9]+[^"]*"', json.dumps(state[1]))
    assert (
        labels == ['"source-daily/14"'] * {"baseline": 2, "analyze": 2, "relationship": 0}[action]
    )
    # Summaries name the daily method: with the parent's identifiers they are the parent's.
    parent_state = json.loads(
        json.dumps(state[:2] + state[3:])
        .replace('"source-daily/14"', '"source-daily/12"')
        .replace('"source-daily/15', '"source-daily/13')
    )
    assert payload_hash(parent_state) == snapshot
    expected = encoded(selection_tag("cursor", payload_hash(state)))
    assert cursor == expected
    result = await read_health(sessions, args | {"cursor": cursor, "limit": 2})
    assert result["summary_offset"] == 1
    assert len(result["summaries"]) == min(2, result["total_summaries"] - 1)
    assert result["summaries"] == state[1][1:3]


@pytest.mark.parametrize(
    "previous_method",
    [("METHOD", "source-daily/12"), ("SELECTED_METHOD", "source-daily/13"), None],
    ids=["canonical", "selected", "parent"],
)
async def test_sleep_cursor_changes_generation_and_archive_cursor_survives(
    sessions, monkeypatch, previous_method
):
    first = DAY - timedelta(days=1)
    await store(
        sessions,
        "sleep",
        sleep("earlier-night", T0 - timedelta(hours=5), T0 - timedelta(hours=2), duration="10800s"),
        sleep("later-night", T0 + timedelta(hours=1), T0 + timedelta(hours=4), duration="10800s"),
    )
    args = dict(QUERY, start_date=str(first), limit=1)
    analysis = dict(args, action="sleep")
    archive = dict(
        args, action="records", data_type="sleep", provider="google", archive_protocol="bounded/1"
    )
    with monkeypatch.context() as previous:
        if previous_method is None:
            use_parent_cursor_state(previous)
        else:
            previous.setattr(health_interpretation, *previous_method)
        old_sleep = (await read_health(sessions, analysis))["next_cursor"]
        old_archive = (await read_health(sessions, archive))["next_cursor"]
    assert old_sleep and old_archive
    assert (await read_health(sessions, analysis | {"cursor": old_sleep}))["code"] == "stale_cursor"
    current = (await read_health(sessions, analysis))["next_cursor"]
    assert current and current != old_sleep
    resumed = await read_health(sessions, analysis | {"cursor": current, "limit": 2})
    assert resumed["summary_offset"] == 1
    expected = (await read_health(sessions, archive | {"limit": 2}))["records"]
    continued = await read_health(sessions, archive | {"cursor": old_archive})
    assert continued["records"] == expected[1:]


async def test_explicit_bases_charge_a_large_cross_midnight_interval_once(sessions):
    first = DAY - timedelta(days=1)
    interval = steps("cross-midnight", 240, T0 - timedelta(hours=1), T0 + timedelta(hours=1))
    await store(sessions, "steps", interval | {"synthetic_padding": "x" * (9 * 1024 * 1024)})
    args = dict(QUERY, action="baseline", start_date=str(first), metric="steps", lookback_days=14)
    await read_health(sessions, args)
    # Caches built before P07 carry totals but lack input identities.
    async with sessions.begin() as session:
        rows = await session.scalars(select(DerivedDay).where(DerivedDay.day.in_((first, DAY))))
        for row in rows:
            row.result = {
                key: value for key, value in row.result.items() if key != "_scoped_input_members"
            }
    for basis in ("selected", "streams"):
        result = await read_health(sessions, args | {"basis": basis})
        assert [(row["date"], row["value"]) for row in result["summaries"]] == [
            (str(first), 120),
            (str(DAY), 120),
        ]


@pytest.mark.parametrize(("limit", "maximum"), [("MAX_INPUT_RECORDS", 1), ("MAX_INPUT_BYTES", 1)])
async def test_selected_inputs_still_obey_budget(sessions, monkeypatch, limit, maximum):
    first = DAY - timedelta(days=1)
    await store_page(sessions, "steps", [daily_steps(first), daily_steps(DAY)], T0)
    async with sessions.begin() as session:
        await normalize_window(session, first, DAY)
    args = dict(QUERY, action="baseline", start_date=str(first), metric="steps", basis="selected")
    initial = await read_health(sessions, args)
    assert [row["provider"] for row in initial["summaries"]] == ["GARMIN", "GARMIN"]
    monkeypatch.setattr(interpretation_inputs, limit, maximum)
    assert (await read_health(sessions, args))["code"] == "input_budget_exceeded"


async def test_default_adds_selection_without_changing_dev_spo2_summaries(sessions):
    kind = "daily-oxygen-saturation"
    await store(
        sessions,
        kind,
        summary(kind, "a", averagePercentage=94, measurementMethod="A"),
        summary(kind, "b", averagePercentage=96, measurementMethod="B"),
    )
    result = await read_health(sessions, dict(QUERY, action="baseline", metric="spo2"))
    (cell,) = result.pop("selected_interpretation")["cells"]
    assert cell["value"] == 96
    assert {row["value"] for row in result["summaries"]} == {94, 96}
    # Captured for this fixture before adding selected interpretation. Daily validity, unit F:
    # only summaries[0] and summaries[1]
    # method_version move source-daily/12 -> source-daily/14; with those two put back the
    # result hashes to the earlier digest again.
    assert [row["method_version"] for row in result["summaries"]] == ["source-daily/14"] * 2
    reverted = json.loads(json.dumps(result))
    for row in reverted["summaries"]:
        row["method_version"] = "source-daily/12"
    assert hashlib.sha256(json.dumps(reverted, ensure_ascii=False).encode()).hexdigest() == (
        "7f442d50a74bb31c63b55bbce567224a601e8ef30cf5167dc25e3f4b51c2ab61"
    )
    assert hashlib.sha256(json.dumps(result, ensure_ascii=False).encode()).hexdigest() == (
        "0192c8bcf17baa85398aae8e732cba17cf3f88c5275341ab3c959ce7e19a0e53"
    )


RESTING = "daily-resting-heart-rate"
YESTERDAY = DAY - timedelta(days=1)
RESTING_QUERY = dict(QUERY, metric="resting_bpm", basis="selected")


def source_order(order):
    return Settings(_env_file=None, app_env="test", source_precedence_health=order)


def resting_reader(
    monkeypatch,
    days,
    *,
    fails=False,
    metric="resting_bpm",
    fail_chunk=False,
    on_daily=None,
    observed_metric="resting_bpm",
):
    calls = []
    published = SimpleNamespace(plugin_id="example.synthetic")

    # These tests check which windows are read and what the answer says, not host speed. The
    # product gives all of a request's windows one second together; one full garbage collection
    # in a long-lived test worker can outlast that. Both holders of that second get a minute more.
    class Unhurried(PluginReaders):
        async def qualification_daily(self, window, *, deadline):
            return await super().qualification_daily(window, deadline=deadline + 60)

    class Runtime:
        def snapshot(self):
            return {published.plugin_id: published}

        @asynccontextmanager
        async def admit(self, *_args, **_kwargs):
            yield SimpleNamespace(deadline=get_running_loop().time() + 5)

    class Admission(active_readers._ReaderAdmission):
        @property
        def remote(self):
            return True

        @property
        def dispatch(self):
            return InProcessDispatch()

    async def daily(_context, window):
        bounds = (window.start.date(), window.stop.date())
        calls.append(bounds)
        if on_daily is not None:
            await on_daily(bounds)
        if (bounds[1] - bounds[0]).days > DEFAULT_BUDGETS.metric_days or (
            fail_chunk and bounds[1] == DAY + timedelta(days=1)
        ):
            raise PluginArchiveError(ReplyCode.ARCHIVE_QUERY_WINDOW.value)
        if fails:
            raise WorkerUnavailable(WorkerCode.TIMEOUT)
        return [
            DailyRead(
                {
                    day: {observed_metric: DailyValue(57, "EXAMPLE_SENSOR", "EXAMPLE")}
                    for day in days
                    if bounds[0] <= day < bounds[1]
                }
            )
        ]

    def snapshot():
        budget = active_readers._ReadBudget(1, end=get_running_loop().time() + 61)
        reader = BoundReader(
            LegacySourceBinding(published.plugin_id, "EXAMPLE", "synthetic:", "EXAMPLE_SENSOR"),
            object(),
            ArchiveReaders("synthetic", daily=daily),
            admission=Admission(Runtime(), published, budget, None, None),
            daily_metrics=(metric,),
        )
        return active_readers.ReadSnapshot(Unhurried([reader]), frozenset(), object())

    monkeypatch.setattr(active_readers, "current_readers", snapshot)
    return calls


async def store_resting(sessions, offsets):
    await store(
        sessions,
        RESTING,
        *(
            summary(RESTING, str(i), DAY - timedelta(days=i), beatsPerMinute=71 + i % 9)
            for i in offsets
        ),
    )


async def store_direct_resting(sessions, days, *, padding=0):
    await store_page(
        sessions,
        "daily-summaries",
        [
            daily_summary(day, resting=51 + i % 9) | {"pad": "x" * padding}
            for i, day in enumerate(days)
        ],
        T0 + timedelta(days=bool(padding)),
    )
    async with sessions.begin() as session:
        await normalize_window(session, min(days), max(days))


def evaluated_rows(answer, metric="resting_bpm"):
    return [
        row
        for row in answer.get("summaries", [])
        if row["date"] == str(DAY) and row["metric"] == metric
    ]


def missing_cell(day, metric, reason):
    return {"date": str(day), "metric": metric, "missing_reason": reason}


@pytest.mark.parametrize("output_days", [34, 35])
async def test_selected_resting_read_skips_steps_only_reader(sessions, monkeypatch, output_days):
    await store_resting(sessions, range(32))
    calls = resting_reader(monkeypatch, set(), metric="steps")
    answer = await read_health(
        sessions,
        RESTING_QUERY
        | {
            "action": "baseline",
            "start_date": str(DAY - timedelta(days=output_days - 1)),
            "limit": 1,
        },
    )
    assert answer["total_summaries"] == 32
    assert calls == []


@pytest.mark.parametrize(("output_days", "lookback"), [(77, 14), (90, 56)])
@pytest.mark.parametrize("fail_chunk", [False, True])
async def test_selected_long_reader_qualifies_consecutive_chunks(
    sessions, monkeypatch, output_days, lookback, fail_chunk
):
    first = DAY - timedelta(days=output_days - 1)
    window_first = first - timedelta(days=lookback)
    split = window_first + timedelta(days=DEFAULT_BUDGETS.metric_days)
    # Keep one evaluated value in each chunk, with history for both.
    await store_resting(sessions, [0, *range(output_days - 1, output_days + lookback)])
    args = RESTING_QUERY | {
        "action": "baseline",
        "start_date": str(first),
        "lookback_days": lookback,
    }
    settings = source_order("EXAMPLE_SENSOR,FITBIT")
    expected = await read_health(sessions, args, settings=settings)
    plugin_day = first + timedelta(days=1)
    calls = resting_reader(
        monkeypatch, {plugin_day} if fail_chunk else set(), fail_chunk=fail_chunk
    )
    actual = await read_health(sessions, args, settings=settings)
    assert calls == [(window_first, split), (split, DAY + timedelta(days=1))]
    if not fail_chunk:
        assert actual == expected
        return
    assert actual["summaries"] == [row for row in expected["summaries"] if row["date"] < str(split)]
    failed_days = [split + timedelta(days=i) for i in range((DAY - split).days + 1)]
    assert actual["selected_interpretation"]["cells"] == [
        missing_cell(day, "resting_bpm", "plugin_reader_not_cached")
        for day in [plugin_day, *failed_days]
    ]


async def test_selected_reader_retries_admission_after_dispatch_capacity(sessions, monkeypatch):
    first = DAY - timedelta(days=DEFAULT_BUDGETS.metric_days + 1)
    await store_resting(sessions, range(2))
    for offset in range(2):
        start = T0 - timedelta(days=offset)
        await store(
            sessions, "steps", steps(str(offset), 731 + offset, start, start + timedelta(days=1))
        )

    async def dispatch(bounds):
        if bounds[0] == first:
            raise WorkerCapacity(ReplyCode.RUNTIME_CAPACITY)

    calls = resting_reader(monkeypatch, set(), on_daily=dispatch)
    args = RESTING_QUERY | {
        "action": "relationship",
        "other_metric": "steps",
        "lags": [0],
        "start_date": str(first),
    }
    answer = await read_health(sessions, args, settings=source_order("EXAMPLE_SENSOR,FITBIT"))
    assert calls == [(first, YESTERDAY), (YESTERDAY, DAY + timedelta(days=1))]
    assert [
        (pair["x_date"], pair["y_date"]) for row in answer["summaries"] for pair in row["pairs"]
    ] == [
        (str(YESTERDAY), str(YESTERDAY)),
        (str(DAY), str(DAY)),
    ]
    assert answer["selected_interpretation"]["cells"] == [
        missing_cell(first + timedelta(days=i), "resting_bpm", "plugin_reader_not_cached")
        for i in range(DEFAULT_BUDGETS.metric_days)
    ]


@pytest.mark.parametrize("plugin_wins", [True, False])
async def test_selected_baseline_does_not_depend_on_output_period(
    sessions, monkeypatch, plugin_wins
):
    oldest = DAY - timedelta(days=31)
    previous = {DAY - timedelta(days=i) for i in range(1, 32)}
    await store_direct_resting(sessions, sorted(previous | {DAY}))
    calls = resting_reader(monkeypatch, previous if plugin_wins else set())
    settings = source_order("EXAMPLE_SENSOR,GARMIN")
    rows = []
    for first in (DAY, oldest):
        args = RESTING_QUERY | {"action": "baseline", "start_date": str(first), "limit": 4}
        calls.clear()
        answer = await read_health(sessions, args, settings=settings)
        requests = 1
        while not evaluated_rows(answer) and (cursor := answer.get("next_cursor")):
            answer = await read_health(sessions, args | {"cursor": cursor}, settings=settings)
            requests += 1
        assert len(calls) == requests and set(calls) == {calls[0]}
        (row,) = evaluated_rows(answer)
        rows.append(row)
    for key in ("support_days", "comparison_dates", "statistics", "percentile", "eligible"):
        assert rows[0][key] == rows[1][key]
    assert rows[0]["support_days"] == (0 if plugin_wins else 31)
    if plugin_wins:
        assert rows[0]["statistics"]["median"] is None and rows[0]["percentile"] is None
    assert calls[0] == (oldest - timedelta(days=56), DAY + timedelta(days=1))


@pytest.mark.parametrize(
    ("middle", "support", "reason"),
    [
        ("other_source", 0, None),
        ("refused_with_core", None, "input_budget_exceeded"),
        ("refused_only", None, "input_budget_exceeded"),
        ("plugin_with_core", 0, None),
        ("plugin_only", 0, None),
        ("evidence", None, "selected_evidence_unavailable"),
        ("evidence-at-gate", None, "selected_evidence_unavailable"),
        ("empty", 1, None),
        ("refused_lower", 2, None),
    ],
)
async def test_selected_run_breaks_at_every_unestablished_day(
    sessions, monkeypatch, middle, support, reason
):
    offsets = (2, 0) if middle in {"refused_only", "plugin_only", "empty"} else (2, 1, 0)
    await store_resting(sessions, offsets)
    settings = source_order("EXAMPLE_SENSOR,GARMIN,FITBIT")
    if middle == "refused_lower":
        settings = source_order("FITBIT,GARMIN")
    if middle == "other_source" or middle.startswith("refused"):
        await store_direct_resting(
            sessions, [YESTERDAY], padding=0 if middle == "other_source" else 17 * 1024 * 1024
        )
    if middle.startswith("plugin"):
        resting_reader(monkeypatch, {YESTERDAY})
    if middle == "evidence":
        original_observation = interpretation_series._selected_observation

        def unreproducible_cell(cell, groups, book, day, derived):
            # The middle day's verified proof is corrupted: its claimed digest no longer
            # names the sealed winner's proof set.
            if day == YESTERDAY:
                cell = {**cell, "evidence": {**cell["evidence"], "digest": "0" * 64}}
            return original_observation(cell, groups, book, day, derived)

        monkeypatch.setattr(interpretation_series, "_selected_observation", unreproducible_cell)
    if middle == "evidence-at-gate":
        original = interpretation_series.publish

        def unreproducible(plan, window, card, **kwargs):
            # The middle day's claimed proof is corrupted at the publication gate's own
            # boundary: its digest no longer names the sealed winner's proof set.
            for item in card.get("days", ()):
                if item["date"] == str(YESTERDAY) and item.get("result"):
                    cell = item["result"]["selected"]["resting_bpm"]
                    cell["evidence"] = {**cell["evidence"], "digest": "0" * 64}
            return original(plan, window, card, **kwargs)

        monkeypatch.setattr(interpretation_series, "publish", unreproducible)
    for first in (DAY, YESTERDAY):
        answer = await read_health(
            sessions,
            RESTING_QUERY | {"action": "baseline", "start_date": str(first), "lookback_days": 14},
            settings=settings,
        )
        rows = evaluated_rows(answer)
        if reason is None:
            assert [row["support_days"] for row in rows] == [support]
        else:
            assert rows == []
            assert (
                missing_cell(DAY, "resting_bpm", reason)
                in answer["selected_interpretation"]["cells"]
            )


async def test_selected_answers_never_disagree_across_requests(sessions):
    await store_resting(sessions, range(32))
    settings = source_order("GARMIN,FITBIT")
    for padding in (0, 17 * 1024 * 1024):
        await store_direct_resting(sessions, [YESTERDAY], padding=padding)
        for first in (DAY, YESTERDAY):
            answer = await read_health(
                sessions,
                RESTING_QUERY | {"action": "baseline", "start_date": str(first)},
                settings=settings,
            )
            if padding:
                assert evaluated_rows(answer) == []
                assert (
                    missing_cell(DAY, "resting_bpm", "input_budget_exceeded")
                    in answer["selected_interpretation"]["cells"]
                )
            else:
                (row,) = evaluated_rows(answer)
                assert (row["support_days"], row["percentile"]) == (0, None)


async def test_selected_older_prefix_can_change_scope_admission(sessions):
    older = DAY - timedelta(days=15)
    await store_resting(sessions, (0,))
    await store(
        sessions,
        RESTING,
        summary(RESTING, "large", DAY - timedelta(days=2), beatsPerMinute=65)
        | {"pad": "x" * (9 * 1024 * 1024)},
    )
    await store_direct_resting(sessions, [YESTERDAY, older], padding=8 * 1024 * 1024)
    settings = source_order("GARMIN,FITBIT")
    selections = []
    for first in (DAY, YESTERDAY):
        answer = await read_health(
            sessions,
            RESTING_QUERY | {"action": "baseline", "start_date": str(first), "lookback_days": 14},
            settings=settings,
        )
        assert evaluated_rows(answer) == []
        selections.append(answer["selected_interpretation"]["cells"])
    reason = "input_budget_exceeded"
    assert selections == [
        [missing_cell(DAY, "resting_bpm", reason)],
        [missing_cell(YESTERDAY, "resting_bpm", reason), missing_cell(DAY, "resting_bpm", reason)],
    ]


@pytest.mark.parametrize("cancel_reader", [True, False], ids=["reader-withdrawn", "caller"])
async def test_selected_qualification_distinguishes_reader_and_caller_cancellation(
    sessions, monkeypatch, cancel_reader
):
    await store_direct_resting(sessions, [DAY])
    await store(
        sessions,
        "steps",
        *(
            steps(str(i), 700 + i, T0 - timedelta(days=i), T0 - timedelta(days=i - 1))
            for i in range(15)
        ),
    )
    args = dict(QUERY, action="baseline", basis="selected", lookback_days=14)
    settings = source_order("EXAMPLE_SENSOR,GARMIN,FITBIT")
    original = await read_health(sessions, args, settings=settings)
    before_steps = [row for row in original["summaries"] if row["metric"] == "steps"]
    assert before_steps and evaluated_rows(original)
    started, finished = Event(), Event()
    reader_task = None

    async def blocked(_bounds):
        nonlocal reader_task
        reader_task = current_task()
        started.set()
        try:
            await Event().wait()
        finally:
            finished.set()

    resting_reader(monkeypatch, set(), on_daily=blocked)
    read = create_task(read_health(sessions, args, settings=settings))
    await started.wait()
    assert reader_task is not None and reader_task is not read
    if not cancel_reader:
        read.cancel()
        with pytest.raises(CancelledError):
            await read
        assert finished.is_set()
        return

    reader_task.cancel()
    answer = await read
    assert finished.is_set()
    assert json.dumps(
        [row for row in answer["summaries"] if row["metric"] == "steps"]
    ) == json.dumps(before_steps)
    assert not evaluated_rows(answer)
    assert answer["selected_interpretation"]["cells"] == [
        missing_cell(DAY, "resting_bpm", "plugin_reader_not_cached")
    ]


async def test_selected_plugin_failure_is_local(sessions, monkeypatch):
    await store_resting(sessions, range(1, 16))
    await store_direct_resting(sessions, [DAY])
    intervals = []
    for i in range(16):
        start = datetime.combine(DAY - timedelta(days=i), time.min, UTC)
        intervals.append(
            steps(str(i), 1000 if i < 2 else 700 + i, start, start + timedelta(days=1))
        )
    await store(sessions, "steps", *intervals)
    args = dict(QUERY, action="analyze", start_date=str(YESTERDAY), lookback_days=14)
    settings = source_order("FITBIT,EXAMPLE_SENSOR,GARMIN")
    original = {
        basis: await read_health(sessions, args | {"basis": basis}, settings=settings)
        for basis in ("streams", "selected")
    }
    calls = resting_reader(monkeypatch, set(), fails=True)
    for basis, before in original.items():
        after = await read_health(sessions, args | {"basis": basis}, settings=settings)
        assert json.dumps([r for r in after["summaries"] if r["metric"] == "steps"]) == json.dumps(
            [r for r in before["summaries"] if r["metric"] == "steps"]
        )
        if basis == "streams":
            assert after == before and not calls
            continue
        assert after["selected_interpretation"]["cells"] == [
            missing_cell(DAY, "resting_bpm", "plugin_reader_not_cached")
        ]
        assert calls == [(YESTERDAY - timedelta(days=14), DAY + timedelta(days=1))]
        assert not evaluated_rows(after)
        assert any(row["metric"] == "resting_bpm" for row in after["summaries"])
        assert after["candidates"]
        page = await read_health(sessions, args | {"basis": basis, "limit": 1}, settings=settings)
        for row in after["summaries"]:
            assert page["summaries"] == [row]
            for candidate in page["candidates"]:
                index = candidate["summary_index"]
                assert after["summaries"][index]["metric"] == "steps"
                assert candidate["evidence_dates"][0] == after["summaries"][index]["date"]
            if cursor := page["next_cursor"]:
                page = await read_health(
                    sessions,
                    args | {"basis": basis, "limit": 1, "cursor": cursor},
                    settings=settings,
                )


def test_selected_series_refuses_a_partial_record():
    derived = {
        "timezone": "UTC",
        "days": [
            {"date": str(day), "result": {"streams": [], "selected": {}}}
            for day in (YESTERDAY, DAY)
        ],
    }
    metrics = {"steps"}
    record = DaySelections(YESTERDAY, DAY, frozenset(metrics), {})
    with pytest.raises(RuntimeError, match="^selection_record_incomplete$"):
        interpretation_series.selected_series(
            derived, interpretation_inputs.Inputs([], [], [], {}, ""), metrics, record=record
        )


async def test_selected_resting_cursor_survives_an_unrelated_steps_import(sessions):
    await store_resting(sessions, (0, 1, 2))
    args = RESTING_QUERY | {
        "action": "baseline",
        "start_date": str(DAY - timedelta(days=2)),
        "lookback_days": 14,
        "limit": 1,
    }
    first = await read_health(sessions, args)
    request = args | {"cursor": first["next_cursor"]}
    continued = await read_health(sessions, request)
    assert continued["summary_offset"] == 1 and continued["next_cursor"]

    unrelated = DAY - timedelta(days=7)
    await store_page(sessions, "steps", [daily_steps(unrelated, steps=127)], T0)
    async with sessions.begin() as session:
        await normalize_window(session, unrelated, unrelated)
    assert json.dumps(await read_health(sessions, request)) == json.dumps(continued)

    await store(sessions, RESTING, summary(RESTING, "0", DAY, beatsPerMinute=69))
    assert (await read_health(sessions, request))["code"] == "stale_cursor"


async def test_selected_cursor_expires_when_history_state_changes(sessions, monkeypatch):
    await store_resting(sessions, (1, 0))
    days = set()
    resting_reader(monkeypatch, days)
    args = RESTING_QUERY | {
        "action": "baseline",
        "start_date": str(YESTERDAY),
        "lookback_days": 14,
        "limit": 1,
    }
    settings = source_order("EXAMPLE_SENSOR,FITBIT")
    first = await read_health(sessions, args, settings=settings)
    cursor = first["next_cursor"]
    assert cursor
    request = args | {"cursor": cursor}
    continued = await read_health(sessions, request, settings=settings)
    assert continued["summary_offset"] == 1
    days.add(YESTERDAY - timedelta(days=1))
    assert (await read_health(sessions, request, settings=settings)).get("code") == "stale_cursor"


async def test_selected_relationship_does_not_pool_runs_across_plugin_or_refusal(
    sessions, monkeypatch
):
    first = DAY - timedelta(days=3)
    await store_resting(sessions, range(4))
    await store_direct_resting(sessions, [YESTERDAY], padding=17 * 1024 * 1024)
    await store_page(
        sessions,
        "steps",
        [daily_steps(first + timedelta(days=i), steps=100 + i) for i in range(4)],
        T0,
    )
    async with sessions.begin() as session:
        await normalize_window(session, first, DAY)
    plugin_day = DAY - timedelta(days=2)
    calls = resting_reader(monkeypatch, {plugin_day})
    args = RESTING_QUERY | {
        "action": "relationship",
        "start_date": str(first),
        "other_metric": "steps",
    }
    answer = await read_health(
        sessions, args, settings=source_order("EXAMPLE_SENSOR,GARMIN,FITBIT")
    )
    assert [[pair["x_date"] for pair in row["pairs"]] for row in answer["summaries"]] == [
        [str(first)],
        [str(DAY)],
    ]
    assert answer["selected_interpretation"]["cells"] == [
        missing_cell(plugin_day, "resting_bpm", "plugin_reader_not_cached"),
        missing_cell(YESTERDAY, "resting_bpm", "input_budget_exceeded"),
    ]
    assert calls == [(first, DAY + timedelta(days=1))]


@pytest.mark.parametrize(
    "fields",
    [
        {"basis": "streams"},
        {"metric": "steps"},
        {"other_metric": "sleep_seconds"},
        {"other_source": "FITBIT"},
        {"other_definition": "stages"},
        {"lags": [1]},
    ],
)
async def test_selected_sleep_rejects_streams_other_metrics_and_pairs(sessions, fields):
    query = dict(QUERY, action="sleep", basis="selected") | fields
    assert (await read_health(sessions, query))["code"] == "invalid_query"


async def test_selected_sleep_filters_follow_qualification_and_steps_keep_cursor(sessions):
    from derived_records import sleep

    await store(sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=6)))
    args = dict(
        QUERY,
        action="sleep",
        basis="selected",
        metric="sleep_seconds",
        end_date=str(DAY + timedelta(days=1)),
        limit=1,
    )
    page = await read_health(sessions, args)
    (row,) = page["summaries"]
    assert row["source"] == "FITBIT"
    assert (await read_health(sessions, args | {"source": "GARMIN"}))["summaries"][0][
        "state"
    ] == "empty"
    assert (await read_health(sessions, args | {"definition": "unrelated"}))["summaries"][0][
        "state"
    ] == "empty"
    continuation = args | {"cursor": page["next_cursor"]}
    await store(sessions, "steps", steps())
    assert (await read_health(sessions, continuation))["summaries"][0]["state"] == "empty"
    await store(sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=7)))
    assert (await read_health(sessions, continuation))["code"] == "stale_cursor"


@pytest.mark.parametrize(
    ("reader_metric", "mode", "state"),
    [
        ("sleep_seconds", "wins", "displaced"),
        ("sleep_seconds", "fails", "uncertain"),
        ("sleep_seconds", "empty", "listed"),
        ("steps", "unrelated", "listed"),
    ],
)
async def test_selected_sleep_plugin_qualifies_without_supplying_intervals(
    sessions, monkeypatch, reader_metric, mode, state
):
    from derived_records import sleep

    await store(sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=5)))
    calls = resting_reader(
        monkeypatch,
        {DAY} if mode == "wins" else set(),
        fails=mode == "fails",
        metric=reader_metric,
        observed_metric="sleep_seconds",
    )
    args = dict(QUERY, action="sleep", basis="selected")
    settings = source_order("EXAMPLE_SENSOR,FITBIT")
    result = await read_health(sessions, args, settings=settings)
    (row,) = result["summaries"]
    assert row["state"] == state
    if mode in {"wins", "fails"}:
        assert row == {
            "kind": "selected_sleep_issue",
            "date": str(DAY),
            "state": state,
            "reason": "plugin_reader_not_cached",
        }
    else:
        assert row["asleep_seconds"] == 18000
    numeric, qualification = result["provider_scope"]["parts"]
    assert "plugin" not in numeric["included"]
    assert ("plugin" in qualification["included"]) == (mode != "unrelated")
    assert calls == ([] if mode == "unrelated" else [(DAY, DAY + timedelta(days=1))])


@pytest.mark.parametrize(
    ("refused", "seed", "state"),
    [
        ("google", False, "uncertain"),
        ("garmin", True, "uncertain"),
        ("garmin", True, "listed"),
    ],
)
async def test_selected_sleep_budget_cut_cannot_promote_a_runner_up(
    sessions, monkeypatch, refused, seed, state
):
    from derived_records import sleep

    if seed:
        await store(sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=5)))
    original = health_interpretation.scientific_range

    async def limited(*args, **kwargs):
        result = await original(*args, **kwargs)
        result["days"][0]["result"]["scope"]["skipped"].append(
            (refused + ".sleep_seconds", "input_budget_exceeded")
        )
        return result

    monkeypatch.setattr(health_interpretation, "scientific_range", limited)
    order = "GARMIN,FITBIT" if state == "uncertain" else "FITBIT,GARMIN"
    result = await read_health(
        sessions, dict(QUERY, action="sleep", basis="selected"), settings=source_order(order)
    )
    (row,) = result["summaries"]
    assert row["state"] == state
    if state == "uncertain":
        assert row == {
            "kind": "selected_sleep_issue",
            "date": str(DAY),
            "state": state,
            "reason": "input_budget_exceeded",
        }
    else:
        assert row["asleep_seconds"] == 18000


@pytest.mark.parametrize("count", [1, 65])
async def test_selected_sleep_recovers_each_native_apple_interval(sessions, count):
    from apple_norm_records import sleep as apple_sleep
    from source_change_surfaces import SurfaceContext, plugin_read
    from test_apple_readers import ingest

    settings = Settings(_env_file=None, app_env="test", healthos_sources="apple")
    step = timedelta(minutes=4)
    fragments = {
        label: [(start + i * step, start + (i + 1) * step) for i in range(count)]
        for label, start in (("Core", T0), ("REM", T0 + timedelta(hours=12)))
    }
    await ingest(
        sessions,
        *(
            apple_sleep("Asleep" + label, start, end)
            for label, spans in fragments.items()
            for start, end in spans
        ),
    )
    host = await plugin_read(sessions, "sleep_sessions", DAY, DAY, SurfaceContext(settings))
    answer = await read_health(
        sessions, dict(QUERY, action="sleep", basis="selected"), settings=settings
    )
    (day,) = answer["summaries"]
    assert day["state"] == "listed"
    assert day["total_seconds"] == count * 2 * step.total_seconds()
    assert day["total_evidence"]["count"] == count * 2
    keyed = KeyedOracle(settings)  # P07/P08: the host keeps plain values
    for (label, spans), row, original in zip(
        fragments.items(), day["sessions"], host["rows"], strict=True
    ):
        assert row["session_id"] == keyed.session(original["session_id"])
        assert row["evidence"] == keyed.evidence(json.loads(json.dumps(original["evidence"])))
        assert row["evidence"]["count"] == count
        assert len(row["evidence"]["ids"]) == min(count, 64)
        assert row["evidence"]["complete"] is (count <= 64)
        assert row["timeline"] == [
            {"start": start.isoformat(), "end": end.isoformat(), "stage": label.lower()}
            for start, end in spans
        ]


@pytest.mark.parametrize("state", ["daily_total_only", "over_limit", "unknown", "censored", "zero"])
async def test_selected_sleep_preserves_unavailable_or_bounded_interval_states(
    sessions, monkeypatch, state
):
    from apple_norm_records import sleep as apple_sleep
    from derived_records import sleep
    from source_change_surfaces import SurfaceContext, plugin_read
    from test_apple_readers import ingest

    args = dict(QUERY, action="sleep", basis="selected")
    settings = Settings(_env_file=None, app_env="test")
    if state == "censored":
        settings = Settings(_env_file=None, app_env="test", healthos_sources="apple")
        step = timedelta(minutes=4)
        await ingest(
            sessions,
            *(apple_sleep("AsleepCore", T0 + i * step, T0 + (i + 1) * step) for i in range(65)),
            apple_sleep("AsleepREM", T0 + timedelta(hours=12), T0 + timedelta(hours=13)),
        )
        answer = await read_health(sessions, args, settings=settings)
        main, nap = answer["summaries"][0]["sessions"]
        host = await plugin_read(sessions, "sleep_sessions", DAY, DAY, SurfaceContext(settings))
        assert main["evidence"]["count"] == 65 and not main["evidence"]["complete"]
        assert len(main["evidence"]["ids"]) == 64
        assert nap["evidence"]["count"] == 1
        keyed = KeyedOracle(settings)  # P07/P08: the host keeps plain values
        assert [row["evidence"]["digest"] for row in (main, nap)] == [
            keyed.digest(row["evidence"]["digest"]) for row in host["rows"]
        ]
        assert main["evidence"]["digest"] != answer["summaries"][0]["total_evidence"]["digest"]
    elif state == "over_limit":
        await store(
            sessions,
            "sleep",
            *(
                sleep(str(i), T0 + timedelta(seconds=i), T0 + timedelta(seconds=i + 1))
                for i in range(257)
            ),
        )
    elif state == "zero":
        await store(
            sessions,
            "sleep",
            sleep("zero", T0, T0 + timedelta(hours=5), summary={"minutesAsleep": 0}),
        )
    else:
        await store(sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=5)))
    original = health_interpretation.scientific_range

    async def adjusted(*args, **kwargs):
        result = await original(*args, **kwargs)
        sleep_group = result["days"][0]["result"]["sleep"]
        if state == "daily_total_only":
            sleep_group.update(state=state, sessions=[], main_session_key=None, main_by=None)
        elif state == "unknown":
            sleep_group["sessions"][0]["value"] = None
        elif state == "censored":
            sleep_group["sessions"][0]["evidence"]["digest"] = "0" * 64
        return result

    monkeypatch.setattr(health_interpretation, "scientific_range", adjusted)
    result = await read_health(sessions, args, settings=settings)
    (row,) = result["summaries"]
    if state == "censored":
        assert row == {
            "kind": "selected_sleep_issue",
            "date": str(DAY),
            "state": "uncertain",
            "reason": "selected_evidence_unavailable",
        }
        return
    assert row["asleep_seconds"] is None
    assert row["total_seconds"] == {"over_limit": 257, "zero": 0}.get(state, 18000)
    if state == "unknown":
        assert row["sessions"][0]["asleep_seconds"] is None
    elif state == "zero":
        assert row["sessions"][0]["asleep_seconds"] == 0
    else:
        assert row["state"] == state and row["sessions"] == [] and row["main_session_id"] is None
        if state == "over_limit":
            assert row["session_limit"] == 256


@pytest.mark.parametrize(
    ("second_platform", "expected"), [("EXAMPLE WATCH", 2), ("Zebra Watch", 1)]
)
async def test_selected_sleep_uses_the_google_winner_and_keeps_each_witness_alias(
    sessions, second_platform, expected
):
    from derived_records import sleep
    from source_change_surfaces import SurfaceContext, plugin_read

    settings = Settings(_env_file=None, app_env="test")
    await store(
        sessions,
        "sleep",
        *(
            sleep(
                str(i),
                T0 + timedelta(hours=8 * i),
                T0 + timedelta(hours=8 * i + 4),
                source={"platform": platform},
                summary={"minutesAsleep": 220},
            )
            for i, platform in enumerate(("Example Watch", second_platform))
        ),
    )
    host = await plugin_read(sessions, "sleep_sessions", DAY, DAY, SurfaceContext(settings))
    reply = await read_health(
        sessions, dict(QUERY, action="sleep", basis="selected"), settings=settings
    )
    (day,) = reply["summaries"]
    assert day["state"] == "listed"
    assert day["source"].startswith("OTHER.")
    assert day["total_seconds"] == expected * 13200
    assert len(day["sessions"]) == len(host["rows"]) == expected
    assert len({row["source"] for row in day["sessions"]}) == expected
    assert day["source"] in {row["source"] for row in day["sessions"]}
    keyed = KeyedOracle(settings)  # P07/P08: the host keeps plain values
    for interval, row in zip(day["sessions"], host["rows"], strict=True):
        assert interval["session_id"] == keyed.session(row["session_id"])
        assert interval["source"] == row["selected"]["source"]
        assert interval["provider"] == row["selected"]["provider"] == "GOOGLE"
    if expected == 1:
        assert (
            day["sessions"][0]["start"]
            == host["rows"][0]["start"]
            == T0.strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        )


async def test_selected_sleep_does_not_assign_equal_span_stages_by_order(sessions):
    from derived_records import sleep, stage

    await store(
        sessions,
        "sleep",
        sleep("same-light", T0, T0 + timedelta(hours=5), stages=[stage("LIGHT", 1, 2)]),
    )
    first = await read_health(sessions, dict(QUERY, action="sleep", basis="selected"))
    (row,) = first["summaries"][0]["sessions"]
    await store(
        sessions,
        "sleep",
        sleep("same-light", T0, T0 + timedelta(hours=5), stages=[stage("REM", 1, 2)]),
    )
    corrected = await read_health(sessions, dict(QUERY, action="sleep", basis="selected"))
    (changed,) = corrected["summaries"][0]["sessions"]
    assert changed["session_key"] == row["session_key"]
    assert changed["session_id"] != row["session_id"]
    assert changed["evidence"]["digest"] != row["evidence"]["digest"]
    assert changed["timeline"][0]["stage"] == "rem"
    await store(
        sessions,
        "sleep",
        sleep("same-deep", T0, T0 + timedelta(hours=5), stages=[stage("DEEP", 1, 2)]),
    )
    both = await read_health(sessions, dict(QUERY, action="sleep", basis="selected"))
    sessions_ = both["summaries"][0]["sessions"]
    assert {row["session_key"] for row in sessions_} == {changed["session_key"]}
    assert {row["timeline"][0]["stage"] for row in sessions_} == {"deep", "rem"}
    assert len({row["session_id"] for row in sessions_}) == 2


async def test_selected_sleep_withholds_a_warm_interval_when_choice_lookup_fails(
    sessions, monkeypatch, caplog
):
    from derived_records import sleep
    from sqlalchemy.exc import OperationalError

    from app.services.dashboard_views import selected_build

    await store(sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=5)))
    args = dict(QUERY, action="sleep", basis="selected")
    assert (await read_health(sessions, args))["summaries"][0]["asleep_seconds"] == 18000

    async def unavailable(*_args):
        raise OperationalError("choice lookup", None, ValueError("synthetic read failure"))

    monkeypatch.setattr(selected_build, "latest_choice_events", unavailable)
    result = await read_health(sessions, args)
    assert result["summaries"] == [
        {
            "kind": "selected_sleep_issue",
            "date": str(DAY),
            "state": "uncertain",
            "reason": "selected_evidence_unavailable",
        }
    ]

    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    (warning,) = warnings
    assert warning.name == "app.services.dashboard_views.selected_build"
    assert warning.levelno == logging.WARNING
    assert warning.getMessage() == "SELECTED_SLEEP_CHOICE_READ_FAILED 1"
    assert warning.exc_info is None and warning.stack_info is None
    assert vars(warning).keys() <= vars(logging.LogRecord("", 0, "", 0, "", (), None)).keys() | {
        "message",
    }


async def test_selected_sleep_refuses_a_complete_day_over_the_real_response_limit(sessions):
    from derived_records import sleep, stage

    stages = [
        {
            "type": stage("LIGHT", 0, 1)["type"],
            "startTime": (T0 + timedelta(seconds=index)).isoformat(),
            "endTime": (T0 + timedelta(seconds=index + 1)).isoformat(),
        }
        for index in range(900)
    ]
    await store(
        sessions, "sleep", sleep("dense-stages", T0, T0 + timedelta(hours=6), stages=stages)
    )
    result = await read_health(sessions, dict(QUERY, action="sleep", basis="selected", limit=1))
    assert result["code"] == "response_budget_exceeded" and "summaries" not in result


async def test_selected_sleep_charges_the_choice_with_its_winning_scope(sessions, monkeypatch):
    from derived_records import sleep
    from test_plugin_sleep_roles import _choice

    nap_start = T0 + timedelta(hours=12)
    nap_end = nap_start + timedelta(hours=1)
    await store(
        sessions,
        "sleep",
        sleep("night", T0, T0 + timedelta(hours=5)),
        sleep("nap", nap_start, nap_end),
    )
    args = dict(QUERY, action="sleep", basis="selected")
    uncapped = await read_health(sessions, args)
    assert uncapped["summaries"][0]["main_by"] == "rule"
    monkeypatch.setattr(interpretation_inputs, "MAX_INPUT_RECORDS", 2)
    assert (await read_health(sessions, args))["summaries"] == uncapped["summaries"]
    await _choice(sessions, nap_start, nap_end, "main")
    cut = await read_health(sessions, args)
    assert cut["summaries"] == [
        {
            "kind": "selected_sleep_issue",
            "date": str(DAY),
            "state": "uncertain",
            "reason": "input_budget_exceeded",
        }
    ]
    monkeypatch.setattr(interpretation_inputs, "MAX_INPUT_RECORDS", 3)
    (day,) = (await read_health(sessions, args))["summaries"]
    assert (day["main_by"], day["asleep_seconds"]) == ("user", 3600)


async def test_selected_sleep_delivers_value_free_days_after_a_whole_window_cut(
    sessions, monkeypatch
):
    from derived_records import sleep

    await store(
        sessions,
        "sleep",
        sleep("night", T0, T0 + timedelta(hours=5)),
        sleep("nap", T0 + timedelta(hours=12), T0 + timedelta(hours=13)),
    )
    following = str(DAY + timedelta(days=1))
    args = dict(QUERY, action="sleep", basis="selected", end_date=following, limit=1)
    assert (await read_health(sessions, args))["summaries"][0]["total_seconds"] == 21600
    monkeypatch.setattr(interpretation_inputs, "MAX_INPUT_RECORDS", 1)
    page = await read_health(sessions, args)
    assert page["summaries"] == [
        {
            "kind": "selected_sleep_issue",
            "date": str(DAY),
            "state": "uncertain",
            "reason": "input_budget_exceeded",
        }
    ]
    second = await read_health(sessions, args | {"cursor": page["next_cursor"]})
    assert second["summaries"] == [
        {"kind": "selected_sleep", "date": following, "state": "empty", "sessions_state": "none"}
    ]
    assert "selected_interpretation" not in page and second["next_cursor"] is None
    assert (await read_health(sessions, args | {"limit": 200}))["summaries"] == (
        page["summaries"] + second["summaries"]
    )
