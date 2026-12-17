"""Provider declarations checked against independent, single-provider archives."""

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import get_args
from uuid import uuid4
from zoneinfo import ZoneInfo

import fit_factory
import identity_records
import pytest
from apple_norm_records import quantity
from derived_records import point, steps, store, summary
from derived_records import sleep as google_sleep
from garmin_records import daily_steps, daily_summary, store_page
from garmin_records import sleep as garmin_sleep
from sqlalchemy import event, text
from support.fresh_archive import fresh_archive
from test_apple_readers import ingest

from app.core.config import Settings
from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
from app.core.provider_scope import (
    ACTION_SURFACES,
    PROVIDERS,
    REASONS,
    STATIC_READS,
    SURFACES,
    coverage_presence_part,
    daily_interpretation_scope,
    dashboard_part,
    derived_part,
    device_part,
    interpretation_scope,
    provider_scope,
    records_part,
    static_part,
)
from app.models.manual import ManualMeasurement, ManualWorkout
from app.models.plugin_archive import PluginRecord
from app.models.plugins import InstalledPlugin
from app.services.archive import Statement, record_statement
from app.services.dashboard_views import active_readers
from app.services.identities.analytics_views import NORMALIZED_TABLES, view_select
from app.services.interpretation import ArchiveQuery, health_interpretation
from app.services.providers.demo_archive import load_sample
from app.services.providers.fit_import import import_fit_bytes
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers.plugin_reading import BoundReader, PluginReaders
from app.services.umay.codex_health import _scope_parts, read_health
from app.services.umay.health_transfer import describe_result

DAY = date(2042, 11, 14)
NOW = datetime(2042, 11, 14, 23, tzinfo=UTC)
ZONE = ZoneInfo("Etc/GMT-1")  # DAY is closed locally at the frozen UTC instant.
START = datetime(2042, 11, 14, tzinfo=ZONE)
SAMPLE = START + timedelta(hours=9)
STEP_COUNT = 731
BOUNDS = {"start_date": DAY.isoformat(), "end_date": DAY.isoformat(), "timezone": ZONE.key}
ROOT = Path(__file__).resolve().parents[1]
ARCHIVES = (("google", True), ("garmin", True), ("fit", False), ("demo", True))
VIEWS = ("steps", "heart_rate", "sleep_sessions", "weight", "exercise_sessions")
VARIABLE_KEYS = {"provider_scope", "computed_at", "checked_at", "today", "revision", "next_cursor"}
PROBES = (
    ("daily", {}),
    ("baseline", {"lookback_days": 14}),
    ("analyze", {"lookback_days": 14}),
    ("relationship", {"metric": "steps", "other_metric": "resting_bpm"}),
    ("sleep", {}),
    ("intraday", {}),
    ("physiology", {}),
    ("longitudinal", {}),
    ("sessions", {}),
    ("inventory", {}),
    ("records", {"data_type": "steps"}),
    ("records", {"data_type": "garmin-fit-heart-rate"}),
    ("coverage", {}),
    ("coverage", {"data_type": "steps"}),
    ("coverage", {"data_type": "muscle"}),
    ("devices", {}),
    ("context_journal", {}),
)
MARKED_PROBES = (
    {"action": "inventory", "timezone": ZONE.key},
    {"action": "inventory", "provider": "google", "data_type": "steps"},
    {"action": "inventory", "provider": "apple"},
    {"action": "records", **BOUNDS},
    {"action": "records", "provider": "google", "data_type": "steps", **BOUNDS},
    {"action": "records", "data_type": "steps", **BOUNDS},
    {"action": "records", "provider": "garmin", "data_type": "steps", **BOUNDS},
    {
        "action": "records",
        "provider": "apple",
        "data_type": "HKQuantityTypeIdentifierStepCount",
        **BOUNDS,
    },
    {"action": "records", "data_type": "garmin-fit-heart-rate", **BOUNDS},
    {"action": "records", "provider": "manual", "data_type": "weight", **BOUNDS},
    {"action": "records", "provider": "demo", "data_type": "steps", **BOUNDS},
    {"action": "records", "provider": "plugin", "data_type": "quantity", **BOUNDS},
    {"action": "records", "data_type": "unknown-sample-type", **BOUNDS},
    {"action": "records", "data_type": "garmin-fit-file", "date_basis": "undated"},
)


def test_scope_parts_partition_the_providers():
    parts = [static_part(surface) for surface in STATIC_READS]
    parts.extend(interpretation_scope(action).parts[0] for action in ACTION_SURFACES)
    parts.append(
        daily_interpretation_scope(("google",), legacy_google=False, selection=True).parts[0]
    )
    parts.extend(records_part(kind) for kind in ("steps", "garmin-fit-heart-rate"))
    for selected in (False, True):
        archives = (*ARCHIVES, ("apple", True)) if selected else ARCHIVES
        parts.append(derived_part(archives))
        for plugin_reader in (False, True):
            parts.extend(
                [
                    dashboard_part("dashboard_daily", archives, plugin_reader=plugin_reader),
                    dashboard_part("dashboard_day_values", archives, plugin_reader=plugin_reader),
                    device_part(plugin_reader=plugin_reader),
                ]
            )
        for manual in (False, True):
            parts.append(coverage_presence_part(google=selected, manual=manual))
    assert {part.surface for part in parts} == set(SURFACES)
    for part in parts:
        excluded = [item.provider for item in part.excluded]
        assert part.included == [code for code in PROVIDERS if code in part.included]
        assert excluded == [code for code in PROVIDERS if code in excluded]
        assert set(part.included).isdisjoint(excluded)
        assert set(part.included) | set(excluded) == set(PROVIDERS)
        assert {item.reason for item in part.excluded} <= set(REASONS)


def test_every_tool_action_has_a_scope(time_machine):
    time_machine.move_to(NOW, tick=False)
    actions = get_args(ArchiveQuery.model_fields["action"].annotation)
    assert {action for action, _ in PROBES} == set(actions)
    for action, options in PROBES:
        query = ArchiveQuery.model_validate({"action": action, **BOUNDS, **options})
        if action in ACTION_SURFACES:
            assert interpretation_scope(action).parts
        else:
            assert _scope_parts(query, active_readers.CORE)


def test_largest_scope_fits_2048_bytes():
    # Two-part coverage can include a single provider in its first part and
    # exclude Apple, FIT and plugins from dashboard values at the same time.
    scopes = [
        provider_scope(
            coverage_presence_part(google=google, manual=manual),
            dashboard_part("dashboard_day_values", ARCHIVES, plugin_reader=False),
        )
        for google, manual in ((True, False), (False, True), (True, True))
    ]
    scopes.append(
        provider_scope(
            dashboard_part("dashboard_daily", ARCHIVES, plugin_reader=False),
            derived_part(ARCHIVES),
        )
    )
    assert max(len(json.dumps(scope.model_dump(mode="json")).encode()) for scope in scopes) <= 2048


def test_dashboard_part_refuses_an_undeclared_archive():
    with pytest.raises(ValueError, match="synthetic"):
        dashboard_part("dashboard_daily", [("synthetic", True)], plugin_reader=False)


async def test_scope_does_not_move_the_interpretation_budget(sessions, monkeypatch, time_machine):
    time_machine.move_to(NOW, tick=False)
    arguments = {"action": "baseline", "lookback_days": 14, **BOUNDS}
    full = await read_health(sessions, arguments)
    body = full.copy()
    selection = body.pop("selected_interpretation")
    assert selection["state"] == "complete"
    scope = body.pop("provider_scope")
    size = len(json.dumps(body, ensure_ascii=False, allow_nan=False).encode())
    monkeypatch.setattr(health_interpretation, "RESPONSE_BUDGET_BYTES", size)
    assert await read_health(sessions, arguments) == body | {"provider_scope": scope}
    full_size = len(json.dumps(full, ensure_ascii=False, allow_nan=False).encode())
    monkeypatch.setattr(health_interpretation, "RESPONSE_BUDGET_BYTES", full_size)
    assert await read_health(sessions, arguments) == full


async def seed_garmin(sessions):
    await store_page(sessions, "steps", [daily_steps(DAY, steps=STEP_COUNT)], NOW)
    start = int((SAMPLE - timedelta(hours=8)).timestamp() * 1000)
    end = int(SAMPLE.timestamp() * 1000)
    await store_page(sessions, "daily-summaries", [daily_summary(DAY, steps=STEP_COUNT)], NOW)
    await store_page(
        sessions,
        "sleep",
        [garmin_sleep(DAY) | {"sleepStartTimestampGMT": start, "sleepEndTimestampGMT": end}],
        NOW,
    )
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)


def scope_part(result, surface):
    return next(part for part in result["provider_scope"]["parts"] if part["surface"] == surface)


def assert_garmin_excluded(result, surface):
    part = scope_part(result, surface)
    assert "garmin" not in part["included"]
    assert {"provider": "garmin", "reason": "not_read_by_surface"} in part["excluded"]


async def test_garmin_only_day_is_left_out_of_google_scoped_results(sessions, time_machine):
    time_machine.move_to(NOW, tick=False)
    await seed_garmin(sessions)
    daily = await read_health(sessions, {"action": "daily", **BOUNDS})
    baseline = await read_health(sessions, {"action": "baseline", "lookback_days": 14, **BOUNDS})
    inventory = await read_health(sessions, {"action": "inventory", **BOUNDS})
    records = await read_health(sessions, {"action": "records", "data_type": "steps", **BOUNDS})
    coverage = await read_health(sessions, {"action": "coverage", **BOUNDS})
    assert "garmin" in scope_part(daily, "dashboard_daily")["included"]
    assert daily["days"][0]["steps"] == STEP_COUNT
    assert "garmin" in scope_part(daily, "derived_daily")["included"]
    for result, surface in (
        (baseline, "interpretation_daily"),
        (inventory, "archive_inventory"),
        (records, "archive_records"),
        (coverage, "coverage_presence"),
    ):
        assert_garmin_excluded(result, surface)
    protocol = {"archive_protocol": "bounded/1", "provider": "garmin"}
    marked_inventory = await read_health(sessions, {"action": "inventory", **protocol})
    marked_records = await read_health(
        sessions, {"action": "records", "data_type": "steps", **BOUNDS, **protocol}
    )
    assert scope_part(marked_inventory, "archive_inventory")["included"] == ["garmin"]
    assert scope_part(marked_records, "archive_records")["included"] == ["garmin"]
    assert {row["data_type"] for row in marked_inventory["streams"]} == {
        "steps",
        "daily-summaries",
        "sleep",
    }
    (row,) = marked_records["records"]
    assert row["source_day"] == str(DAY) and row["payload"]["totalSteps"] == STEP_COUNT
    cached = daily["derived"]["days"][0]["result"]
    assert {row["provider"] for row in cached["streams"]} == {"GARMIN"}
    assert (
        daily["days"][0]["selection"]["steps"]["evidence"]["digest"]
        == (cached["selected"]["steps"]["evidence"]["digest"])
    )
    assert baseline["summaries"] == []
    assert inventory["streams"] == []
    assert records["records"] == []
    assert all(not metric["source_regimes"] for metric in coverage["metrics"])
    assert "garmin" in scope_part(coverage, "dashboard_day_values")["included"]
    steps_metric = next(metric for metric in coverage["metrics"] if metric["metric_key"] == "steps")
    assert steps_metric["value_days"] == 1


async def seed_google(sessions):
    end = START + timedelta(days=1)
    finish = SAMPLE + timedelta(minutes=45)
    for kind, record in (
        ("steps", steps(count=619, start=START, end=end)),
        ("sleep", google_sleep(start=SAMPLE - timedelta(hours=7), end=SAMPLE, minutesAsleep=401)),
        (
            "daily-resting-heart-rate",
            summary("daily-resting-heart-rate", day=DAY, beatsPerMinute=57),
        ),
        (
            "heart-rate",
            point("heart-rate", "one", {"sampleTime": _sample_time(), "beatsPerMinute": 82}),
        ),
        (
            "exercise",
            point(
                "exercise",
                "one",
                {
                    "interval": {
                        "startTime": SAMPLE.isoformat(),
                        "endTime": finish.isoformat(),
                    },
                    "exerciseType": "RUNNING",
                },
            ),
        ),
        ("weight", point("weight", "one", {"sampleTime": _sample_time(), "weightGrams": 64100})),
        ("daily-respiratory-rate", summary("daily-respiratory-rate", day=DAY, breathsPerMinute=17)),
    ):
        await store(sessions, kind, record)
    # Only records without their own Google name are sighted, and devices reads sightings.
    await identity_records.store(
        sessions,
        identity_records.HEART,
        identity_records.heart(88, at=SAMPLE + timedelta(hours=2)),
    )


def _sample_time():
    return {"physicalTime": SAMPLE.isoformat()}


async def seed_manual(sessions):
    async with sessions.begin() as session:
        await record_statement(
            session,
            uuid4(),
            Statement(
                kind="caffeine",
                answer="value",
                event_at=SAMPLE,
                precision="exact",
                timezone=ZONE.key,
            ),
        )
        session.add_all(
            [
                ManualMeasurement(metric="weight", value=67, measured_at=SAMPLE),
                ManualMeasurement(metric="muscle", value=29, measured_at=SAMPLE),
                ManualWorkout(
                    exercise_type="run",
                    start_time=SAMPLE,
                    end_time=SAMPLE + timedelta(minutes=43),
                ),
            ]
        )


def enable_plugin(monkeypatch, *, metric="steps"):
    async def daily(_call, _window):
        return [DailyRead({DAY: {metric: DailyValue(913, "EXAMPLE_SENSOR", "EXAMPLE")}})]

    binding = LegacySourceBinding("example.synthetic", "EXAMPLE", "synthetic:", "EXAMPLE_SENSOR")
    reader = BoundReader(binding, object(), ArchiveReaders("synthetic", daily=daily))
    snapshot = active_readers.ReadSnapshot(PluginReaders([reader]), frozenset(), object())
    monkeypatch.setattr(active_readers, "current_readers", lambda: snapshot)


async def seed_persisted_plugin(sessions):
    from app.core.normalization import payload_hash

    owner = "example.synthetic"
    body = {"value": 913, "unit": "count"}
    async with sessions.begin() as session:
        session.add(InstalledPlugin(id=owner, state="disabled", registry_identity="test"))
        await session.flush()
        session.add(
            PluginRecord(
                id=str(uuid4()),
                plugin_id=owner,
                channel="default",
                kind="quantity",
                source_key="synthetic",
                content_hash=payload_hash(body),
                body=body,
                source_start_time=SAMPLE,
            )
        )


async def seed_provider(sessions, provider, monkeypatch):
    if provider == "google":
        await seed_google(sessions)
    elif provider == "garmin":
        await seed_garmin(sessions)
    elif provider == "fit":
        monkeypatch.setattr(fit_factory, "STAMP", int((SAMPLE - fit_factory.EPOCH).total_seconds()))
        async with sessions.begin() as session:
            await import_fit_bytes(session, fit_factory.activity())
    elif provider in {"apple", "apple_unselected"}:
        await ingest(
            sessions, quantity("StepCount", 409, "count", SAMPLE, SAMPLE + timedelta(hours=1))
        )
    elif provider == "demo":
        async with sessions.begin() as session:
            await load_sample(session, ZONE, NOW)
    elif provider == "manual":
        await seed_manual(sessions)
    else:
        assert provider == "plugin"
        enable_plugin(monkeypatch)
        await seed_persisted_plugin(sessions)


def normalize(value):
    if isinstance(value, dict):
        return {key: normalize(item) for key, item in value.items() if key not in VARIABLE_KEYS}
    if isinstance(value, list):
        return [normalize(item) for item in value]
    return value


def result_parts(action, result):
    parts = result["provider_scope"]["parts"]
    if action == "daily":
        # The dashboard part already compares the live plugin scalar. Credit the
        # cached selection fields to core inputs, even when a plugin wins live.
        legacy = {key: value for key, value in result.items() if key != "derived"}
        legacy["days"] = [
            {key: value for key, value in row.items() if key != "selection"}
            for row in result["days"]
        ]
        for row in result["days"]:
            for metric, cell in row["selection"].items():
                if cell["missing_reason"] == "plugin_reader_not_cached":
                    assert "plugin" in parts[0]["included"]
                    assert cell["value"] == row[metric] and cell["evidence"] is None
        return [
            (
                "dashboard_daily",
                set(parts[0]["included"]),
                legacy,
            ),
            ("derived_daily", set(parts[1]["included"]), result["derived"]),
        ]
    if selection := result.get("selected_interpretation"):
        return [
            (
                "interpretation_daily",
                set(parts[0]["included"]),
                {key: value for key, value in result.items() if key != "selected_interpretation"},
            ),
            (
                "interpretation_selection",
                set(selection["provider_scope"]["parts"][0]["included"]),
                selection,
            ),
        ]
    return [
        (
            "+".join(part["surface"] for part in parts),
            {provider for part in parts for provider in part["included"]},
            result,
        )
    ]


async def query_views(sessions):
    async with sessions() as session:
        return {table: (await session.execute(text(view_select(table)))).all() for table in VIEWS}


@pytest.mark.parametrize(
    "seed", ["google", "garmin", "fit", "apple", "apple_unselected", "demo", "manual", "plugin"]
)
async def test_scope_names_exactly_the_providers_read(sessions, seed, monkeypatch, time_machine):
    time_machine.move_to(NOW, tick=False)
    settings = Settings(
        _env_file=None, app_env="test", healthos_sources="apple" if seed == "apple" else "google"
    )
    monkeypatch.setattr("app.services.providers.ingestion_readers.get_settings", lambda: settings)
    provider = "apple" if seed == "apple_unselected" else seed
    arguments = [{"action": action, **BOUNDS, **options} for action, options in PROBES]
    arguments.extend({"archive_protocol": "bounded/1"} | args for args in MARKED_PROBES)
    empty = [await read_health(sessions, args, settings=settings) for args in arguments]
    empty_views = await query_views(sessions)
    mismatches = []
    async with fresh_archive() as seeded_sessions:
        await seed_provider(seeded_sessions, seed, monkeypatch)
        seeded = []
        engine = seeded_sessions.kw["bind"].sync_engine
        queried = []

        def observe(_conn, _cursor, sql, _parameters, _context, _many):
            queried.append(sql)

        event.listen(engine, "before_cursor_execute", observe)
        try:
            for args in arguments:
                queried.clear()
                after = await read_health(seeded_sessions, args, settings=settings)
                seeded.append((after, tuple(queried)))
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        for args, before, (after, statements) in zip(arguments, empty, seeded, strict=True):
            action = args["action"]
            if "error" in before or "error" in after:
                mismatches.append(f"{args}: probe returned an error")
                continue
            if "archive_protocol" in args:
                scope = after["provider_scope"]
                assert scope == before["provider_scope"]
                assert len(json.dumps(scope).encode()) <= 2048
                (part,) = scope["parts"]
                excluded = {item["provider"]: item["reason"] for item in part["excluded"]}
                assert set(part["included"]) | excluded.keys() == set(PROVIDERS)
                assert not set(part["included"]) & excluded.keys()
                assert part["included"] == [p for p in PROVIDERS if p not in excluded]
                for channel, column in (
                    ("garmin", "garmin_raw_records.kind AS data_type"),
                    ("apple", "apple_raw_records.type AS data_type"),
                    ("demo", "p11_demo_"),
                    ("manual", "p11_manual_"),
                    ("plugin", "p11_plugin_winners"),
                ):
                    assert (channel in part["included"]) == any(column in sql for sql in statements)
                for channel in {"google", "fit"} - set(part["included"]):
                    reason = (
                        "outside_requested_provider"
                        if args.get("provider")
                        else "outside_requested_data_type"
                    )
                    assert excluded[channel] == reason
            for (_, _, left), (surface, included, right) in zip(
                result_parts(action, before), result_parts(action, after), strict=True
            ):
                changed = normalize(left) != normalize(right)
                expected_change = provider in included
                if "archive_protocol" in args and expected_change:
                    kind = args.get("data_type")
                    if kind == "unknown-sample-type":
                        expected_change = False
                    elif provider in {"garmin", "apple"}:
                        expected_change = not (kind or "").startswith("garmin-fit-")
                    elif provider == "plugin":
                        expected_change = (
                            kind in (None, "quantity") and args.get("date_basis") != "undated"
                        )
                if expected_change != changed:
                    mismatches.append(
                        f"{action} {args.get('data_type')} {surface}: "
                        f"included={provider in included}, changed={changed}"
                    )
        for table, rows in (await query_views(seeded_sessions)).items():
            changed = empty_views[table] != rows
            if (provider in STATIC_READS["analytics_views"]) != changed:
                mismatches.append(f"analytics_{table}: changed={changed}")
    assert not mismatches, "\n".join(mismatches)


@pytest.mark.parametrize("basis", ["selected", "streams"])
async def test_daily_scientific_bases_read_the_archived_provider(sessions, time_machine, basis):
    time_machine.move_to(NOW, tick=False)
    settings = Settings(_env_file=None, app_env="test", healthos_sources="google")
    args = {"action": "baseline", "basis": basis, "metric": "steps", "lookback_days": 14, **BOUNDS}
    empty = await read_health(sessions, args, settings=settings)
    assert empty["summaries"] == []
    await seed_garmin(sessions)
    seeded = await read_health(sessions, args, settings=settings)
    assert seeded["provider_scope"] == empty["provider_scope"]
    (scope,) = seeded["provider_scope"]["parts"]
    assert "garmin" in scope["included"] and "manual" not in scope["included"]
    assert {"provider": "apple", "reason": "source_not_selected"} in scope["excluded"]
    (steps,) = seeded["summaries"]
    assert steps["provider"] == "GARMIN" and steps["value"] == STEP_COUNT


def test_receipt_carries_only_scope_codes():
    scope = interpretation_scope("intraday").model_dump(mode="json")
    arguments = {"action": "inventory"}
    receipt = describe_result(arguments, {"provider_scope": scope}, True)
    assert receipt["provider_scope"] == scope
    assert all("*" not in field for field in receipt["fields"])
    invalid = scope | {"parts": [scope["parts"][0] | {"included": ["unrecognised"]}]}
    assert describe_result(arguments, {"provider_scope": invalid}, True)["provider_scope"] is None
    assert describe_result(arguments, {"provider_scope": scope}, False)["provider_scope"] is None


def test_frontend_has_labels_for_every_scope_code():
    for language in ("tr", "en"):
        source = (ROOT / f"frontend/src/i18n/{language}.js").read_text()
        block = re.search(r"^  providerScope: \{\n(.*?)^  \},", source, re.MULTILINE | re.DOTALL)
        assert block is not None
        for code in (*PROVIDERS, *REASONS, *SURFACES):
            assert re.search(rf"\b{code}:", block[1]), (language, code)


def test_analytics_reference_lists_every_view_with_its_providers():
    source = (ROOT / "docs/reference/analytics.md").read_text()
    rows = re.findall(r"^\| `analytics_(\w+)` \| `(\w+)` \| ([^|]+) \|$", source, re.MULTILINE)
    assert len(rows) == len(NORMALIZED_TABLES)
    assert {view for view, _, _ in rows} == set(NORMALIZED_TABLES)
    for view, table, codes in rows:
        assert view == table
        assert set(re.findall(r"`([a-z]+)`", codes)) == STATIC_READS["analytics_views"]


@pytest.mark.parametrize(
    "seed", ["google", "garmin", "apple", "apple_unselected", "demo", "plugin"]
)
async def test_selected_sleep_scope_compares_seeded_and_empty_archives(
    sessions, seed, monkeypatch, time_machine
):
    from apple_norm_records import sleep as apple_sleep

    time_machine.move_to(NOW, tick=False)
    settings = Settings(
        _env_file=None, app_env="test", healthos_sources="apple" if seed == "apple" else "google"
    )
    args = dict(BOUNDS, action="sleep", basis="selected")
    empty = await read_health(sessions, args, settings=settings)
    async with fresh_archive() as seeded:
        if seed in {"apple", "apple_unselected"}:
            await ingest(seeded, apple_sleep("AsleepCore", SAMPLE, SAMPLE + timedelta(hours=4)))
        elif seed == "plugin":
            enable_plugin(monkeypatch, metric="sleep_seconds")
        else:
            await seed_provider(seeded, seed, monkeypatch)
        actual = await read_health(seeded, args, settings=settings)
    numeric, qualification = actual["provider_scope"]["parts"]
    assert len(json.dumps(actual["provider_scope"]).encode()) <= 2048
    for part in (numeric, qualification):
        excluded = {row["provider"] for row in part["excluded"]}
        assert set(part["included"]) == set(PROVIDERS) - excluded
    assert numeric["surface"] == "interpretation_daily"
    assert qualification["surface"] == "interpretation_selection"
    assert set(numeric["included"]) == {"google", "garmin", "demo"} | (
        {"apple"} if seed == "apple" else set()
    )
    assert set(qualification["included"]) == set(numeric["included"]) | (
        {"plugin"} if seed == "plugin" else set()
    )
    assert {"fit": "no_daily_reader", "manual": "not_read_by_surface"}.items() <= {
        row["provider"]: row["reason"] for row in numeric["excluded"]
    }.items()
    if seed == "apple_unselected":
        assert actual == empty
    else:
        assert actual["summaries"] != empty["summaries"]
