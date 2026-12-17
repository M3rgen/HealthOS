"""Cross-check full-period daily proofs with the provider regression surfaces."""

import csv
import gc
import hashlib
import io
import json
import tracemalloc
from datetime import UTC, date, datetime, timedelta
from zipfile import ZipFile

import pytest
from apple_norm_records import quantity
from derived_records import T0, sleep, steps, store, summary
from garmin_records import daily_steps, store_page
from source_change_surfaces import Cell, number, read_surfaces
from test_apple_readers import ingest
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_options import archive_at, jsonl
from test_package_verify_export import copied_cli as copied_cli
from test_source_change_regressions import at, configure_surfaces
from test_source_change_regressions import source_settings as source_settings

from app.api.dashboard import ExportColumns
from app.api.dashboard import export as csv_export
from app.cli.package_checks import CACHE_READERS, daily_checks
from app.core.config import Settings
from app.core.plugin_evidence_codec import evidence_for
from app.core.provider_scope import dashboard_part
from app.db.dialect import database
from app.services.archive.package import export
from app.services.dashboard_views import package_checks
from app.services.dashboard_views.selected_read import selection_key, traced_dashboard_cell
from app.services.identities import Policy
from app.services.providers import active_archives
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers import DashboardQuery
from scripts import verify_package as verifier

FIRST = date(2026, 9, 7)
LAST = FIRST + timedelta(days=2)
RESTING = "daily-resting-heart-rate"


async def _garmin_steps(sessions, first, last, count, published):
    for offset in range((last - first).days + 1):
        await store_page(
            sessions, "steps", [daily_steps(first + timedelta(days=offset), steps=count)], published
        )
    async with sessions.begin() as session:
        await normalize_window(session, first, last)


async def _oracle_fixture(sessions, scenario, context, clock):
    metric = "steps"
    if scenario == "correction":
        await store(sessions, "steps", steps("corr", 1234, start=at(FIRST, 9)))
        await _garmin_steps(sessions, LAST, LAST, 4321, context.cutoff)
        await store(sessions, "steps", steps("corr", 987, start=at(FIRST, 9)))
        await _garmin_steps(sessions, LAST, LAST, 3456, context.cutoff + timedelta(seconds=1))
    elif scenario == "duplicate":
        metric = "resting_bpm"
        await store(sessions, RESTING, summary(RESTING, "dup-a", day=FIRST, beatsPerMinute=61))
        clock.advance(minutes=5)
        await store(sessions, RESTING, summary(RESTING, "dup-b", day=FIRST, beatsPerMinute=57))
    elif scenario == "missing_zero":
        await store(sessions, "steps", steps("zero", 0, start=at(FIRST, 10)))
        await _garmin_steps(sessions, LAST, LAST, 0, context.cutoff)
    elif scenario == "rename":
        metric = "resting_bpm"
        for day, name, value in ((FIRST, "fixture band old", 58), (LAST, "fixture band new", 60)):
            source = {"platform": "FITBIT", "device": {"displayName": name}}
            await store(
                sessions,
                RESTING,
                summary(RESTING, name, day=day, source=source, beatsPerMinute=value),
            )
    elif scenario == "winner_switch":
        await store(sessions, "steps", steps("band", 2100, start=at(FIRST, 10)))
        await _garmin_steps(sessions, FIRST, LAST, 2900, context.cutoff)
    elif scenario == "wake_day":
        metric = "sleep_seconds"
        await store(
            sessions,
            "sleep",
            sleep(
                "night",
                start=at(FIRST, 22, 40),
                end=at(FIRST + timedelta(days=1), 6, 25),
                summary={"minutesAsleep": 437},
            ),
        )
    return metric


@pytest.mark.parametrize(
    "scenario", ["correction", "duplicate", "missing_zero", "rename", "winner_switch", "wake_day"]
)
async def test_six_source_scenarios_match_reader(
    package_sessions, source_settings, clock, scenario
):
    metric = await _oracle_fixture(package_sessions, scenario, source_settings, clock)
    settings = source_settings.settings
    oracle = await read_surfaces(package_sessions, metric, FIRST, LAST, source_settings)
    with await archive_at(
        package_sessions, export.ExportOptions(), daily_checks(settings)
    ) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        rows = jsonl(archive, "checks/daily.jsonl")
    measured = [day for day, cell in oracle.dashboard.items() if cell.value is not None]
    first, last = min(measured), max(measured)
    assert [row["date"] for row in rows] == [
        day.isoformat() for day in sorted(oracle.days) if first <= day <= last
    ]
    assert manifest["source_precedence"] == Policy.from_settings(settings).as_dict()
    expected_scope = dashboard_part(
        "dashboard_day_values",
        [(archive.name, archive.daily is not None) for archive in active_archives(settings)],
        plugin_reader=False,
    ).model_dump(mode="json")
    [scope] = manifest["provider_scope"]["parts"]
    assert scope["surface"] == expected_scope["surface"]
    assert scope["included"] == expected_scope["included"]
    assert [entry for entry in scope["excluded"] if entry["provider"] != "plugin"] == [
        entry for entry in expected_scope["excluded"] if entry["provider"] != "plugin"
    ]
    assert {"provider": "plugin", "reason": "unavailable_offline"} in scope["excluded"]
    async with package_sessions() as session:
        query = DashboardQuery(last, (last - first).days + 1, "UTC")
        for row in rows:
            day = date.fromisoformat(row["date"])
            proof = row["sources"][metric]
            selected = proof["selected"] or {}
            assert Cell(number(row[metric]), selected.get("source")) == oracle.dashboard[day]
            assert number(row[metric]) == oracle.csv[day]
            assert "$sql_null" not in row
            assert row["scope"] == manifest["read_context"]["scope_id"]
            assert tuple((a["source"], number(a["value"])) for a in proof["alternatives"]) == (
                oracle.alternatives.get(day, ())
            )
            traced = await traced_dashboard_cell(session, query, day, metric, settings=settings)
            expected_ids = traced.input_evidence.ids if traced.input_evidence else ()
            assert selected.get("evidence_ids", []) == sorted(set(expected_ids))
            if traced.raw_selection:
                assert selected["provider"] == traced.raw_selection.provider
            for alternative in proof["alternatives"]:
                assert alternative["provider"] == "GARMIN" and alternative["evidence_ids"]
    if scenario == "missing_zero":
        assert [row["steps"] for row in rows] == [0, None, 0]
        assert [row["status"] for row in rows] == ["missing", "empty", "missing"]


async def assert_apple_and_policy(sessions, monkeypatch):
    settings = configure_surfaces(
        monkeypatch,
        healthos_sources="google,apple",
        source_precedence_health="HEALTH_KIT,FITBIT,GARMIN",
    ).settings
    await store(sessions, RESTING, summary(RESTING, "google", day=FIRST, beatsPerMinute=57))
    await ingest(sessions, quantity("RestingHeartRate", 63, "count/min", at(FIRST, 8)))
    checks = daily_checks(settings, timezone="Europe/Brussels")
    async with sessions() as session:
        csv = await csv_export(
            1, FIRST, "Europe/Brussels", session, settings, columns=ExportColumns(evidence=True)
        )
    [csv_row] = csv_reader(csv)
    with await archive_at(sessions, export.ExportOptions(derived=False), checks) as archive:
        [row] = jsonl(archive, "checks/daily.jsonl")
        manifest = json.loads(archive.read("MANIFEST.json"))
        context = manifest["read_context"]
        assert row["resting_bpm"] == 63 == float(csv_row["resting_bpm"])
        assert context["apple_selected"] is True and context["timezone"] == "Europe/Brussels"
        assert context["core_daily_complete"] is True
        assert context["as_of"] == manifest["snapshot"]["began_at"].replace("+00:00", "Z")
        assert "apple" in context["reader_ids"]
        assert "apple" in manifest["provider_scope"]["parts"][0]["included"]
        assert manifest["source_precedence"]["health"][0] == "HEALTH_KIT"
        proof = row["sources"]["resting_bpm"]
        assert proof["selected"]["provider"] == "APPLE"
        assert proof["alternatives"][0]["provider"] == "GOOGLE"
        assert len(proof["alternatives"][0]["evidence_ids"]) == 1
        digest = evidence_for(proof["selected"]["evidence_ids"]).digest
        assert digest == json.loads(csv_row["evidence_digest"])["resting_bpm"]


def csv_reader(response):
    return list(csv.DictReader(io.StringIO(bytes(response.body).decode("utf-8-sig"))))


async def test_nondefault_precedence_and_apple(package_sessions, monkeypatch):
    await assert_apple_and_policy(package_sessions, monkeypatch)


async def assert_midnight_rollback(sessions):
    first, last = date(2009, 10, 1), date(2009, 11, 2)
    rolled_back = date(2009, 10, 31)
    wake = datetime(2009, 11, 1, 3, 30, tzinfo=UTC)
    timezone = "America/Goose_Bay"
    settings = Settings(_env_file=None)
    await store(
        sessions,
        RESTING,
        summary(RESTING, "first", day=first, beatsPerMinute=51),
        summary(RESTING, "last", day=last, beatsPerMinute=58),
    )
    await store(
        sessions,
        "sleep",
        sleep(
            "midnight-rollback",
            start=wake - timedelta(hours=1),
            end=wake,
            summary={"minutesAsleep": 30},
        ),
    )
    async with sessions() as session:
        csv = csv_reader(
            await csv_export(
                4,
                last,
                timezone,
                session,
                settings,
                columns=ExportColumns(evidence=True),
            )
        )
    with await archive_at(
        sessions, export.ExportOptions(), daily_checks(settings, timezone=timezone)
    ) as archive:
        daily = jsonl(archive, "checks/daily.jsonl")
        assert [row["date"] for row in daily] == [
            date.fromordinal(ordinal).isoformat()
            for ordinal in range(first.toordinal(), last.toordinal() + 1)
        ]
        [row] = [row for row in daily if row["date"] == rolled_back.isoformat()]
        [expected] = [row for row in csv if row["date"] == rolled_back.isoformat()]
        assert row["sleep_seconds"] == float(expected["sleep_seconds"]) == 1800
        selected = row["sources"]["sleep_seconds"]["selected"]
        assert selected["provider"] == "GOOGLE" and selected["evidence_ids"]
        assert (
            evidence_for(selected["evidence_ids"]).digest
            == json.loads(expected["evidence_digest"])["sleep_seconds"]
        )
        assert json.loads(archive.read("MANIFEST.json"))["read_context"]["core_daily_complete"]


async def test_midnight_rollback_matches_csv_at_package_boundary(package_sessions):
    await assert_midnight_rollback(package_sessions)


@pytest.mark.parametrize("middle,expected", [(0, None), (58, 58)])
async def test_invalid_summaries_do_not_extend_measured_period(package_sessions, middle, expected):
    await store(
        package_sessions,
        RESTING,
        summary(RESTING, "invalid-first", day=FIRST, beatsPerMinute=-1),
        summary(RESTING, "middle", day=FIRST + timedelta(days=1), beatsPerMinute=middle),
        summary(RESTING, "invalid-last", day=LAST, beatsPerMinute=-1),
    )
    with await archive_at(
        package_sessions, export.ExportOptions(), daily_checks(Settings(_env_file=None))
    ) as archive:
        daily = jsonl(archive, "checks/daily.jsonl")
        observed = [(row["date"], row["resting_bpm"]) for row in daily]
        assert observed == (
            [] if expected is None else [((FIRST + timedelta(days=1)).isoformat(), expected)]
        )


async def test_daily_peak_does_not_scale_with_unused_candidate_width(package_sessions):
    settings = Settings(_env_file=None)
    context = package_checks.PackageDayContext.from_settings(settings, at(FIRST, 23))
    peaks = []
    for first, last in ((0, 20), (20, 200)):
        for candidate in range(first, last):
            record = summary(RESTING, f"wide-{candidate:03}", day=FIRST, beatsPerMinute=58)
            record["fixture_extension"] = "x" * (128 * 1024)
            await store(package_sessions, RESTING, record)
        gc.collect()
        tracemalloc.start()
        try:
            async with package_sessions() as session:
                [row] = [row async for row in package_checks.iter_package_days(session, context)]
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
        assert row["resting_bpm"] == 58
        assert len(row["sources"]["resting_bpm"]["selected"]["evidence_ids"]) == 1
    print(f"Daily verification peak: 20 candidates {peaks[0]} B, 200 candidates {peaks[1]} B")
    assert peaks[1] < peaks[0] + 8 * 1024**2


async def test_skipped_civil_day_marks_incomplete_without_losing_summary(package_sessions):
    skipped = date(2011, 12, 30)
    for offset in (-1, 0, 1):
        await store(
            package_sessions,
            RESTING,
            summary(
                RESTING,
                f"skip-{offset}",
                day=skipped + timedelta(days=offset),
                beatsPerMinute=59,
            ),
        )
    checks = daily_checks(Settings(_env_file=None), timezone="Pacific/Apia")
    with await archive_at(package_sessions, export.ExportOptions(), checks) as archive:
        _, row, _ = jsonl(archive, "checks/daily.jsonl")
        assert (row["date"], row["status"], row["resting_bpm"]) == (str(skipped), "incomplete", 59)
        context = json.loads(archive.read("MANIFEST.json"))["read_context"]
        assert context["core_daily_complete"] is False
        assert context["unrepresentable_days"] == [
            {"first": str(skipped), "last": str(skipped), "reason": "civil_day_unrepresentable"}
        ]


async def test_full_period_windows_and_unsupported_day(package_sessions, monkeypatch):
    last = FIRST + timedelta(days=64)
    await store(
        package_sessions,
        RESTING,
        summary(RESTING, "head", day=FIRST, beatsPerMinute=51),
        summary(RESTING, "tail", day=last, beatsPerMinute=58),
        summary(RESTING, "beyond-civil-stop", day=date.max, beatsPerMinute=54),
    )
    widths = []
    original = package_checks.daily_window

    def bounded(end, days, zone):
        widths.append(days)
        return original(end, days, zone)

    monkeypatch.setattr(package_checks, "daily_window", bounded)
    settings = Settings(_env_file=None)
    with await archive_at(
        package_sessions, export.ExportOptions(), daily_checks(settings)
    ) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        daily = jsonl(archive, "checks/daily.jsonl")
        assert len(daily) == 65 and max(widths) == 31
        assert daily[0]["date"] == FIRST.isoformat() and daily[-1]["date"] == last.isoformat()
        assert daily[31]["status"] == "empty"
        assert manifest["read_context"]["core_daily_complete"] is False
        assert manifest["read_context"]["unrepresentable_days"] == [
            {"first": "9999-12-31", "last": "9999-12-31", "reason": "civil_day_unrepresentable"}
        ]
        raw = jsonl(archive, "tables/raw/raw_health_data/part-0001.jsonl")
        assert "9999-12-31" in {r["source_start_time"][:10] for r in raw}


async def test_snapshot_clock_is_used_for_status(package_sessions, monkeypatch):
    await store(package_sessions, "steps", steps("today", 2, start=at(FIRST, 10)))

    async def frozen(_self, _session):
        return datetime(FIRST.year, FIRST.month, FIRST.day, 17, tzinfo=UTC)

    async with package_sessions() as session:
        monkeypatch.setattr(type(database(session)), "archive_snapshot_time", frozen)
    with await archive_at(
        package_sessions, export.ExportOptions(), daily_checks(Settings(_env_file=None))
    ) as archive:
        [row] = jsonl(archive, "checks/daily.jsonl")
        assert row["status"] == "partial"


# --- Unit G, part Pd: the written daily context is /2 ---------------------------------------
#
# A package written by this revision declares the daily method of the validity programme
# (method identifiers, invalid values rejected, civil-day ownership): dashboard_selected_days/2.
# Every other part of the context stays as it was: the status method, the provider scope, the
# comparison format, the normalized proof method and the selection key.

DAILY_V2 = {"daily": "dashboard_selected_days/2", "status": "dashboard_day_status/1"}
# Default settings' policy and archives (google, garmin, demo), as tests/test_package_preflight.py
# freezes it for a real export.
DEFAULT_SELECTION = "140a3cc134027b34"


async def _export_file(sessions, path, settings, *, derived):
    async with sessions() as session:
        with path.open("wb") as file:
            await export.export_snapshot(
                session, file, export.ExportOptions(derived=derived), daily_checks(settings)
            )
    with ZipFile(path) as archive:
        manifest_bytes = archive.read("MANIFEST.json")
        members = {
            name: archive.read(name) for name in archive.namelist() if name.startswith("checks/")
        }
    return json.loads(manifest_bytes), hashlib.sha256(manifest_bytes).hexdigest(), members


@pytest.mark.parametrize("derived", [True, False], ids=["full", "slim"])
async def test_written_package_declares_daily_v2_and_is_admitted(
    package_sessions, copied_cli, tmp_path, derived
):
    settings = Settings(_env_file=None)
    await store(package_sessions, RESTING, summary(RESTING, "rest", day=FIRST, beatsPerMinute=57))
    path = tmp_path / "current.zip"
    manifest, pin, members = await _export_file(package_sessions, path, settings, derived=derived)
    context = manifest["read_context"]
    assert context["methods"] == DAILY_V2
    assert (manifest["format"], manifest["format_version"]) == ("healthos-export", 1)
    assert manifest["provider_scope"]["version"] == context["scope_version"] == "provider_scope/1"
    assert context["selection_key"] == DEFAULT_SELECTION
    assert context["selection_key"] == selection_key(
        Policy.from_settings(settings), active_archives(settings)
    )
    assert context["core_daily_complete"] is True and context["unrepresentable_days"] == []
    keys = [json.loads(line) for line in members["checks/rebuild-keys.jsonl"].splitlines()]
    assert {line["method"] for line in keys if line["table"] == "resting_heart_rate"} == {
        "normalized/1"
    }
    # The canonical day the cache readers prove is /14; the package's own context is separate.
    assert CACHE_READERS.day_method == "source-daily/14"
    [row] = [json.loads(line) for line in members["checks/daily.jsonl"].splitlines()]
    assert (row["date"], row["resting_bpm"]) == (FIRST.isoformat(), 57)
    verified = verifier.verify_package(path, pin)
    assert verified.comparison_version == "healthos-derived/2"
    assert verified.derived is derived
    # Admission's daily step (package_preflight._check_daily_context) rebuilds this context.
    # The whole admission of a real export runs on PostgreSQL in tests/test_g_zip_roundtrip.py:
    # the test engine's jsonb spelling is not PostgreSQL's stored form.
    rebuilt = package_checks.PackageDayContext.from_package(
        context, manifest["provider_scope"], manifest["source_precedence"]
    )
    assert rebuilt.manifest([])["methods"] == DAILY_V2


async def test_zero_step_middle_day_is_measured_beside_invalid_edges(package_sessions):
    """A real zero step is a value: its day is represented, with its method and witness, while
    invalid resting summaries on both sides neither extend the period nor appear."""
    await store(
        package_sessions,
        RESTING,
        summary(RESTING, "invalid-first", day=FIRST, beatsPerMinute=-1),
        summary(RESTING, "invalid-middle", day=FIRST + timedelta(days=1), beatsPerMinute=0),
        summary(RESTING, "invalid-last", day=LAST, beatsPerMinute=-1),
    )
    await store(
        package_sessions, "steps", steps("still", 0, start=at(FIRST + timedelta(days=1), 10))
    )
    with await archive_at(
        package_sessions, export.ExportOptions(), daily_checks(Settings(_env_file=None))
    ) as archive:
        [row] = jsonl(archive, "checks/daily.jsonl")
        context = json.loads(archive.read("MANIFEST.json"))["read_context"]
    assert context["methods"] == DAILY_V2
    assert (row["date"], row["steps"], row["resting_bpm"]) == (
        (FIRST + timedelta(days=1)).isoformat(),
        0,
        None,
    )
    assert row["status"] == "missing"
    witness = row["sources"]["steps"]["selected"]
    assert (witness["provider"], witness["source"]) == ("GOOGLE", "FITBIT")
    # app/services/interpretation/step_totals.py: the Google step total's own method.
    assert (witness["method"], witness["definition"]) == (
        "google/steps/interval_prorated/1",
        "daily_step_total",
    )
    assert len(witness["evidence_ids"]) == 1 and witness["evidence_ids"][0].startswith(
        "raw.google."
    )
    assert row["sources"]["steps"]["alternatives"] == []
    for metric in ("resting_bpm", "sleep_seconds", "hrv_ms", "spo2"):
        assert row["sources"][metric] == {"selected": None, "alternatives": []}, metric


async def test_empty_source_keeps_an_empty_daily_member(package_sessions):
    for derived in (True, False):
        with await archive_at(
            package_sessions,
            export.ExportOptions(derived=derived),
            daily_checks(Settings(_env_file=None)),
        ) as archive:
            manifest = json.loads(archive.read("MANIFEST.json"))
            assert archive.read("checks/daily.jsonl") == b""
            assert manifest["read_context"]["methods"] == DAILY_V2
            assert manifest["read_context"]["core_daily_complete"] is True


# The E1 five-day rest-only fixture (tests/test_daily_validity_consumers.py
# check_five_day_parity): Google summaries on DAY-1..DAY+3, valid only on DAY (61); a Garmin
# primary 56 on DAY and a bound raw backup 57 on DAY+1; Apple 58 on DAY..DAY+2.
_FIVE_DAY_WINNERS = [
    (61, "FITBIT", "GOOGLE", "google/resting_bpm/beatsPerMinute/1"),
    (57, "GARMIN", "GARMIN", "garmin/resting_bpm/raw_backup/1"),
    # app/services/providers/apple_readers.py: the resting value is the day's last sample.
    (58, "HEALTH_KIT", "APPLE", "apple/resting_bpm/last_sample/1"),
]
_FIVE_DAY_LOSERS = [
    [("GARMIN", "GARMIN", 56), ("HEALTH_KIT", "APPLE", 58)],
    [("HEALTH_KIT", "APPLE", 58)],
    [],
]


async def _five_day_rest(sessions, *, valid_edges):
    from derived_records import DAY
    from test_daily_validity_consumers import add_garmin_rest

    dates = [DAY + timedelta(days=offset) for offset in range(-1, 4)]
    edges = {dates[0]: 49, dates[-1]: 53} if valid_edges else {}
    await store(
        sessions,
        RESTING,
        *(
            summary(
                RESTING,
                day.isoformat(),
                day=day,
                beatsPerMinute=61 if day == DAY else edges.get(day, 0),
            )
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


def _five_day_cell(row):
    proof = row["sources"]["resting_bpm"]
    winner = proof["selected"]
    return (
        row["resting_bpm"],
        (winner["source"], winner["provider"], winner["method"]) if winner else None,
        [(entry["source"], entry["provider"], entry["value"]) for entry in proof["alternatives"]],
    )


@pytest.mark.parametrize("valid_edges", [False, True], ids=["diagnostic-edges", "valid-edges"])
async def test_five_day_rest_package_in_both_modes(package_sessions, valid_edges):
    from support.daily_validity_sleep import apple_settings

    dates = await _five_day_rest(package_sessions, valid_edges=valid_edges)
    settings = apple_settings()
    checks = daily_checks(settings)
    daily = {}
    for derived in (True, False):
        with await archive_at(
            package_sessions, export.ExportOptions(derived=derived), checks
        ) as archive:
            daily[derived] = archive.read("checks/daily.jsonl")
            context = json.loads(archive.read("MANIFEST.json"))["read_context"]
            assert context["methods"] == DAILY_V2 and context["apple_selected"] is True
            assert context["core_daily_complete"] is True
    # The daily check does not depend on the derived switch: one set of bytes in both modes.
    assert daily[True] == daily[False]
    rows = [json.loads(line) for line in daily[True].splitlines()]
    exported = dates if valid_edges else dates[1:4]
    assert [row["date"] for row in rows] == [day.isoformat() for day in exported]
    middle = rows[1:4] if valid_edges else rows
    expected = [
        (value, (source, provider, method), losers)
        for (value, source, provider, method), losers in zip(
            _FIVE_DAY_WINNERS, _FIVE_DAY_LOSERS, strict=True
        )
    ]
    assert [_five_day_cell(row) for row in middle] == expected
    for row in middle:
        proof = row["sources"]["resting_bpm"]
        for entry in [proof["selected"], *proof["alternatives"]]:
            # Sorted, unique and nonempty witnesses on every side of the decision.
            assert entry["evidence_ids"] == sorted(set(entry["evidence_ids"])) != []
            assert entry["definition"] is None
        assert row["status"] == "missing"
        assert {m: row[m] for m in ("steps", "sleep_seconds", "hrv_ms", "spo2")} == dict.fromkeys(
            ("steps", "sleep_seconds", "hrv_ms", "spo2")
        )
    garmin_backup = middle[1]["sources"]["resting_bpm"]["selected"]["evidence_ids"]
    garmin_primary = middle[0]["sources"]["resting_bpm"]["alternatives"][0]["evidence_ids"]
    # The backup path cites the bound raw heart-rate record, the primary its daily summary.
    assert garmin_backup != garmin_primary
    if valid_edges:
        assert [_five_day_cell(rows[index])[:2] for index in (0, 4)] == [
            (49, ("FITBIT", "GOOGLE", "google/resting_bpm/beatsPerMinute/1")),
            (53, ("FITBIT", "GOOGLE", "google/resting_bpm/beatsPerMinute/1")),
        ]
        for edge in (rows[0], rows[4]):
            assert edge["sources"]["resting_bpm"]["alternatives"] == []
