"""Portable option semantics over synthetic archive rows."""

import base64
import hashlib
import io
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID
from zipfile import ZipFile

import fit_factory
import pytest
from derived_records import steps, store
from garmin_records import activity, record_page, store_page
from sqlalchemy import select
from test_package_export import body_bytes, empty_checks, table_rows
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions

from app.api.dashboard import export as csv_export
from app.cli.package_checks import daily_checks
from app.core.config import Settings
from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE
from app.core.normalization import payload_hash
from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
from app.core.plugin_types import ProjectionOutput
from app.models.apple import AppleImport
from app.models.apple_packages import AppleImportPackage, AppleImportPackageMember
from app.models.derived import DerivedDay
from app.models.garmin import GarminRawRecord
from app.models.garmin_files import GarminActivityFile, GarminActivityFileResult
from app.models.garmin_tracks import GarminTrack
from app.models.health import HeartRate, ScalarMetric
from app.models.identity_tables import RawHealthDataIdentity
from app.models.manual import ManualMeasurement
from app.models.manual_flags import ManualMeasurementFlagEvent
from app.models.plugin_archive import PluginLegacyArchive, PluginObservation, PluginRecord
from app.models.plugin_projection import PluginProjectionOutput
from app.models.plugins import InstalledPlugin
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData, WebhookBatchItem, WebhookEvent, WebhookNotification
from app.services.archive.package import export
from app.services.archive.package.locations import _PositionScan
from app.services.archive.package.options import QUARANTINE_MEMBER
from app.services.archive.plugin_adoption import content_hash
from app.services.dashboard_views import active_readers
from app.services.dashboard_views.dashboard_profile import dashboard_profile
from app.services.providers.fit_import import import_fit_bytes
from app.services.providers.plugin_sources import PluginProjectionWriter
from app.services.readers import BoundReader, DashboardSources, PluginReaders

WHEN = datetime(2026, 9, 10, 12, tzinfo=UTC)
ROUTE = b"fixture-only geographical route marker"


async def archive_at(sessions, options, checks=empty_checks):
    sink = io.BytesIO()
    async with sessions() as session:
        await export.export_snapshot(session, sink, options, checks)
    return ZipFile(sink)


def jsonl(archive, name):
    return [json.loads(line) for line in archive.read(name).splitlines()]


async def seed_location(sessions):
    async with sessions.begin() as session:
        await import_fit_bytes(session, fit_factory.activity())
        original = await session.scalar(
            select(RawHealthData).where(RawHealthData.data_type == FIT_FILE.name)
        )
        independent = await session.scalar(
            select(RawHealthData).where(RawHealthData.data_type == FIT_EXERCISE.name)
        )
        assert original is not None and independent is not None
        session.add_all(
            [
                RawHealthDataVersion(
                    id=808,
                    raw_id=original.id,
                    data_type=original.data_type,
                    google_data_point_id=original.google_data_point_id,
                    version=1,
                    raw_json={FIT_FILE.json_key: {"body": base64.b64encode(ROUTE).decode()}},
                    payload_hash="a" * 64,
                    last_seen_at=WHEN,
                    source="fixture",
                ),
                RawHealthDataIdentity(
                    data_type=FIT_FILE.name,
                    identity_key="fixture-file-dependency",
                    raw_id=original.id,
                    google_data_point_id=original.google_data_point_id,
                ),
                RawHealthDataIdentity(
                    data_type=FIT_EXERCISE.name,
                    identity_key="fixture-independent-dependency",
                    raw_id=independent.id,
                    google_data_point_id=independent.google_data_point_id,
                ),
            ]
        )
        await seed_legacy_fit_reference(session, original.id)
        await seed_downloads(session)


async def seed_legacy_fit_reference(session, raw_id):
    session.add(InstalledPlugin(id="fixture-fit-owner", registry_identity="fixture-fit-registry"))
    await session.flush()
    session.add(
        PluginLegacyArchive(
            id="fixture-fit-legacy",
            plugin_id="fixture-fit-owner",
            legacy_table="raw_health_data",
            legacy_pk=str(raw_id),
            evidence_type="record",
            channel="fixture",
            kind=FIT_FILE.name,
            source_key="fixture-prior-fit-record",
            content_hash="a" * 64,
            canonical_record_id="fixture-canonical-fit-record",
            verified_count=1,
            verified_sha256="b" * 64,
        )
    )
    await session.flush()
    session.add(
        PluginObservation(
            id="fixture-fit-observation",
            plugin_id="fixture-fit-owner",
            legacy_record_id="fixture-fit-legacy",
            event="delivery",
        )
    )


async def seed_downloads(session):
    for identifier in (801, 802):
        session.add(
            GarminRawRecord(
                id=identifier,
                kind="activities",
                key=str(identifier),
                body={"activityId": identifier},
                body_sha256=f"{identifier:064x}",
                first_seen_at=WHEN,
            )
        )
    await session.flush()
    digest = hashlib.sha256(ROUTE).hexdigest()
    session.add(
        GarminActivityFile(
            id=801,
            activity_id="801",
            activity_sha256="b" * 64,
            raw_record_id=801,
            body=ROUTE,
            sha256=digest,
            size=len(ROUTE),
            fetched_at=WHEN,
        )
    )
    await session.flush()
    session.add_all(
        [
            GarminActivityFileResult(
                id=801,
                activity_id="801",
                activity_sha256="b" * 64,
                raw_record_id=801,
                file_id=801,
                status="downloaded",
                fetched_at=WHEN,
            ),
            GarminActivityFileResult(
                id=802,
                activity_id="802",
                activity_sha256="c" * 64,
                raw_record_id=802,
                status="not_found",
                fetched_at=WHEN,
            ),
            GarminTrack(
                source_sha256=digest,
                method_version=1,
                status="ready",
                samples=ROUTE,
                laps=b"",
                events=b"",
                summary={},
                sample_count=1,
            ),
        ]
    )


async def assert_location_option(sessions):
    await seed_location(sessions)
    async with sessions() as session:
        plan = await export.plan_export(
            session, export.ExportOptions(omit_gps_files_and_tracks=True)
        )
    with await archive_at(sessions, export.ExportOptions()) as full:
        assert base64.b64encode(ROUTE) in full.read(
            "tables/raw/raw_health_data_versions/part-0001.jsonl"
        )
        assert any(ROUTE in full.read(member) for member in full.namelist())
        assert len(table_rows(full, "garmin_activity_file_results")) == 2
        assert table_rows(full, "garmin_track_sessions")
        assert len(table_rows(full, "plugin_observations")) == 1
    with await archive_at(
        sessions, export.ExportOptions(omit_gps_files_and_tracks=True)
    ) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        exclusions = {row["name"]: row for row in manifest["excluded"]}
        for name in (
            "raw_health_data",
            "raw_health_data_versions",
            "garmin_activity_files",
            "garmin_activity_file_results",
            "garmin_track_sessions",
            "plugin_legacy_archives",
            "plugin_observations",
        ):
            assert exclusions[name]["rows"] == 1
        assert exclusions["garmin_tracks"]["rows"] == 2
        assert exclusions["raw_health_data_identity"]["rows"] >= 1
        assert set(row["name"] for row in plan.excluded) == exclusions.keys()
        assert manifest["options"] == {"derived": True, "omit_gps_files_and_tracks": True}
        assert table_rows(archive, "raw_health_data_versions") == []
        assert {row["data_type"] for row in table_rows(archive, "raw_health_data")} == {
            FIT_EXERCISE.name,
            FIT_HEART_RATE.name,
        }
        assert {row["data_type"] for row in table_rows(archive, "raw_health_data_identity")} <= {
            FIT_EXERCISE.name,
            FIT_HEART_RATE.name,
        }
        assert table_rows(archive, "heart_rate") and table_rows(archive, "exercise_sessions")
        assert table_rows(archive, "plugin_legacy_archives") == []
        assert table_rows(archive, "plugin_observations") == []
        assert [row["status"] for row in table_rows(archive, "garmin_activity_file_results")] == [
            "not_found"
        ]
        for name in archive.namelist():
            assert not name.startswith(("bodies/garmin_activity_files/", "derived/garmin_track"))
            data = archive.read(name)
            assert ROUTE not in data and base64.b64encode(ROUTE) not in data
        assert b"notes and filenames" in archive.read("README.txt")


async def test_no_location_removes_manual_and_downloaded_fit(package_sessions):
    await assert_location_option(package_sessions)


@pytest.mark.parametrize("derived", [True, False])
async def test_quarantine_survives_no_derived(package_sessions, derived):
    measurement_id = UUID(int=851)
    async with package_sessions.begin() as session:
        session.add_all(
            [
                ScalarMetric(
                    google_data_point_id="same-key",
                    data_type="fixture-a",
                    start_time=WHEN,
                    is_quarantined=False,
                    quarantine_reason="historical",
                ),
                ScalarMetric(
                    google_data_point_id="same-key",
                    data_type="fixture-b",
                    start_time=WHEN,
                    is_quarantined=True,
                    quarantine_reason=None,
                ),
                ScalarMetric(
                    google_data_point_id="no-flag",
                    data_type="fixture-a",
                    start_time=WHEN,
                ),
                ManualMeasurement(id=measurement_id, metric="weight", value=79, measured_at=WHEN),
                ManualMeasurementFlagEvent(
                    id=851, measurement_id=measurement_id, flag="test", action="mark"
                ),
            ]
        )
    async with package_sessions() as session:
        assert "weight" not in await dashboard_profile(
            session, WHEN + timedelta(days=1), DashboardSources()
        )
    checks = daily_checks(Settings(_env_file=None))
    with await archive_at(
        package_sessions, export.ExportOptions(derived=derived), checks
    ) as archive:
        rows = jsonl(archive, QUARANTINE_MEMBER)
        assert [r["data_type"] for r in rows] == ["fixture-a", "fixture-b"]
        assert [(r["is_quarantined"], r["quarantine_reason"]) for r in rows] == [
            (False, "historical"),
            (True, None),
        ]
        assert all(
            r["google_data_point_id"] == "same-key" and r["provider"] == "GOOGLE" for r in rows
        )
        [flag] = table_rows(archive, "manual_measurement_flag_events")
        assert flag["flag"] == "test" and flag["measurement_id"] == str(measurement_id)
        assert len(table_rows(archive, "manual_measurements")) == 1
        assert archive.read("checks/daily.jsonl") == b""
        assert any(name.startswith("derived/") for name in archive.namelist()) is derived
        # These normalized-only measurements remain provenance when derived snapshots are off.
        assert len(table_rows(archive, "scalar_metrics")) == 3


async def test_apple_member_names_only_in_data(package_sessions):
    name = "../fixture-places/unnamed.gpx"
    async with package_sessions.begin() as session:
        session.add(
            AppleImport(
                id=861, channel="export", origin="upload", status="completed", started_at=WHEN
            )
        )
        await session.flush()
        session.add(
            AppleImportPackage(
                id=861,
                import_id=861,
                sha256="d" * 64,
                byte_size=10,
                format="zip",
                member_list="complete",
                member_count=1,
                members_listed=1,
                skipped_members={},
                skipped_elements={},
            )
        )
        await session.flush()
        session.add(
            AppleImportPackageMember(
                id=861,
                package_id=861,
                position=0,
                name=name,
                kind="route",
                compressed_size=2,
                uncompressed_size=5,
            )
        )
    with await archive_at(
        package_sessions, export.ExportOptions(omit_gps_files_and_tracks=True)
    ) as archive:
        [row] = table_rows(archive, "apple_import_package_members")
        assert row["name"] == name
        assert all(name not in member for member in archive.namelist())
        assert name.encode() not in archive.read("MANIFEST.json")


async def test_shift_provider_never_called(package_sessions, monkeypatch):
    sentinel = "synthetic-external-work-interval"
    calls = []

    def external_dependency():
        calls.append(sentinel)
        raise AssertionError(sentinel)

    monkeypatch.setattr(active_readers, "current_readers", external_dependency)
    await store(package_sessions, "steps", steps("offline", 1, start=WHEN))
    with await archive_at(
        package_sessions, export.ExportOptions(), daily_checks(Settings(_env_file=None))
    ) as archive:
        [row] = jsonl(archive, "checks/daily.jsonl")
        assert row["steps"] == 1
        assert not calls
        assert all(sentinel.encode() not in archive.read(name) for name in archive.namelist())


async def assert_retained_garmin_positions(sessions):
    payload = activity(900, WHEN.date()) | {
        "startLatitude": 0.003456,
        "startLongitude": 0.004567,
        "routeSummary": "invented route",
        "weatherStation": "invented place",
    }
    await store_page(sessions, "activities", [payload], WHEN)
    await store_page(sessions, "activities", [activity(901, WHEN.date())], WHEN)
    options = export.ExportOptions(omit_gps_files_and_tracks=True)
    async with sessions() as session:
        plan = await export.plan_export(session, options)
    with await archive_at(sessions, options) as archive:
        records = {row["key"]: row for row in table_rows(archive, "garmin_raw_records")}
        exchanges = {row["id"]: row for row in table_rows(archive, "garmin_api_responses")}
        assert records["900"]["body"] == payload
        original = record_page("activities", [payload], WHEN).exchanges[0].body
        assert body_bytes(archive, exchanges[records["900"]["response_id"]]["body"]) == original
        manifest = json.loads(archive.read("MANIFEST.json"))
        assert (
            manifest["residual_location"]
            == plan.residual_location
            == {
                "garmin_raw_records": 1,
                "garmin_api_responses": 1,
            }
        )
        assert plan.omit_gps_help == manifest["omit_gps_help"]
        assert b"Omit GPS files and tracks" in archive.read("README.txt")


async def test_retained_garmin_positions_are_counted_and_announced(package_sessions, capsys):
    await assert_retained_garmin_positions(package_sessions)
    [line] = [line for line in capsys.readouterr().err.splitlines() if "positions" in line]
    assert line.startswith("2 exported records still contain recognised positions.")
    assert "MANIFEST.json (residual_location)" in line
    assert "invented" not in line


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (rb'[{"start\u004catitude" : -0.00125}]', True),
        (rb'{"weather":{"placeName":"fixture"}}', True),
        (rb'{"payload":{"coordinates":[[0, 0]]}}', True),
        (rb'{"latitude":null,"place":"","coordinates":[]}', False),
        (rb'{"comments":"\"startLatitude\": 0.00125"}', False),
        (rb'garbage {"longitude":0}', False),
    ],
)
def test_location_inventory_recognizes_fields_across_chunk_boundaries(body, expected):
    for boundary in range(len(body) + 1):
        scan = _PositionScan()
        assert (scan.feed(body[:boundary]) or scan.feed(body[boundary:])) is expected


async def _seed_projection(sessions, *, dependent):
    owner = "fixture.projection"
    receipt = str(UUID(int=101))
    writer = PluginProjectionWriter(owner)
    payload = {"synthetic": 1}
    async with sessions.begin() as session:
        session.add(InstalledPlugin(id=owner, registry_identity=owner))
        await session.flush()
        mapping = PluginLegacyArchive(
            id=str(UUID(int=102)),
            plugin_id=owner,
            evidence_type="payload",
            legacy_table="garmin_activity_files",
            legacy_pk="801",
            channel="fixture",
            kind="fit",
            source_key="file",
            content_hash=hashlib.sha256(ROUTE).hexdigest(),
            canonical_record_id="legacy:fixture-fit",
            verified_count=1,
            verified_sha256="b" * 64,
        )
        if dependent:
            session.add(mapping)
            await session.flush()
        session.add(
            PluginRecord(
                id=receipt,
                plugin_id=owner,
                channel="fixture",
                kind="activity",
                source_key="workout",
                content_hash=content_hash(payload),
                body=payload,
                legacy_payload_id=mapping.id if dependent else None,
                source_start_time=WHEN,
            )
        )
        await session.flush()
        await writer(
            session,
            writer.binding,
            ProjectionOutput(
                "exercise_sessions",
                "workout",
                receipt,
                {
                    "start_time": WHEN,
                    "end_time": WHEN + timedelta(hours=1),
                    "exercise_type": "walking",
                    "duration_seconds": 3600,
                    "activity_summary": {"synthetic_summary": 17},
                },
            ),
        )
    return receipt, writer.binding.provider


def _option_counts(manifest, name):
    return {
        entry["name"]: entry["rows"]
        for entry in manifest["excluded"]
        if entry.get("switch") == name and entry["rows"]
    }


async def _seed_webhook_archive(sessions):
    bodies = (
        b'[{"latitude":0.00125,"longitude":-0.00250}]',
        rb'[{"fixture":"\u0000","latitude":0.00375,"longitude":-0.00450}]',
    )
    links = set()
    async with sessions.begin() as session:
        for body, parsed in zip(bodies, (True, False), strict=True):
            batch_hash = hashlib.sha256(body).hexdigest()
            [element] = json.loads(body)
            element_hash = payload_hash(element)
            session.add_all(
                [
                    WebhookEvent(
                        payload_hash=batch_hash,
                        raw_json=[element] if parsed else None,
                        raw_body=None if parsed else body,
                        element_count=1,
                    ),
                    WebhookNotification(
                        element_hash=element_hash,
                        raw_json=element if parsed else None,
                        is_valid=parsed,
                    ),
                ]
            )
            links.add((batch_hash, 0, element_hash))
        raw_fit = {FIT_FILE.json_key: {"body": base64.b64encode(ROUTE).decode()}}
        session.add(
            RawHealthData(
                google_data_point_id="fixture-webhook-export-fit",
                data_type=FIT_FILE.name,
                raw_json=raw_fit,
                payload_hash=payload_hash(raw_fit),
                first_seen_at=WHEN,
                last_seen_at=WHEN,
            )
        )
        day_start = WHEN.replace(hour=0)
        day_stop = day_start + timedelta(days=1)
        session.add(
            DerivedDay(
                day=day_start.date(),
                timezone="UTC",
                method="fixture",
                window_start=day_start,
                window_stop=day_stop,
                civil_start=day_start,
                civil_stop=day_stop,
            )
        )
        await session.flush()
        session.add_all(
            WebhookBatchItem(batch_hash=batch, ordinal=ordinal, element_hash=element)
            for batch, ordinal, element in links
        )
    return bodies[1], links


async def assert_webhook_location_accounting(sessions, *, derived, omit):
    original_body, links = await _seed_webhook_archive(sessions)
    options = export.ExportOptions(derived=derived, omit_gps_files_and_tracks=omit)
    with await archive_at(sessions, options) as archive:
        assert archive.testzip() is None
        manifest = json.loads(archive.read("MANIFEST.json"))
        assert manifest["options"] == {"derived": derived, "omit_gps_files_and_tracks": omit}
        events = table_rows(archive, "webhook_events")
        notifications = table_rows(archive, "webhook_notifications")
        items = table_rows(archive, "webhook_batch_items")
        assert {row["payload_hash"] for row in events} == {batch for batch, _, _ in links}
        assert {body_bytes(archive, row["raw_body"]) for row in events if row["raw_body"]} == {
            original_body
        }
        assert {row["element_hash"] for row in notifications} == {key for _, _, key in links}
        assert {(row["batch_hash"], row["ordinal"], row["element_hash"]) for row in items} == links
        assert len(table_rows(archive, "raw_health_data")) == (0 if omit else 1)
        assert _option_counts(manifest, "omit_gps_files_and_tracks") == (
            {"raw_health_data": 1} if omit else {}
        )
        assert _option_counts(manifest, "derived") == ({} if derived else {"derived_days": 1})
        if omit:
            assert manifest["residual_location"] == {
                "webhook_events": 2,
                "webhook_notifications": 1,
            }
        else:
            assert manifest["residual_location"] is None


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("omit", [True, False])
async def test_webhook_rows_stay_linked_across_export_options(package_sessions, derived, omit):
    await assert_webhook_location_accounting(package_sessions, derived=derived, omit=omit)


async def _seed_canonical_fit_projection(session):
    receipt = await session.scalar(
        select(PluginLegacyArchive).where(PluginLegacyArchive.evidence_type == "record")
    )
    identifier = UUID(int=103)
    key = "fixture-canonical-pulse"
    session.add_all(
        [
            HeartRate(
                id=identifier, google_data_point_id=key, provider="FIXTURE", timestamp=WHEN, bpm=63
            ),
            PluginProjectionOutput(
                kind="heart_rate",
                normalized_key=key,
                row_id=identifier,
                plugin_id=receipt.plugin_id,
                provider="FIXTURE",
                source_code="FIXTURE",
                output_key=key,
                channel=receipt.channel,
                raw_kind=receipt.kind,
                source_key=receipt.source_key,
                record_id=receipt.canonical_record_id,
                source_record_id=receipt.canonical_record_id,
                extra_fields={},
            ),
        ]
    )
    return receipt.canonical_record_id, key


async def assert_projection_and_switch_accounting(sessions):
    await seed_location(sessions)
    receipt, provider = await _seed_projection(sessions, dependent=True)
    async with sessions.begin() as session:
        canonical, canonical_key = await _seed_canonical_fit_projection(session)
        session.add(
            ScalarMetric(
                data_type=FIT_FILE.name,
                provider="GOOGLE",
                google_data_point_id="fixture-flagged-file",
                start_time=WHEN,
                is_quarantined=False,
                quarantine_reason="fixture-decision",
            )
        )
    counts = {}
    for derived in (True, False):
        for omit in (False, True):
            options = export.ExportOptions(derived=derived, omit_gps_files_and_tracks=omit)
            async with sessions() as session:
                plan = await export.plan_export(session, options)
            with await archive_at(sessions, options) as archive:
                manifest = json.loads(archive.read("MANIFEST.json"))
                assert list(plan.excluded) == manifest["excluded"]
                counts[derived, omit] = {
                    table["name"]: table["rows"] for table in manifest["tables"]
                } | {QUARANTINE_MEMBER: len(jsonl(archive, QUARANTINE_MEMBER))}
                assert {r["id"] for r in table_rows(archive, "plugin_records")} == (
                    set() if omit else {receipt}
                )
                assert (
                    any(r["provider"] == provider for r in table_rows(archive, "exercise_sessions"))
                    is not omit
                )
                assert {FIT_EXERCISE.name, FIT_HEART_RATE.name} <= {
                    r["data_type"] for r in table_rows(archive, "raw_health_data")
                }
                assert (
                    canonical_key
                    in {r["google_data_point_id"] for r in table_rows(archive, "heart_rate")}
                ) is not omit
                if derived:
                    assert {
                        r["record_id"] for r in table_rows(archive, "plugin_projection_outputs")
                    } == (set() if omit else {receipt, canonical})
                baseline = counts[derived, False]
                current = counts[derived, omit]
                assert _option_counts(manifest, "omit_gps_files_and_tracks") == {
                    name: rows - current.get(name, 0)
                    for name, rows in baseline.items()
                    if rows != current.get(name, 0)
                }
                baseline = counts[True, False]
                after_derived = counts[derived, False]
                assert _option_counts(manifest, "derived") == {
                    name: rows - after_derived.get(name, 0)
                    for name, rows in baseline.items()
                    if rows != after_derived.get(name, 0)
                }


async def test_location_closes_plugin_references_and_accounts_for_both_switches(package_sessions):
    await assert_projection_and_switch_accounting(package_sessions)


async def test_derived_opt_out_declares_missing_plugin_replay_input(package_sessions):
    _, provider = await _seed_projection(package_sessions, dependent=False)
    with await archive_at(package_sessions, export.ExportOptions()) as full:
        [ledger] = table_rows(full, "plugin_projection_outputs")
        assert ledger["extra_fields"]["activity_summary"] == {"synthetic_summary": 17}
    with await archive_at(package_sessions, export.ExportOptions(derived=False)) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        [exercise] = table_rows(archive, "exercise_sessions")
        assert exercise["provider"] == provider
        assert not any(b"synthetic_summary" in archive.read(name) for name in archive.namelist())
        assert "incomplete recovery source" in manifest["recovery_limit"]
        assert manifest["recovery_limit"].encode() in archive.read("README.txt")


async def test_registered_plugin_reader_is_skipped_offline(package_sessions, monkeypatch):
    calls = []

    async def daily(*_args):
        calls.append(True)
        return [DailyRead({WHEN.date(): {"steps": DailyValue(41, "FIXTURE", "EXAMPLE")}})]

    binding = LegacySourceBinding("fixture.reader", "EXAMPLE", "synthetic:", "FIXTURE")
    reader = BoundReader(binding, object(), ArchiveReaders("synthetic", daily=daily))
    snapshot = active_readers.ReadSnapshot(PluginReaders((reader,)), frozenset(), object())
    monkeypatch.setattr(active_readers, "current_readers", lambda: snapshot)
    settings = Settings(_env_file=None)
    async with package_sessions() as session:
        await csv_export(1, WHEN.date(), "UTC", session, settings)
    assert calls == [True]
    calls.clear()
    with await archive_at(
        package_sessions, export.ExportOptions(), daily_checks(settings)
    ) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        [scope] = manifest["provider_scope"]["parts"]
        assert {"provider": "plugin", "reason": "unavailable_offline"} in scope["excluded"]
        assert not calls
