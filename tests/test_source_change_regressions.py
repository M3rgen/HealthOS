"""Pin today's provider-change reads before the shared read contract lands.

The dashboard reader is the oracle for value, source, and alternatives. CSV and
history expose the selected value. Umay daily and the plugin health read expose
the selected value and source, and the plugin read exposes an evidence digest.
Interpretation reads source-separated Google and manual inputs. Analytics views
require a live Google raw row. Umay inventory and records read Google raw rows.
"""

import asyncio
import csv
import hashlib
import io
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import fit_factory
import pytest
from apple_norm_records import hae_metric
from apple_norm_records import quantity as apple_quantity
from derived_records import BAND, PHONE, sleep, steps, store, summary
from fastapi import HTTPException
from garmin_records import daily_steps, daily_summary, hrv_summary, store_page
from garmin_records import sleep as garmin_sleep
from identity_records import fitbit, legacy
from source_change_surfaces import (
    Cell,
    Stream,
    SurfaceContext,
    _snapshot,
    archive_listing,
    assert_oracle_agreement,
    plugin_read,
    read_selected_sleep,
    read_surfaces,
    record_entries,
    records_on,
    stream_key,
)
from sqlalchemy import select, update
from support.archive_evidence import protected_witness
from support.selection_oracle import KeyedOracle
from test_apple_readers import ingest as ingest_apple
from test_google_step_packet_reads import packet_store

from app.api.dashboard import ExportColumns, dashboard, export
from app.core.config import Settings
from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE
from app.core.plugin_dispatch_errors import WorkerUnavailable
from app.core.plugin_dispatch_port import InProcessDispatch
from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
from app.core.plugin_wire import WorkerCode
from app.google_health.data_types import REGISTRY
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import RestingHeartRate, SleepSession, Steps
from app.models.identity_tables import RawHealthDataSupersession
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from app.parsers.common import source_id
from app.parsers.identity import source_fingerprint
from app.services.dashboard_views import active_readers
from app.services.dashboard_views.active_readers import ReadSnapshot, read_policy
from app.services.dashboard_views.selected_read import selection_key, traced_dashboard_cell
from app.services.dashboard_views.sleep_sessions import (
    SleepChoiceQuery,
    choose_main_sleep,
    sleep_view,
)
from app.services.identities import Policy, source_precedence
from app.services.identities.identity_backfill import identity_backfill
from app.services.identities.identity_decisions import decide_sources
from app.services.identities.identity_options import SourceDecision
from app.services.interpretation import google_step_packets
from app.services.providers import active_archives, garmin_readers, ingestion_readers
from app.services.providers.fit_import import import_fit_bytes
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers import (
    BoundReader,
    DashboardQuery,
    PacketsUnusable,
    PluginReaders,
    health_evidence,
)
from app.services.umay.codex_health import read_health

RESTING = "daily-resting-heart-rate"
BAND_STREAM = stream_key(BAND)
EMPTY_EVIDENCE_DIGEST = "50beae776dc3b30eee2b9a95b43968f727a7932b07d389ef9614cafb3aa334cb"


def configure_surfaces(monkeypatch, **options):
    context = SurfaceContext(
        Settings(_env_file=None, app_env="test", **({"healthos_sources": "google"} | options))
    )
    # Umay's public dispatcher resolves these settings itself.
    monkeypatch.setattr(ingestion_readers, "get_settings", lambda: context.settings)
    monkeypatch.setattr(source_precedence, "get_settings", lambda: context.settings)
    return context


@pytest.fixture
def source_settings(monkeypatch, time_machine):
    context = configure_surfaces(monkeypatch)
    time_machine.move_to(context.cutoff, tick=False)
    return context


def at(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), UTC)


def step_stream(value, name):
    return Stream(BAND_STREAM, D(value), "estimated", ("uniform_interval_allocation",), (name,))


def parse_csv(response):
    assert response.body.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(io.StringIO(response.body.decode("utf-8-sig"), newline="")))


async def test_wide_csv_preserves_prefix_and_per_metric_origins(
    sessions, monkeypatch, source_settings
):
    day = date(2026, 10, 5)
    last = day + timedelta(days=1)
    quoted = 'EXAMPLE, "BAND"'
    await store(sessions, "steps", steps("csv-zero", 0, start=at(day, 8)))
    await store(
        sessions, "sleep", sleep("csv-night", at(day, 1), at(day, 3), source={"platform": quoted})
    )
    await store_page(
        sessions, "daily-summaries", [daily_summary(day, resting=53)], source_settings.cutoff
    )
    async with sessions.begin() as session:
        await normalize_window(session, day, day)
    await ingest_apple(sessions, apple_quantity("HeartRateVariabilitySDNN", 42, "ms", at(day, 9)))
    context = configure_surfaces(monkeypatch, healthos_sources="google,apple")
    async with sessions() as session:
        default = await export(2, last, context.zone, session, context.settings)
        response = await export(
            2, last, context.zone, session, context.settings, columns=ExportColumns(provenance=True)
        )
    # Default export bytes from before the change on this archive.
    assert default.body == (
        b"\xef\xbb\xbfdate,steps,sleep_seconds,resting_bpm,hrv_ms,spo2,status,timezone\r\n"
        b"2026-10-06,,,,,,empty,UTC\r\n"
        b"2026-10-05,0,7200.0,53.0,42.0,,missing,UTC\r\n"
    )
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == f'attachment; filename="healthos-{last}.csv"'
    header, empty, measured = parse_csv(response)
    metrics = ["steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2"]
    assert header == ["date", *metrics, "status", "timezone", "source", "provider"]
    assert empty[:8] == [str(last), "", "", "", "", "", "empty", "UTC"]
    assert measured[:8] == [str(day), "0", "7200.0", "53.0", "42.0", "", "missing", "UTC"]
    for column, origins in (
        (empty[8], [None] * 5),
        (empty[9], [None] * 5),
        (measured[8], ["FITBIT", quoted, "GARMIN", "HEALTH_KIT", None]),
        (measured[9], ["GOOGLE", "GOOGLE", "GARMIN", "APPLE", None]),
    ):
        assert list(json.loads(column).items()) == list(zip(metrics, origins, strict=True))


async def test_csv_uses_dashboard_fallback_after_worker_heart_timeout(
    sessions, source_settings, monkeypatch
):
    day = date(2026, 10, 5)
    await store(sessions, "steps", steps("csv-fallback-zero", 0, start=at(day, 8)))
    await ingest_apple(
        sessions,
        apple_quantity("StepCount", 480, "count", at(day, 8), at(day, 9)),
        apple_quantity("HeartRateVariabilitySDNN", 42, "ms", at(day, 9)),
    )
    context = configure_surfaces(
        monkeypatch, healthos_sources="google,apple", source_precedence_health="PROBE,FITBIT"
    )
    binding = LegacySourceBinding("example.synthetic", "EXAMPLE", "synthetic:", "PROBE")
    calls = []

    async def daily(_call, _window):
        calls.append("daily")
        return [DailyRead({day: {"steps": DailyValue(41, "PROBE", "EXAMPLE")}})]

    async def heart(_call, _window):
        calls.append("heart_rate")
        raise WorkerUnavailable(WorkerCode.TIMEOUT)

    class SyntheticWorker(InProcessDispatch):
        pass

    @asynccontextmanager
    async def admit(*_args, **_kwargs):
        yield SimpleNamespace(deadline=asyncio.get_running_loop().time() + 10)

    published = SimpleNamespace(plugin_id=binding.plugin_id, dispatch=SyntheticWorker())
    runtime = SimpleNamespace(snapshot=lambda: {binding.plugin_id: published}, admit=admit)

    def snapshot():
        admission = active_readers._ReaderAdmission(
            runtime, published, active_readers._ReadBudget(1), None, None
        )
        reader = BoundReader(
            binding,
            object(),
            ArchiveReaders("synthetic", daily=daily, heart_rate=heart),
            admission=admission,
            verified_daily=health_evidence.VerifiedDailyReader(binding, "synthetic", "ad" * 32),
        )
        return ReadSnapshot(PluginReaders((reader,)), frozenset(), object())

    monkeypatch.setattr(active_readers, "current_readers", snapshot)
    async with sessions() as session:
        args = (1, day, context.zone, session, context.settings)
        board = await dashboard(*args)
        plain = await export(*args)
        provenance = await export(*args, columns=ExportColumns(provenance=True))
        traced = await export(*args, columns=ExportColumns(evidence=True))
        cell = await traced_dashboard_cell(
            session, DashboardQuery(day, 1, context.zone), day, "steps", settings=context.settings
        )
    assert calls == ["daily", "heart_rate"] * 5
    assert board["unavailable_readers"] == [{"plugin_id": binding.plugin_id, "reason": "timeout"}]
    [shown] = board["days"]
    assert shown["steps"] == 0
    header, row = parse_csv(provenance)
    assert [parts[:8] for parts in (header, row)] == parse_csv(plain)
    assert [parts[:-1] for parts in parse_csv(traced)] == [header, row]
    assert cell.raw_selection.value == 0
    assert (cell.raw_selection.source, cell.raw_selection.provider) == ("FITBIT", "GOOGLE")
    sources, providers = (json.loads(value) for value in row[8:])
    for metric, value in zip(header[1:6], row[1:6], strict=True):
        assert value == ("" if shown[metric] is None else str(shown[metric]))
        assert sources[metric] == shown["sources"][metric]["source"]
        assert providers[metric] == shown["sources"][metric].get("provider")


def archive_digest(domain, content):
    canonical = json.dumps([domain, 1, content], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def test_csv_evidence_equals_traced_cell_with_and_without_packets(
    sessions, source_settings, monkeypatch
):
    day = date(2026, 10, 5)
    last = day + timedelta(days=1)
    relay = steps("csv-relay", 240, start=at(day, 8), source=PHONE)
    await store(sessions, "steps", relay, steps("csv-zero", 0, start=at(last, 8)))
    await store(
        sessions,
        "sleep",
        sleep("csv-first", at(day, 1), at(day, 4)),
        sleep("csv-overlap", at(day, 3), at(day, 5)),
    )
    await ingest_apple(sessions, apple_quantity("StepCount", 480, "count", at(day, 8), at(day, 9)))
    binding = LegacySourceBinding("example.synthetic", "EXAMPLE", "synthetic:", "EXAMPLE_SENSOR")
    calls = []

    async def daily(_call, window):
        calls.append(window)
        return [
            DailyRead(
                {
                    day: {"resting_bpm": DailyValue(61, "EXAMPLE_SENSOR", "EXAMPLE")},
                    last: {"sleep_seconds": DailyValue(90, "EXAMPLE_SENSOR", "EXAMPLE")},
                }
            )
        ]

    reader = BoundReader(
        binding,
        object(),
        ArchiveReaders("synthetic", daily=daily),
        verified_daily=health_evidence.VerifiedDailyReader(binding, "synthetic", "ae" * 32),
    )
    context = replace(
        configure_surfaces(monkeypatch, healthos_sources="google,apple"),
        snapshot=ReadSnapshot(PluginReaders((reader,)), frozenset(), object()),
    )
    packet_calls = []
    packet_store(monkeypatch, [relay, steps("csv-zero", 0, start=at(last, 8))], packet_calls)
    with _snapshot(context):
        async with sessions() as session:
            args = (2, last, context.zone, session, context.settings)
            normal = await export(*args, columns=ExportColumns(provenance=True))
            traced = await export(*args, columns=ExportColumns(evidence=True))
    assert len(calls) == 2 and calls[0] == calls[1]
    assert len(packet_calls) == 1

    async def unavailable(*_):
        raise PacketsUnusable
        yield  # pragma: no cover

    monkeypatch.setattr(google_step_packets, "packed_documents", unavailable)
    with _snapshot(context):
        async with sessions() as session:
            args = (2, last, context.zone, session, context.settings)
            raw = await export(*args, columns=ExportColumns(provenance=True))
            raw_trace = await export(*args, columns=ExportColumns(evidence=True))
            assert raw.body == normal.body and raw_trace.body == traced.body
            rows = parse_csv(traced)
            assert [row[:-1] for row in rows] == parse_csv(normal)
            header, plugin_sleep, mixed = rows
            assert header[-1] == "evidence_digest"
            assert mixed[1:6] == ["240", "14400.0", "61", "", ""]
            assert json.loads(mixed[9])["steps"] == "GOOGLE"
            assert json.loads(mixed[9])["resting_bpm"] == "EXAMPLE"
            assert plugin_sleep[1:3] == ["0", "90"]
            raw_rows = await session.execute(
                select(
                    RawHealthData.google_data_point_id, RawHealthData.id, RawHealthData.payload_hash
                )
            )
            witnesses = {
                name.rsplit("/", 1)[-1]: f"raw.google.{key}.{sha}" for name, key, sha in raw_rows
            }
            reader_witness = "reader." + archive_digest(
                "reader",
                [
                    "example.synthetic",
                    "synthetic",
                    "ae" * 32,
                    str(day),
                    "resting_bpm",
                    "bpm",
                    "resting_heart_rate",
                    "plugin/daily/1",
                    ["f", "404e800000000000"],
                ],
            )
            expected = {
                day: {
                    "steps": archive_digest("set", [witnesses["csv-relay"]]),
                    "sleep_seconds": archive_digest(
                        "set", sorted([witnesses["csv-first"], witnesses["csv-overlap"]])
                    ),
                    "resting_bpm": archive_digest("set", [reader_witness]),
                    "hrv_ms": EMPTY_EVIDENCE_DIGEST,
                    "spo2": EMPTY_EVIDENCE_DIGEST,
                },
                last: {
                    "steps": archive_digest("set", [witnesses["csv-zero"]]),
                    "sleep_seconds": {"digest": None, "reason": "reader_scope_unsupported"},
                    "resting_bpm": EMPTY_EVIDENCE_DIGEST,
                    "hrv_ms": EMPTY_EVIDENCE_DIGEST,
                    "spo2": EMPTY_EVIDENCE_DIGEST,
                },
            }
            query = DashboardQuery(last, 2, context.zone)
            for civil, row in ((day, mixed), (last, plugin_sleep)):
                digests = json.loads(row[-1])
                assert digests == expected[civil]
                for metric, digest in digests.items():
                    cell = await traced_dashboard_cell(
                        session, query, civil, metric, settings=context.settings
                    )
                    if metric == "sleep_seconds" and civil == last:
                        assert digest == {"digest": None, "reason": "reader_scope_unsupported"}
                        assert cell.evidence is None
                        assert cell.evidence_unavailable_reason == digest["reason"]
                    else:
                        assert digest == cell.evidence.digest
                        if metric == "sleep_seconds":
                            assert cell.evidence.count == 2
                        if metric == "resting_bpm" and civil == day:
                            assert cell.reader_origin.plugin_id == "example.synthetic"
    assert all(window == calls[0] for window in calls)
    for metric in ("steps", "resting_bpm", "hrv_ms", "spo2"):
        host = await plugin_read(sessions, metric, day, last, context)
        assert [row["evidence"]["digest"] for row in host["rows"]] == [
            expected[civil][metric] for civil in (day, last)
        ]
    host_sleep = await plugin_read(sessions, "sleep_sessions", day, day, context)
    sleep_witnesses = sorted({key for row in host_sleep["rows"] for key in row["evidence"]["ids"]})
    assert archive_digest("set", sleep_witnesses) == expected[day]["sleep_seconds"]


async def test_csv_evidence_refuses_plugin_hrv_without_definition(sessions, source_settings):
    day = date(2026, 10, 5)
    binding = LegacySourceBinding("example.synthetic", "EXAMPLE", "synthetic:", "EXAMPLE_SENSOR")

    async def daily(_call, _window):
        return [DailyRead({day: {"hrv_ms": DailyValue(33, "EXAMPLE_SENSOR", "EXAMPLE")}})]

    reader = BoundReader(
        binding,
        object(),
        ArchiveReaders("synthetic", daily=daily),
        verified_daily=health_evidence.VerifiedDailyReader(binding, "synthetic", "ae" * 32),
    )
    context = replace(
        source_settings, snapshot=ReadSnapshot(PluginReaders((reader,)), frozenset(), object())
    )
    with _snapshot(context):
        async with sessions() as session:
            args = (1, day, context.zone, session, context.settings)
            assert (
                parse_csv(await export(*args, columns=ExportColumns(provenance=True)))[1][4] == "33"
            )
            with pytest.raises(HTTPException) as error:
                await export(*args, columns=ExportColumns(evidence=True))
    assert (error.value.status_code, error.value.detail) == (503, "reader_scope_unsupported")


async def test_csv_legacy_garmin_sleep_digest_covers_validating_raw_version(
    sessions, source_settings
):
    day = date(2026, 10, 5)
    async with sessions.begin() as session:
        session.add(
            SleepSession(
                provider="GARMIN",
                google_data_point_id=f"synthetic:legacy-sleep:{day}",
                source_record_id=f"sleep:{day}",
                start_time=at(day, 1),
                end_time=at(day, 9),
                duration_seconds=28800,
                awake_seconds=1200,
            )
        )
    host = await plugin_read(sessions, "sleep_sessions", day, day, source_settings)
    [original] = host["rows"]
    [projection] = original["evidence"]["ids"]
    assert projection.startswith("projection.garmin.sleep.")

    async def exported_sleep():
        async with sessions() as session:
            response = await export(
                1,
                day,
                "UTC",
                session,
                source_settings.settings,
                columns=ExportColumns(evidence=True),
            )
        row = parse_csv(response)[1]
        return row[2], json.loads(row[-1])["sleep_seconds"]

    assert await exported_sleep() == ("27600.0", archive_digest("set", [projection]))
    digests = []
    for version, seconds in enumerate((28800, 28801)):
        await store_page(
            sessions,
            "sleep",
            [garmin_sleep(day, seconds=seconds)],
            source_settings.cutoff + timedelta(minutes=version),
        )
        async with sessions() as session:
            raw = await session.scalar(
                select(GarminRawRecord).order_by(GarminRawRecord.id.desc()).limit(1)
            )
            raw_witness = f"raw.garmin.{raw.id}.{raw.body_sha256}"
        value, digest = await exported_sleep()
        assert value == "27600.0"
        assert digest == archive_digest("set", sorted([projection, raw_witness]))
        digests.append(digest)
        host = await plugin_read(sessions, "sleep_sessions", day, day, source_settings)
        assert host["rows"][0]["evidence"] == original["evidence"]
    assert digests[0] != digests[1]

    await store_page(
        sessions,
        "sleep",
        [garmin_sleep(day, seconds=-1)],
        source_settings.cutoff + timedelta(minutes=2),
    )
    assert await exported_sleep() == ("", EMPTY_EVIDENCE_DIGEST)


async def direct_witnesses(sessions, model, provider, *filters, protected_settings=None):
    async with sessions() as session:
        rows = await session.scalars(select(model).where(*filters).order_by(model.id))
        return tuple(
            f"raw.{provider}.{row.id}.{row.body_sha256}"
            if protected_settings is None
            else protected_witness(
                provider, "direct", row.id, row.body_sha256, settings=protected_settings
            )
            for row in rows
        )


async def test_garmin_selected_and_bounded_version_witnesses(sessions, source_settings):
    day = date(2026, 9, 8)
    body = daily_steps(day, steps=710) | {"ownerId": "synthetic owner"}
    await store_page(sessions, "steps", [body], source_settings.cutoff)
    async with sessions.begin() as writer:
        await normalize_window(writer, day, day)
    selected = await plugin_read(sessions, "steps", day, day, source_settings)
    selected_ref = await direct_witnesses(sessions, GarminRawRecord, "garmin")
    bounded_ref = await direct_witnesses(
        sessions, GarminRawRecord, "garmin", protected_settings=source_settings.settings
    )
    (entry,) = await record_entries(sessions, "steps", day, day, source_settings)
    assert tuple(selected["rows"][0]["evidence"]["ids"]) == selected_ref
    assert (entry["evidence_id"],) == bounded_ref != selected_ref
    assert entry["payload_policy"] == "garmin_account_fields_omitted"
    assert entry["payload"] == daily_steps(day, steps=710)


async def test_provider_correction_of_an_existing_record(sessions, source_settings):
    first, last = date(2026, 9, 7), date(2026, 9, 8)
    original = steps("corr", 1234, start=at(first, 9))
    published = datetime(2026, 9, 9, 12, tzinfo=UTC)
    await store(sessions, "steps", original)
    await store_page(sessions, "steps", [daily_steps(last, steps=4321)], published)
    async with sessions.begin() as session:
        await normalize_window(session, last, last)
    before = await read_surfaces(sessions, "steps", first, last, source_settings)
    assert_oracle_agreement(before)

    await store(sessions, "steps", steps("corr", 987, start=at(first, 9)))
    await store_page(
        sessions, "steps", [daily_steps(last, steps=3456)], published + timedelta(minutes=1)
    )
    async with sessions.begin() as session:
        await normalize_window(session, last, last)
    after = await read_surfaces(sessions, "steps", first, last, source_settings)
    assert_oracle_agreement(after)

    assert before.dashboard == {first: Cell(D(1234), "FITBIT"), last: Cell(D(4321), "GARMIN")}
    assert after.dashboard == {first: Cell(D(987), "FITBIT"), last: Cell(D(3456), "GARMIN")}
    for reading in (before, after):
        assert reading.alternatives == {first: (), last: ()}
        assert reading.plugin_provider == {first: "GOOGLE", last: "GARMIN"}
        assert reading.plugin_evidence_count == {first: 1, last: 1}
    for day, old, new in zip(before.days, before.plugin_digests, after.plugin_digests, strict=True):
        assert old != new, day

    async with sessions() as session:
        (version,) = (await session.scalars(select(RawHealthDataVersion))).all()
        assert version.raw_json == original

    name = "synthetic/steps/corr"
    assert before.derived_streams == {first: (("GOOGLE", D(1234)),), last: (("GARMIN", D(4321)),)}
    assert after.derived_streams == {first: (("GOOGLE", D(987)),), last: (("GARMIN", D(3456)),)}
    for day in before.days:
        assert (
            before.daily_selected[day]["evidence"]["digest"]
            != (after.daily_selected[day]["evidence"]["digest"])
        )
    assert before.interpretation == {first: (step_stream(1234, name),), last: ()}
    assert after.interpretation == {first: (step_stream(987, name),), last: ()}
    assert before.missing[last] is after.missing[last] is False
    # Present scope; flips with the shared read contract. Analytics sees the corrected Google row.
    assert after.analytics == ((name, "GOOGLE", D(987)),)
    assert after.inventory == {("google", "steps"): 1, ("garmin", "steps"): 1}
    current = await direct_witnesses(
        sessions,
        GarminRawRecord,
        "garmin",
        GarminRawRecord.body["totalSteps"].as_integer() == 3456,
    )
    assert len(current) == 1
    assert after.records == (name, *current)
    assert after.record_witnesses == (*after.plugin_rows[0]["evidence"]["ids"], *current)


async def selected_baselines(sessions, first, last, metric, context):
    result = await read_health(
        sessions,
        {
            "action": "baseline",
            "basis": "selected",
            "start_date": str(first),
            "end_date": str(last),
            "metric": metric,
            "timezone": context.zone,
            "lookback_days": 14,
        },
        settings=context.settings,
    )
    return {row["date"]: row for row in result["summaries"]}


async def test_duplicate_record(sessions, clock, source_settings):
    day = date(2026, 9, 10)
    await store(sessions, RESTING, summary(RESTING, "dup-a", day=day, beatsPerMinute=61))
    clock.advance(minutes=5)
    await store(sessions, RESTING, summary(RESTING, "dup-b", day=day, beatsPerMinute=57))
    reading = await read_surfaces(sessions, "resting_bpm", day, day, source_settings)
    assert_oracle_agreement(reading)

    assert reading.dashboard == {day: Cell(D(57), "FITBIT")}
    assert reading.alternatives == {day: ()}
    assert reading.plugin_provider == {day: "GOOGLE"}
    assert reading.plugin_evidence_count == {day: 1}

    first = "synthetic/daily-resting-heart-rate/dup-a"
    last = "synthetic/daily-resting-heart-rate/dup-b"
    # Present scope; flips with the shared read contract.
    # The dashboard selects the later record and interpretation reports a conflict.
    assert reading.interpretation == {
        day: (Stream(BAND_STREAM, None, "conflict", ("conflicting_values",), (first, last)),)
    }
    assert reading.missing[day] is True
    selected = reading.derived_selected[day]
    assert (selected["value"], selected["rival_records"], selected["missing_reason"]) == (
        57,
        1,
        None,
    )
    assert reading.daily_selected[day]["evidence"]["digest"] == reading.umay_digests[0]
    baseline = (await selected_baselines(sessions, day, day, "resting_bpm", source_settings))[
        str(day)
    ]
    assert baseline["value"] == 57
    assert baseline["evidence_digest"] == reading.umay_digests[0]
    # Present scope; flips with the shared read contract. Analytics includes both Google rows.
    assert reading.analytics == ((first, "GOOGLE", D(61)), (last, "GOOGLE", D(57)))
    # Present scope; flips with the shared read contract. Inventory counts both records.
    assert reading.inventory == {("google", RESTING): 2}
    # Present scope; flips with the shared read contract.
    # Records list both Google entries, with equal start times ordered by raw UUID.
    assert tuple(sorted(reading.records)) == (first, last)


async def test_missing_versus_zero(sessions, source_settings):
    first, second, last = date(2026, 9, 14), date(2026, 9, 15), date(2026, 9, 16)
    await store(sessions, "steps", steps("zero", 0, start=at(first, 10)))
    await store_page(
        sessions,
        "steps",
        [daily_steps(second, steps=0)],
        datetime(2026, 9, 17, 12, tzinfo=UTC),
    )
    async with sessions.begin() as session:
        await normalize_window(session, second, second)
    reading = await read_surfaces(sessions, "steps", first, last, source_settings)
    assert_oracle_agreement(reading)

    assert reading.dashboard == {
        first: Cell(D(0), "FITBIT"),
        second: Cell(D(0), "GARMIN"),
        last: Cell(None, None),
    }
    for day in (first, second):
        assert reading.dashboard[day].value is not None
        assert reading.dashboard[day].value == 0
    assert reading.dashboard[last].value is None
    assert reading.csv_text[last] == ""
    assert reading.alternatives == dict.fromkeys(reading.days, ())
    assert reading.plugin_provider == {first: "GOOGLE", second: "GARMIN", last: None}
    assert reading.plugin_missing_reason[last] == "no_selected_measurement"

    name = "synthetic/steps/zero"
    # Present scope; flips with the shared read contract. Interpretation has only the Google zero.
    assert reading.interpretation == {first: (step_stream(0, name),), second: (), last: ()}
    assert reading.missing == {first: False, second: False, last: True}
    assert reading.derived_streams[second] == (("GARMIN", D(0)),)
    assert reading.daily_selected[second]["value"] == 0
    assert reading.daily_selected[last]["value"] is None
    baseline = await selected_baselines(sessions, first, last, "steps", source_settings)
    assert {day: row["value"] for day, row in baseline.items()} == {str(first): 0, str(second): 0}
    # Present scope; flips with the shared read contract. Analytics includes the Google zero.
    assert reading.analytics == ((name, "GOOGLE", D(0)),)
    assert reading.inventory == {("google", "steps"): 1, ("garmin", "steps"): 1}
    current = await direct_witnesses(sessions, GarminRawRecord, "garmin")
    assert len(current) == 1
    assert reading.records == (name, *current)
    assert reading.record_witnesses == tuple(
        row["evidence"]["ids"][0] for row in reading.plugin_rows if row["evidence"]["ids"]
    )


async def test_device_rename(sessions, source_settings):
    days = tuple(date(2026, 9, day) for day in range(21, 25))
    mk1 = {"platform": "FITBIT", "device": {"displayName": "Synthetic Wristband Mk1"}}
    mk2 = {"platform": "FITBIT", "device": {"displayName": "Synthetic Wristband Mk2"}}
    values = (58, 59, 60, 62)
    devices = (mk1, mk1, mk2, mk2)
    names = ("rhr-1", "rhr-2", "rhr-3", "rhr-4")
    await store(
        sessions,
        RESTING,
        *(
            summary(RESTING, name, day=day, source=device, beatsPerMinute=value)
            for name, day, device, value in zip(names, days, devices, values, strict=True)
        ),
    )
    reading = await read_surfaces(sessions, "resting_bpm", days[0], days[-1], source_settings)
    assert_oracle_agreement(reading)

    assert reading.dashboard == {
        day: Cell(D(value), "FITBIT") for day, value in zip(days, values, strict=True)
    }
    assert reading.alternatives == dict.fromkeys(days, ())
    assert reading.plugin_provider == dict.fromkeys(days, "GOOGLE")

    records = tuple(f"synthetic/{RESTING}/{name}" for name in names)
    assert all(
        cell["selected"] == {"source": "FITBIT", "provider": "GOOGLE"}
        for cell in reading.derived_selected.values()
    )
    # The rename splits the Google stream.
    assert stream_key(mk1) != stream_key(mk2)
    assert reading.interpretation == {
        day: (Stream(stream_key(device), D(value), "measured", (), (record,)),)
        for day, device, value, record in zip(days, devices, values, records, strict=True)
    }
    baseline = await selected_baselines(sessions, days[0], days[-1], "resting_bpm", source_settings)
    assert [baseline[str(day)]["support_days"] for day in days] == [0, 1, 2, 3]
    assert [baseline[str(day)]["evidence_digest"] for day in days] == list(reading.umay_digests)
    # Present scope; flips with the shared read contract. Analytics includes all four Google rows.
    assert reading.analytics == tuple(
        (record, "GOOGLE", D(value)) for record, value in zip(records, values, strict=True)
    )
    # Present scope; flips with the shared read contract. Inventory counts all four Google entries.
    assert reading.inventory == {("google", RESTING): 4}
    # Present scope; flips with the shared read contract. Records include both labels' entries.
    assert reading.records == records


async def test_winning_source_switch(sessions, source_settings):
    first, second, third, last = (date(2026, 9, day) for day in range(1, 5))
    await store(
        sessions,
        "steps",
        steps("band-1", 2100, start=at(first, 10)),
        steps("band-2", 2200, start=at(second, 10)),
    )
    published = datetime(2026, 9, 6, 12, tzinfo=UTC)
    for offset, (day, value) in enumerate(
        ((first, 2600), (second, 2700), (third, 2800), (last, 2900))
    ):
        await store_page(
            sessions,
            "steps",
            [daily_steps(day, steps=value)],
            published + timedelta(minutes=offset),
        )
    async with sessions.begin() as session:
        await normalize_window(session, first, last)
    reading = await read_surfaces(sessions, "steps", first, last, source_settings)
    assert_oracle_agreement(reading)

    assert reading.dashboard == {
        first: Cell(D(2100), "FITBIT"),
        second: Cell(D(2200), "FITBIT"),
        third: Cell(D(2800), "GARMIN"),
        last: Cell(D(2900), "GARMIN"),
    }
    assert reading.alternatives == {
        first: (("GARMIN", D(2600)),),
        second: (("GARMIN", D(2700)),),
        third: (),
        last: (),
    }
    assert reading.plugin_provider == {
        first: "GOOGLE",
        second: "GOOGLE",
        third: "GARMIN",
        last: "GARMIN",
    }

    band_first, band_second = "synthetic/steps/band-1", "synthetic/steps/band-2"
    # The legacy interpretation uses the Google subset.
    assert reading.interpretation == {
        first: (step_stream(2100, band_first),),
        second: (step_stream(2200, band_second),),
        third: (),
        last: (),
    }
    baseline = await selected_baselines(sessions, first, last, "steps", source_settings)
    assert baseline[str(third)]["provider"] == "GARMIN"
    assert baseline[str(third)]["support_days"] == 0
    assert "definition_or_method_break" in baseline[str(third)]["reason_codes"]
    assert baseline[str(last)]["evidence_digest"] == reading.umay_digests[-1]
    assert reading.missing[third] is reading.missing[last] is False
    assert reading.derived_streams == {
        first: (("GOOGLE", D(2100)), ("GARMIN", D(2600))),
        second: (("GOOGLE", D(2200)), ("GARMIN", D(2700))),
        third: (("GARMIN", D(2800)),),
        last: (("GARMIN", D(2900)),),
    }
    # Present scope; flips with the shared read contract. Analytics includes only Google rows.
    assert reading.analytics == ((band_first, "GOOGLE", D(2100)), (band_second, "GOOGLE", D(2200)))
    assert reading.inventory == {("google", "steps"): 2, ("garmin", "steps"): 4}
    connect = await direct_witnesses(sessions, GarminRawRecord, "garmin")
    assert len(connect) == 4
    assert reading.records == (band_first, band_second, *connect)
    assert reading.record_witnesses[:2] == tuple(
        row["evidence"]["ids"][0] for row in reading.plugin_rows[:2]
    )


async def test_sleep_crossing_a_day_boundary(sessions, source_settings):
    first, last = date(2026, 9, 17), date(2026, 9, 18)
    await store(
        sessions,
        "sleep",
        sleep(
            "night",
            start=at(first, 22, 40),
            end=at(last, 6, 25),
            summary={"minutesAsleep": 437},
        ),
    )
    reading = await read_surfaces(sessions, "sleep_seconds", first, last, source_settings)
    assert_oracle_agreement(reading)

    assert reading.dashboard == {first: Cell(None, None), last: Cell(D(26220), "FITBIT")}
    assert reading.alternatives == {first: (), last: ()}
    assert reading.plugin_provider == {last: "GOOGLE"}
    (plugin_row,) = reading.plugin_rows
    assert (plugin_row["value"], plugin_row["selected"]["source"]) == (26220, "FITBIT")
    ((wake_date, start, end, session_id),) = reading.plugin_sessions
    assert (wake_date, start, end) == (
        last,
        "2026-09-17T22:40:00.000000Z",
        "2026-09-18T06:25:00.000000Z",
    )
    assert session_id
    assert reading.plugin_sessions_again == reading.plugin_sessions

    name = "synthetic/sleep/night"
    # Present scope; flips with the shared read contract. The Google stream uses the wake day.
    assert reading.interpretation == {
        first: (),
        last: (Stream(BAND_STREAM, D(26220), "estimated", (), (name,)),),
    }
    assert reading.missing[first] is True
    # Present scope; flips with the shared read contract.
    # Analytics reports the full Google sleep interval and the dashboard reports asleep time.
    assert reading.analytics == ((name, "GOOGLE", D(27900)),)
    # Present scope; flips with the shared read contract. Inventory counts one Google session.
    assert reading.inventory == {("google", "sleep"): 1}
    # Present scope; flips with the shared read contract.
    # Records use interval overlap and the dashboard assigns sleep to the wake day.
    assert reading.records == (name,)
    assert await records_on(sessions, "sleep", first, first, source_settings) == (name,)
    assert await records_on(sessions, "sleep", last, last, source_settings) == (name,)
    (early,) = await record_entries(sessions, "sleep", first, first, source_settings)
    (late,) = await record_entries(sessions, "sleep", last, last, source_settings)
    assert early["evidence_id"] == late["evidence_id"] == reading.record_witnesses[0]
    assert (early["start"], early["end"]) == (late["start"], late["end"])

    empty, main = await read_selected_sleep(
        sessions, first, last, source_settings, reading.plugin_rows
    )
    assert empty["state"] == "empty"
    assert (main["asleep_seconds"], main["total_seconds"]) == (26220, 26220)
    # P07/P08: the host keeps the plain session id; Umay receives its keyed tag.
    assert main["main_session_id"] == KeyedOracle(source_settings.settings).session(session_id)


def test_oracle_settings_are_the_defaults(source_settings):
    assert read_policy(source_settings.settings) == Policy()
    assert all(archive.name != "apple" for archive in active_archives(source_settings.settings))


def assert_outside_legacy_scope(reading, day):
    assert reading.interpretation == {day: ()}
    assert reading.analytics == ()


async def test_linked_duplicate_r2(sessions, source_settings, clock):
    day = date(2026, 9, 28)
    original_source, renamed = fitbit("Synthetic band"), fitbit("Synthetic band revised")
    original = steps("held", 180, start=at(day, 9), source=original_source)
    keeper = steps("keeper", 180, start=at(day, 9), source=renamed)
    spec = REGISTRY["steps"]
    for row, seen in ((original, clock.now), (keeper, clock.advance(minutes=1))):
        row.pop("name")  # Named Google points do not participate in device reconciliation.
        await legacy(sessions, spec, row, seen)
    backfill = await identity_backfill(sessions, data_types=["steps"])
    assert backfill["steps"].error is None
    first, second = source_fingerprint(original_source)[:12], source_fingerprint(renamed)[:12]
    before = await read_surfaces(sessions, "steps", day, day, source_settings)
    await decide_sources(sessions, "steps", request=SourceDecision("link", first, second))
    held = await read_surfaces(sessions, "steps", day, day, source_settings)
    await decide_sources(sessions, "steps", request=SourceDecision("reject", first, second))
    restored = await read_surfaces(sessions, "steps", day, day, source_settings)

    for reading in (before, held, restored):
        assert_oracle_agreement(reading)
    assert before == restored
    old_name, kept_name = (source_id(spec, row) for row in (original, keeper))
    assert before.dashboard == {day: Cell(D(360), "FITBIT")}
    assert held.dashboard == {day: Cell(D(180), "FITBIT")}
    assert held.alternatives == {day: ()}
    assert held.analytics == ((kept_name, "GOOGLE", D(180)),)
    assert before.analytics == tuple(sorted(((old_name, "GOOGLE", D(180)), *held.analytics)))
    assert held.inventory == {("google", "steps"): 1}
    assert before.inventory == {("google", "steps"): 2}
    assert held.records == (kept_name,)
    assert set(before.records) == {old_name, kept_name}
    # P06 adds a selected result; keep the eligible witnesses in the legacy streams.
    assert {row.records for row in before.interpretation[day]} == {(old_name,), (kept_name,)}
    assert [row.records for row in held.interpretation[day]] == [(kept_name,)]
    async with sessions() as session:
        (link,) = (await session.scalars(select(RawHealthDataSupersession))).all()
        old_raw = await session.get(RawHealthData, link.old_raw_id)
        keeper_raw = await session.get(RawHealthData, link.new_raw_id)
        assert (old_raw.google_data_point_id, keeper_raw.google_data_point_id) == (
            old_name,
            kept_name,
        )
    old_witness, keeper_witness = (
        f"raw.google.{raw.id}.{raw.payload_hash}" for raw in (old_raw, keeper_raw)
    )
    assert held.plugin_rows[0]["evidence"]["ids"] == (keeper_witness,)
    assert before.plugin_evidence_count == {day: 2}
    assert set(before.plugin_rows[0]["evidence"]["ids"]) == {old_witness, keeper_witness}
    assert held.plugin_digests != before.plugin_digests


async def seed_garmin_sleep(sessions, day, start, end, seconds, published):
    body = garmin_sleep(day, seconds=seconds) | {
        "sleepStartTimestampGMT": int(start.timestamp() * 1000),
        "sleepEndTimestampGMT": int(end.timestamp() * 1000),
        "awakeSleepSeconds": 0,
    }
    await store_page(sessions, "sleep", [body], published)


async def test_sleep_roles_r6(sessions, source_settings):
    day, next_day = date(2026, 9, 30), date(2026, 10, 1)
    night = sleep("night", start=at(day - timedelta(days=1), 23), end=at(day, 4))
    daytime = sleep("daytime", start=at(day, 12), end=at(day, 16))
    await store(sessions, "sleep", night, daytime)
    await seed_garmin_sleep(
        sessions, next_day, at(next_day, 9), at(next_day, 15), 21600, source_settings.cutoff
    )
    async with sessions.begin() as session:
        await normalize_window(session, next_day, next_day)
    before = await read_surfaces(sessions, "sleep_seconds", day, next_day, source_settings)
    assert_oracle_agreement(before)
    assert before.plugin is None
    assert before.dashboard == {day: Cell(D(32400), "FITBIT"), next_day: Cell(D(21600), "GARMIN")}
    assert before.plugin_provider == {day: "GOOGLE", next_day: "GARMIN"}
    assert tuple(row["value"] for row in before.plugin_rows) == (18000, 14400, 21600)
    assert len({row[3] for row in before.plugin_sessions}) == 3
    assert tuple((wake, start, end) for wake, start, end, _ in before.plugin_sessions) == (
        (day, "2026-09-29T23:00:00.000000Z", "2026-09-30T04:00:00.000000Z"),
        (day, "2026-09-30T12:00:00.000000Z", "2026-09-30T16:00:00.000000Z"),
        (next_day, "2026-10-01T09:00:00.000000Z", "2026-10-01T15:00:00.000000Z"),
    )
    initial, direct = await read_selected_sleep(
        sessions, day, next_day, source_settings, before.plugin_rows
    )
    assert (initial["asleep_seconds"], direct["asleep_seconds"]) == (18000, 21600)
    assert (initial["total_seconds"], direct["total_seconds"]) == (32400, 21600)
    async with sessions.begin() as session:
        google = {
            row.google_data_point_id: f"raw.google.{row.id}.{row.payload_hash}"
            for row in await session.scalars(select(RawHealthData))
        }
        settings = source_settings.settings
        view = await sleep_view(session, query=DashboardQuery(day, 1, "UTC"), settings=settings)
        evening, midday = view["days"][0]["sessions"]
        assert (evening["role"], midday["role"]) == ("main", "additional")
        result = await choose_main_sleep(
            session, query=SleepChoiceQuery(day, "UTC", midday["key"], "main"), settings=settings
        )
        chosen = result["day"]
        assert chosen["main_by"] == "user"
        assert chosen["total_seconds"] == 32400
        assert [(row["key"], row["role"]) for row in chosen["sessions"]] == [
            (midday["key"], "main"),
            (evening["key"], "additional"),
        ]
    assert [row["evidence"]["ids"] for row in before.plugin_rows[:2]] == [
        (google[night["name"]],),
        (google[daytime["name"]],),
    ]
    assert before.plugin_rows[2]["evidence"]["ids"][0].startswith("raw.garmin.")
    after = await read_surfaces(sessions, "sleep_seconds", day, next_day, source_settings)
    assert replace(after, derived_sleep=before.derived_sleep) == before
    assert before.derived_sleep[day]["main_by"] == "rule"
    assert after.derived_sleep[day]["main_by"] == "user"
    choice = KeyedOracle(source_settings.settings).choice(midday["key"])
    assert after.derived_sleep[day]["main_session_key"] == choice
    assert after.analytics == (
        (daytime["name"], "GOOGLE", D(14400)),
        (night["name"], "GOOGLE", D(18000)),
    )
    assert after.inventory == {("google", "sleep"): 2, ("garmin", "sleep"): 1}
    direct_raw = await direct_witnesses(sessions, GarminRawRecord, "garmin")
    protected = await direct_witnesses(
        sessions, GarminRawRecord, "garmin", protected_settings=source_settings.settings
    )
    assert len(direct_raw) == 1
    assert after.plugin_rows[2]["evidence"]["ids"] == direct_raw
    assert after.records == (night["name"], daytime["name"], *protected)
    assert after.record_witnesses == (google[night["name"]], google[daytime["name"]], *protected)
    assert after.missing == {day: False, next_day: False}
    selected, direct_after = await read_selected_sleep(
        sessions, day, next_day, source_settings, after.plugin_rows
    )
    assert selected["asleep_seconds"] == 14400 and selected["total_seconds"] == 32400
    assert selected["main_session_key"] == choice and selected["main_by"] == "user"
    assert selected["main_session_id"] == initial["sessions"][1]["session_id"]
    assert direct_after == direct
    result = await read_health(
        sessions,
        {"action": "sleep", "start_date": str(day), "end_date": str(next_day), "timezone": "UTC"},
    )
    (stream,) = result["summaries"]
    assert (stream["date"], stream["value"]) == (str(day), 32400)


async def test_garmin_daily_metrics_r7(sessions, source_settings):
    day = date(2026, 10, 3)
    published = source_settings.cutoff
    await store_page(sessions, "steps", [daily_steps(day, steps=6300)], published)
    await store_page(sessions, "daily-summaries", [daily_summary(day, resting=53)], published)
    await store_page(sessions, "hrv-summaries", [hrv_summary(day)], published)
    await store_page(sessions, "spo2", [{"calendarDate": str(day), "averageSpO2": 96}], published)
    await seed_garmin_sleep(
        sessions, day, at(day - timedelta(days=1), 23), at(day, 7), 28800, published
    )
    async with sessions.begin() as session:
        await normalize_window(session, day, day)
    for metric, value, kind in (
        ("steps", 6300, "steps"),
        ("resting_bpm", 53, "daily-summaries"),
        ("hrv_ms", 40, "hrv-summaries"),
        ("spo2", 96, "spo2"),
        ("sleep_seconds", 28800, "sleep"),
    ):
        reading = await read_surfaces(sessions, metric, day, day, source_settings)
        assert_oracle_agreement(reading)
        assert reading.dashboard == {day: Cell(D(value), "GARMIN")}
        assert_outside_legacy_scope(reading, day)
        assert reading.inventory == {
            ("garmin", name): 1
            for name in ("steps", "daily-summaries", "hrv-summaries", "spo2", "sleep")
        }
        expected = await direct_witnesses(
            sessions,
            GarminRawRecord,
            "garmin",
            GarminRawRecord.kind == kind,
            protected_settings=source_settings.settings
            if kind in {"daily-summaries", "sleep"}
            else None,
        )
        assert len(expected) == 1 and reading.record_witnesses == expected
        assert reading.derived_streams[day] == (("GARMIN", D(value)),)
        assert reading.daily_selected[day]["evidence"]["digest"] == reading.umay_digests[0]
        assert reading.plugin_provider == {day: "GARMIN"}
        (row,) = reading.plugin_rows
        assert row["value"] == value
        assert row["evidence"]["count"] == 1
        assert row["evidence"]["ids"][0].startswith("raw.garmin.")
        if kind in {"daily-summaries", "sleep"}:
            assert row["evidence"]["ids"] == await direct_witnesses(
                sessions, GarminRawRecord, "garmin", GarminRawRecord.kind == kind
            )
        if metric in {"hrv_ms", "spo2"}:
            assert reading.history is None


async def test_apple_enabled_disabled_r8(sessions, source_settings, monkeypatch):
    day = date(2026, 10, 4)
    await ingest_apple(sessions, apple_quantity("StepCount", 420, "count", at(day, 8), at(day, 9)))
    enabled = configure_surfaces(monkeypatch, healthos_sources="google,apple")
    on = await read_surfaces(sessions, "steps", day, day, enabled)
    assert_oracle_agreement(on)
    assert on.dashboard == {day: Cell(D(420), "HEALTH_KIT")}
    assert_outside_legacy_scope(on, day)
    assert on.derived_streams[day] == (("APPLE", D(420)),)
    assert on.daily_selected[day]["evidence"]["digest"] == on.umay_digests[0]
    assert on.plugin_provider == {day: "APPLE"}
    (row,) = on.plugin_rows
    async with sessions() as session:
        raw = (await session.scalars(select(AppleRawRecord))).one()
        witness = f"raw.apple.{raw.id}.{raw.body_sha256}"
    assert row["evidence"]["ids"] == (witness,)
    assert on.inventory == {("apple", "HKQuantityTypeIdentifierStepCount"): 1}
    assert on.records == on.record_witnesses == (witness,)

    disabled = configure_surfaces(monkeypatch)
    assert disabled == source_settings
    off = await read_surfaces(sessions, "steps", day, day, disabled)
    assert_oracle_agreement(off)
    assert off.dashboard == {day: Cell(None, None)}
    assert off.derived_streams[day] == () and off.daily_selected[day]["value"] is None
    assert off.plugin_provider == {day: None}
    assert off.plugin_evidence_count == {day: 0}
    assert off.plugin_missing_reason == {day: "no_selected_measurement"}
    assert (off.interpretation, off.analytics, off.inventory, off.records) == (
        on.interpretation,
        on.analytics,
        on.inventory,
        on.records,
    )
    # P10 lists Apple raw records with either setting; disabling Apple only removes selection.
    async with sessions() as session:
        retained = await session.get(AppleRawRecord, raw.id)
        assert retained.body_sha256 == raw.body_sha256
    assert selection_key(read_policy(enabled.settings), active_archives(enabled.settings)) != (
        selection_key(read_policy(disabled.settings), active_archives(disabled.settings))
    )


async def test_relay_tie_r9(sessions, source_settings, monkeypatch):
    day = date(2026, 10, 5)
    relay = steps("relay", 240, start=at(day, 8), source=PHONE)
    await store(sessions, "steps", relay)
    await ingest_apple(sessions, apple_quantity("StepCount", 480, "count", at(day, 8), at(day, 9)))
    context = configure_surfaces(monkeypatch, healthos_sources="google,apple")
    reading = await read_surfaces(sessions, "steps", day, day, context)
    assert_oracle_agreement(reading)
    assert reading.dashboard == {day: Cell(D(240), "HEALTH_KIT")}
    assert reading.plugin_provider == {day: "GOOGLE"}
    assert reading.alternatives == {day: (("HEALTH_KIT", D(480)),)}
    (alternative,) = reading.dashboard_sources[day]["alternatives"]
    assert alternative["provider"] == "APPLE"
    (wire,) = reading.plugin_rows
    async with sessions() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
        assert wire["evidence"]["ids"] == (f"raw.google.{raw.id}.{raw.payload_hash}",)
    # P06 adds the direct stream, P10 lists both archives, P13 projects the relay winner.
    (stream,) = reading.interpretation[day]
    assert (stream.source, stream.value, stream.records) == (
        stream_key(PHONE),
        D(240),
        (relay["name"],),
    )
    assert reading.analytics == ((relay["name"], "GOOGLE", D(240)),)
    assert reading.inventory == {
        ("google", "steps"): 1,
        ("apple", "HKQuantityTypeIdentifierStepCount"): 1,
    }
    direct = await direct_witnesses(sessions, AppleRawRecord, "apple")
    assert len(direct) == 1
    assert reading.records == (*direct, relay["name"])
    assert reading.record_witnesses == (*direct, *wire["evidence"]["ids"])


async def test_hrv_definitions_r11(sessions, source_settings, monkeypatch):
    day = date(2026, 10, 6)
    kind = "daily-heart-rate-variability"
    google = summary(kind, "rmssd", day, rootMeanSquareOfSuccessiveDifferencesMilliseconds=40)
    await store(sessions, kind, google)
    await ingest_apple(
        sessions, apple_quantity("HeartRateVariabilitySDNN", "0.05", "s", at(day, 9))
    )
    for order, source, value, provider, definition, other, other_definition in (
        ("FITBIT,GARMIN,HEALTH_KIT", "FITBIT", 40, "GOOGLE", "RMSSD", 50, "SDNN"),
        ("HEALTH_KIT,FITBIT,GARMIN", "HEALTH_KIT", 50, "APPLE", "SDNN", 40, "RMSSD"),
    ):
        context = configure_surfaces(
            monkeypatch, healthos_sources="google,apple", source_precedence_health=order
        )
        reading = await read_surfaces(sessions, "hrv_ms", day, day, context)
        assert_oracle_agreement(reading)
        assert reading.history is None
        assert reading.dashboard == {day: Cell(D(value), source)}
        assert reading.plugin_provider == {day: provider}
        assert reading.plugin_rows[0]["definition"] == definition
        (alternative,) = reading.dashboard_sources[day]["alternatives"]
        assert (alternative["value"], alternative["hrv_definition"]) == (other, other_definition)
        assert reading.interpretation_definitions == {day: ("daily_rmssd", "SDNN")}
        assert reading.derived_selected[day]["definition"] == definition
        baseline = (await selected_baselines(sessions, day, day, "hrv_ms", context))[str(day)]
        assert (baseline["value"], baseline["provider"], baseline["definition"]) == (
            value,
            provider,
            definition,
        )
        assert baseline["evidence_digest"] == reading.umay_digests[0]

        (stream,) = reading.interpretation[day]
        assert (stream.value, stream.records) == (D(40), (google["name"],))
        assert reading.analytics == ((google["name"], "GOOGLE", D(40)),)
        assert reading.inventory == {
            ("google", kind): 1,
            ("apple", "HKQuantityTypeIdentifierHeartRateVariabilitySDNN"): 1,
        }
        direct = await direct_witnesses(sessions, AppleRawRecord, "apple")
        assert len(direct) == 1
        async with sessions() as session:
            raw = (await session.scalars(select(RawHealthData))).one()
        assert reading.records == (google["name"], *direct)
        assert reading.record_witnesses == (f"raw.google.{raw.id}.{raw.payload_hash}", *direct)


async def test_policy_key_r12(sessions, source_settings, monkeypatch):
    day = date(2026, 10, 7)
    google = steps("prefer-band", 330, start=at(day, 8))
    await store(sessions, "steps", google)
    await store_page(sessions, "steps", [daily_steps(day, steps=710)], source_settings.cutoff)
    async with sessions.begin() as session:
        await normalize_window(session, day, day)
    first = await read_surfaces(sessions, "steps", day, day, source_settings)
    reversed_policy = configure_surfaces(
        monkeypatch, source_precedence_health="GARMIN,FITBIT,HEALTH_KIT"
    )
    second = await read_surfaces(sessions, "steps", day, day, reversed_policy)
    direct = await direct_witnesses(sessions, GarminRawRecord, "garmin")
    assert len(direct) == 1
    for reading in first, second:
        assert_oracle_agreement(reading)
        assert reading.interpretation == {day: (step_stream(330, google["name"]),)}
        assert reading.analytics == ((google["name"], "GOOGLE", D(330)),)
        assert reading.inventory == {("google", "steps"): 1, ("garmin", "steps"): 1}
        assert reading.records == (google["name"], *direct)
    assert first.dashboard == {day: Cell(D(330), "FITBIT")}
    assert second.dashboard == {day: Cell(D(710), "GARMIN")}
    assert second.alternatives == {day: (("FITBIT", D(330)),)}
    assert second.plugin_provider == {day: "GARMIN"}
    assert first.plugin_digests != second.plugin_digests
    assert first.daily_selected[day]["selection_key"] != second.daily_selected[day]["selection_key"]
    assert first.daily_selected[day]["value"] == 330
    assert second.daily_selected[day]["value"] == 710
    archives = active_archives(source_settings.settings)
    assert selection_key(read_policy(source_settings.settings), archives) != selection_key(
        read_policy(reversed_policy.settings), archives
    )
    restored = configure_surfaces(monkeypatch)
    assert await read_surfaces(sessions, "steps", day, day, restored) == first


async def test_plugin_only_day_r13(sessions, source_settings):
    day = date(2026, 10, 8)
    binding = LegacySourceBinding("example.synthetic", "EXAMPLE", "synthetic:", "EXAMPLE_SENSOR")

    async def daily(_call, _window):
        return [DailyRead({day: {"steps": DailyValue(913, "EXAMPLE_SENSOR", "EXAMPLE")}})]

    reader = BoundReader(
        binding,
        object(),
        ArchiveReaders("synthetic", daily=daily),
        verified_daily=health_evidence.VerifiedDailyReader(binding, "synthetic", "ae" * 32),
    )
    context = replace(
        source_settings, snapshot=ReadSnapshot(PluginReaders((reader,)), frozenset(), object())
    )
    reading = await read_surfaces(sessions, "steps", day, day, context)
    source = "OTHER." + health_evidence.digest("source", "EXAMPLE_SENSOR")[:16]
    assert_oracle_agreement(reading, plugin_source=source)
    assert reading.dashboard == {day: Cell(D(913), "EXAMPLE_SENSOR")}
    assert_outside_legacy_scope(reading, day)
    assert reading.inventory == {}
    assert reading.records == ()
    (row,) = reading.plugin_rows
    assert row["selected"]["origin"]["release_digest"] == "ae" * 32
    assert row["evidence"]["count"] == 1
    assert row["evidence"]["ids"][0].startswith("reader.")
    assert reading.derived_selected[day]["selected"] is None
    assert reading.daily_selected[day]["missing_reason"] == "plugin_reader_not_cached"
    assert reading.daily_selected[day]["evidence"] is None
    assert reading.missing[day] is True
    empty = await read_surfaces(sessions, "steps", day, day, source_settings)
    assert_oracle_agreement(empty)
    assert empty.dashboard == {day: Cell(None, None)}
    assert empty.plugin_evidence_count == {day: 0}
    assert empty.interpretation == reading.interpretation


@pytest.mark.parametrize(("day", "hours"), [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
async def test_paris_dst_r15(sessions, source_settings, day, hours):
    context = replace(source_settings, zone="Europe/Paris")
    zone = ZoneInfo(context.zone)
    previous, following = day - timedelta(days=1), day + timedelta(days=1)
    start, stop = (datetime.combine(d, time.min, zone).astimezone(UTC) for d in (day, following))
    assert stop - start == timedelta(hours=hours)
    # All three days get evidence. Only the matching interval contributes to the transition day.
    intervals = (
        steps("before", 7, start=start - timedelta(hours=1), end=start),
        steps("transition", 250, start=start, end=stop),
        steps("after", 9, start=stop, end=stop + timedelta(hours=1)),
    )
    await store(sessions, "steps", *intervals)
    reading = await read_surfaces(sessions, "steps", previous, following, context)
    assert_oracle_agreement(reading)
    assert reading.dashboard == {
        previous: Cell(D(7), "FITBIT"),
        day: Cell(D(250), "FITBIT"),
        following: Cell(D(9), "FITBIT"),
    }
    assert reading.interpretation == {
        civil_day: (step_stream(value, row["name"]),)
        for civil_day, value, row in zip(reading.days, (7, 250, 9), intervals, strict=True)
    }
    assert reading.analytics == tuple(
        sorted(
            (row["name"], "GOOGLE", D(value))
            for row, value in zip(intervals, (7, 250, 9), strict=True)
        )
    )
    assert reading.inventory == {("google", "steps"): 3}
    assert reading.records == tuple(row["name"] for row in intervals)
    assert reading.plugin_evidence_count == dict.fromkeys(reading.days, 1)

    night = sleep("dst-night", start=start - timedelta(hours=1), end=start + timedelta(hours=6))
    next_night = sleep("next-midnight", start=stop - timedelta(hours=1), end=stop)
    await store(sessions, "sleep", night, next_night)
    slept = await read_surfaces(sessions, "sleep_seconds", day, following, context)
    assert_oracle_agreement(slept)
    # P08 selects the main interval on its own wake day, including both DST boundaries.
    assert slept.dashboard == {day: Cell(D(25200), "FITBIT"), following: Cell(D(3600), "FITBIT")}
    assert tuple(
        (wake, datetime.fromisoformat(begin), datetime.fromisoformat(end))
        for wake, begin, end, _ in slept.plugin_sessions
    ) == (
        (day, start - timedelta(hours=1), start + timedelta(hours=6)),
        (following, stop - timedelta(hours=1), stop),
    )
    assert len({row["session_id"] for row in slept.plugin_rows}) == 2
    assert [row["evidence"]["count"] for row in slept.plugin_rows] == [1, 1]
    assert slept.analytics == (
        (night["name"], "GOOGLE", D(25200)),
        (next_night["name"], "GOOGLE", D(3600)),
    )
    assert {
        civil_day: [(row.value, row.records) for row in rows]
        for civil_day, rows in slept.interpretation.items()
    } == {
        day: [(D(25200), (night["name"],))],
        following: [(D(3600), (next_night["name"],))],
    }
    assert slept.inventory == {("google", "sleep"): 2, ("google", "steps"): 3}
    assert slept.records == (night["name"], next_night["name"])
    async with sessions() as session:
        raw = {
            row.google_data_point_id: f"raw.google.{row.id}.{row.payload_hash}"
            for row in await session.scalars(select(RawHealthData))
        }
    assert [row["evidence"]["ids"] for row in reading.plugin_rows] == [
        (raw[interval["name"]],) for interval in intervals
    ]
    assert [row["evidence"]["ids"] for row in slept.plugin_rows] == [
        (raw[night["name"]],),
        (raw[next_night["name"]],),
    ]

    main, short = await read_selected_sleep(sessions, day, following, context, slept.plugin_rows)
    assert main["asleep_seconds"] == 25200 and main["sessions"][0]["role"] == "main"
    assert short["asleep_seconds"] is None and short["total_seconds"] == 3600
    assert short["sessions"][0]["role"] == "additional"


async def check_google_eligibility(sessions, context):
    day = date(2026, 10, 9)
    live = steps("live", 120, start=at(day, 8))
    deleted = steps("source-deleted", 240, start=at(day, 10))
    quarantined = steps("quarantined", 480, start=at(day, 12))
    await store(sessions, "steps", live, deleted, quarantined)
    async with sessions.begin() as session:
        rows = {r.google_data_point_id: r for r in await session.scalars(select(RawHealthData))}
        rows[deleted["name"]].source_deleted_at = context.cutoff
        rows[quarantined["name"]].is_quarantined = True
        kept = rows[live["name"]]
        witness = f"raw.google.{kept.id}.{kept.payload_hash}"
    reading = await read_surfaces(sessions, "steps", day, day, context)
    assert_oracle_agreement(reading)
    assert reading.dashboard == {day: Cell(D(120), "FITBIT")}
    assert reading.plugin_rows[0]["evidence"]["ids"] == (witness,)
    assert reading.interpretation == {day: (step_stream(120, live["name"]),)}
    assert reading.analytics == ((live["name"], "GOOGLE", D(120)),)
    assert reading.inventory == {("google", "steps"): 1}
    assert reading.records == (live["name"],)
    async with sessions() as session:
        assert set(await session.scalars(select(RawHealthData.google_data_point_id))) == set(rows)


async def fit_listings(sessions, day, context):
    inventory = await archive_listing(
        sessions, {"action": "inventory", "timezone": context.zone}, "streams", context
    )
    records = {}
    for kind in (FIT_EXERCISE.name, FIT_HEART_RATE.name):
        rows = await record_entries(sessions, kind, day, day, context)
        assert all(row["provider"] == "fit" for row in rows)
        witnesses = {row["evidence_id"] for row in rows}
        assert len(witnesses) == len(rows)
        records["fit", kind] = len(witnesses)
    return {(row["provider"], row["data_type"]): row["count"] for row in inventory}, records


async def check_fit_eligibility(sessions, context):
    start = fit_factory.START
    day = start.date()
    stop = start + timedelta(hours=1)
    async with sessions.begin() as session:
        await import_fit_bytes(session, fit_factory.activity())
        assert len(await garmin_readers.workouts(session, start, stop)) == 1
        assert [
            value for _, value in await garmin_readers.heart_rate_samples(session, start, stop)
        ] == [120, 121]
    assert await fit_listings(sessions, day, context) == (
        {("fit", FIT_FILE.name): 1, ("fit", FIT_EXERCISE.name): 1, ("fit", FIT_HEART_RATE.name): 2},
        {("fit", FIT_EXERCISE.name): 1, ("fit", FIT_HEART_RATE.name): 2},
    )
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.data_type == FIT_EXERCISE.name)
            .values(is_quarantined=True)
        )
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.data_type == FIT_HEART_RATE.name)
            .values(source_deleted_at=context.cutoff)
        )
        assert await garmin_readers.workouts(session, start, stop) == []
        assert await garmin_readers.heart_rate_samples(session, start, stop) == []
    # P09 documents FIT listing scope; the intact file and ineligible projections differ.
    assert await fit_listings(sessions, day, context) == (
        {("fit", FIT_FILE.name): 1},
        {("fit", FIT_EXERCISE.name): 0, ("fit", FIT_HEART_RATE.name): 0},
    )
    async with sessions() as session:
        assert len((await session.scalars(select(RawHealthData.id))).all()) == 4


async def check_garmin_eligibility(sessions, context):
    day = date(2026, 10, 10)
    await store_page(sessions, "steps", [daily_steps(day, steps=630)], context.cutoff)
    await store_page(sessions, "daily-summaries", [daily_summary(day, resting=51)], context.cutoff)
    async with sessions.begin() as session:
        await normalize_window(session, day, day)
    for metric, value in (("steps", 630), ("resting_bpm", 51)):
        initial = await read_surfaces(sessions, metric, day, day, context)
        assert_oracle_agreement(initial)
        assert initial.dashboard == {day: Cell(D(value), "GARMIN")}
        assert initial.plugin_evidence_count == {day: 1}
    invalid = daily_steps(day) | {"totalSteps": None}
    await store_page(sessions, "steps", [invalid], context.cutoff + timedelta(seconds=1))
    async with sessions.begin() as session:
        await normalize_window(session, day, day)
        await session.execute(
            update(RestingHeartRate)
            .where(RestingHeartRate.provider == "GARMIN")
            .values(is_quarantined=True, quarantine_reason="Synthetic exclusion")
        )
        states = (
            await session.scalars(
                select(GarminDailyProjection)
                .where(GarminDailyProjection.source_record_id == f"steps:{day}")
                .order_by(GarminDailyProjection.id)
            )
        ).all()
        before, retired = states
        assert before.normalized_key is not None and retired.normalized_key is None
        assert before.raw_record_ids != retired.raw_record_ids
        assert len((await session.scalars(select(Steps.id))).all()) == 1
        assert len((await session.scalars(select(GarminRawRecord.id))).all()) == 3
    for metric in ("steps", "resting_bpm"):
        reading = await read_surfaces(sessions, metric, day, day, context)
        assert_oracle_agreement(reading)
        assert reading.dashboard == {day: Cell(None, None)}
        assert reading.plugin_evidence_count == {day: 0}
        assert_outside_legacy_scope(reading, day)
        assert reading.inventory == {("garmin", "steps"): 1, ("garmin", "daily-summaries"): 1}
        native = "steps" if metric == "steps" else "daily-summaries"
        rows = await record_entries(
            sessions, "steps" if metric == "steps" else RESTING, day, day, context
        )
        (entry,) = rows
        assert entry["data_type"] == native and entry["projection_quarantined"] == (
            metric != "steps"
        )
        if metric == "steps":
            assert entry["payload"]["totalSteps"] is None
        else:
            assert entry["payload"]["heartRate"]["restingValue"] > 0
        assert reading.record_witnesses == (entry["evidence_id"],)
        assert reading.missing == {day: True}
        assert reading.selected_missing == {day: True}


async def check_apple_eligibility(sessions, context):
    day = date(2026, 10, 11)
    point = {"date": at(day, 9).isoformat(), "source": "Synthetic monitor"}
    original = hae_metric("resting_heart_rate", "count/min", point | {"qty": 49})
    correction = hae_metric("resting_heart_rate", "count/min", point | {"qty": 52})
    assert original.key == correction.key and original.digest != correction.digest
    await ingest_apple(sessions, original)
    before = await read_surfaces(sessions, "resting_bpm", day, day, context)
    assert_oracle_agreement(before)
    assert before.dashboard == {day: Cell(D(49), "HEALTH_KIT")}
    assert before.plugin_rows[0]["evidence"]["ids"][0].startswith("raw.apple.")
    await ingest_apple(sessions, correction)
    after = await read_surfaces(sessions, "resting_bpm", day, day, context)
    assert_oracle_agreement(after)
    assert after.dashboard == {day: Cell(D(52), "HEALTH_KIT")}
    assert after.plugin_evidence_count == {day: 1}
    assert after.plugin_digests != before.plugin_digests
    async with sessions.begin() as session:
        rows = (await session.scalars(select(AppleRawRecord))).all()
        assert {row.body_sha256 for row in rows} == {original.digest, correction.digest}
        projected = (await session.scalars(select(RestingHeartRate))).one()
        assert projected.bpm == 52
        # Both raw versions exist. The selected projection has no unambiguous raw witness.
        assert after.plugin_rows[0]["evidence"]["ids"][0].startswith(
            f"projection.apple.{RESTING}.{projected.id}."
        )
        projected.is_quarantined = True
        projected.quarantine_reason = "Synthetic exclusion"
    hidden = await read_surfaces(sessions, "resting_bpm", day, day, context)
    assert_oracle_agreement(hidden)
    assert hidden.dashboard == {day: Cell(None, None)}
    assert hidden.plugin_evidence_count == {day: 0}
    for reading in before, after, hidden:
        assert_outside_legacy_scope(reading, day)
        assert reading.inventory == {("apple", "resting_heart_rate"): 1}
    latest = next(raw for raw in rows if raw.body_sha256 == correction.digest)
    current = f"raw.apple.{latest.id}.{latest.body_sha256}"
    assert before.record_witnesses == before.plugin_rows[0]["evidence"]["ids"]
    assert after.record_witnesses == hidden.record_witnesses == (current,)
    (entry,) = await record_entries(sessions, RESTING, day, day, context)
    assert entry["projection_quarantined"] is True and entry["evidence_id"] == current
    assert hidden.missing == {day: True}
    assert hidden.selected_missing == {day: True}
    async with sessions() as session:
        assert set(await session.scalars(select(AppleRawRecord.id))) == {row.id for row in rows}


@pytest.mark.parametrize(
    "check",
    [
        pytest.param(check_google_eligibility, id="google"),
        pytest.param(check_fit_eligibility, id="fit"),
        pytest.param(check_garmin_eligibility, id="garmin"),
        pytest.param(check_apple_eligibility, id="apple"),
    ],
)
async def test_eligibility_r14(sessions, source_settings, monkeypatch, check):
    context = configure_surfaces(monkeypatch, healthos_sources="google,apple")
    assert context.cutoff == source_settings.cutoff
    await check(sessions, context)
