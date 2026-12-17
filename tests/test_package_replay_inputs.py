"""Frozen package replay shapes and projection-to-source round trips."""

import io
import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest
from derived_records import steps, store
from sqlalchemy import delete, select
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_export import table_rows
from test_package_options import ROUTE, WHEN, _seed_projection, archive_at, jsonl, seed_location

from app.cli.package_checks import daily_checks
from app.core.config import Settings
from app.core.plugin_types import ProjectionOutput
from app.models.derived import DerivedDay
from app.models.health import ExerciseSession, Steps
from app.models.heart_projection import HeartHour, HeartProjectionState
from app.models.plugin_archive import PluginLegacyArchive, PluginRecord
from app.models.plugin_projection import PluginProjectionOutput
from app.models.plugins import PluginAppliedRevision, PluginOperation, PluginVersion
from app.models.state import RawHealthData
from app.services.archive.package import export
from app.services.archive.package.rebuild_contract import (
    DERIVED_DIGESTS,
    PLUGIN_INPUTS,
    REBUILD_KEYS,
    SAMPLE_RECIPE,
    RebuildContractError,
)
from app.services.archive.plugin_adoption import content_hash
from app.services.interpretation.canonical_daily import METHOD
from app.services.interpretation.derived import BUILD_FAILED, derived_range, register_range
from app.services.providers import demo_archive
from app.services.providers.demo_data import generate
from app.services.providers.plugin_sources import PluginProjectionWriter
from app.services.readers import heart_projection

CHECKS = daily_checks(Settings(_env_file=None), timezone="Europe/Brussels")


async def _releases(sessions):
    async with sessions.begin() as session:
        for index, version in enumerate(("1.0.0", "2.0.0"), start=1):
            session.add(
                PluginVersion(
                    plugin_id="fixture.projection",
                    version=version,
                    repository="local-release-fixture",
                    tag=f"v{version}",
                    commit="f" * 40,
                    archive_sha256=f"{index:064x}",
                    manifest_sha256=f"{index + 2:064x}",
                    manifest={"entrypoint": "fixture/entry"},
                    migrations=[],
                    publisher={},
                    directory_generation=index,
                    checker_version="1",
                )
            )

        operation_id = str(UUID(int=919))
        session.add(
            PluginOperation(
                id=operation_id,
                plugin_id="fixture.projection",
                actor="fixture",
                action="install",
                idempotency_key="fixture",
                request_sha256="b" * 64,
                candidate={"path": "private/fixture"},
                before_generation=0,
                desired_generation=1,
                stage="installed",
                status="succeeded",
            )
        )
        await session.flush()
        session.add(
            PluginAppliedRevision(
                plugin_id="fixture.projection",
                revision="fixture-revision",
                parents=[],
                path="private/fixture",
                sha256="d" * 64,
                operation_id=operation_id,
            )
        )


async def seed_projection_with_correction(sessions):
    old_id, provider = await _seed_projection(sessions, dependent=False)
    new_id = str(UUID(int=999))
    body = {"synthetic": 2}
    async with sessions.begin() as session:
        session.add(
            PluginRecord(
                id=new_id,
                plugin_id="fixture.projection",
                channel="fixture",
                kind="activity",
                source_key="workout",
                content_hash=content_hash(body),
                body=body,
                source_start_time=WHEN,
                received_at=WHEN.replace(year=2099),
            )
        )
    return old_id, new_id, provider


async def test_freeze_replay_input_shapes_for_v1(package_sessions):
    receipt, _, provider = await seed_projection_with_correction(package_sessions)
    await _releases(package_sessions)
    with await archive_at(package_sessions, export.ExportOptions(), CHECKS) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        context = manifest["read_context"]
        assert context["timezone"] == "Europe/Brussels"
        assert context["as_of"].replace("Z", "+00:00") == manifest["snapshot"]["began_at"]
        assert isinstance(context["scope_version"], str)
        assert type(context["include_source_deleted"]) is type(context["apple_selected"]) is bool
        assert all(isinstance(value, str) for value in context["reader_ids"])
        assert context["methods"] == {
            "daily": "dashboard_selected_days/2",
            "status": "dashboard_day_status/1",
        }
        assert set(manifest["replay_inputs"]) == {
            PLUGIN_INPUTS,
            SAMPLE_RECIPE,
            REBUILD_KEYS,
            DERIVED_DIGESTS,
        }
        assert set(manifest["replay_inputs"]).issubset(archive.namelist())
        assert manifest["application"]["plugin_revisions"] == [
            {"plugin_id": "fixture.projection", "revision": "fixture-revision", "sha256": "d" * 64}
        ]
        assert jsonl(archive, "schema/plugin-owners.jsonl") == [
            {
                "plugin_id": "fixture.projection",
                "version": version,
                "archive_sha256": f"{index:064x}",
                "manifest_sha256": f"{index + 2:064x}",
            }
            for index, version in enumerate(("1.0.0", "2.0.0"), start=1)
        ]
        [recipe] = jsonl(archive, PLUGIN_INPUTS)
        assert recipe == {
            "plugin_id": "fixture.projection",
            "provider": provider,
            "source_code": "fixture.projection",
            "normalized_key": "plugin:fixture.projection:workout",
            "record_id": receipt,
            "kind": "exercise_sessions",
            "key": "workout",
            "channel": "fixture",
            "raw_kind": "activity",
            "source_key": "workout",
            "content_hash": content_hash({"synthetic": 1}),
            "values": {
                "start_time": WHEN.isoformat(timespec="microseconds"),
                "end_time": (WHEN + timedelta(hours=1)).isoformat(timespec="microseconds"),
                "exercise_type": "walking",
                "duration_seconds": 3600,
                "activity_summary": {"synthetic_summary": 17},
            },
        }
        assert b"fixture/entry" not in archive.read("schema/plugin-owners.jsonl")


async def test_core_normalized_values_never_leak_into_rebuild_keys(package_sessions):
    await store(package_sessions, "steps", steps("fixture-step", 12457893, start=WHEN))
    with await archive_at(package_sessions, export.ExportOptions(derived=False), CHECKS) as archive:
        [row] = [row for row in jsonl(archive, REBUILD_KEYS) if row["table"] == "steps"]
        assert set(row) == {"table", "key", "method", "source_readiness"}
        assert set(row["key"]) == {"provider", "google_data_point_id"}
        assert row["source_readiness"] == "recorded"
        assert b"12457893" not in archive.read(REBUILD_KEYS)
        assert archive.read(PLUGIN_INPUTS) == b""
        assert table_rows(archive, "steps") == []
        [proof] = [row for row in jsonl(archive, DERIVED_DIGESTS) if row["table"] == "steps"]
        assert set(proof) == {
            "table",
            "comparison_version",
            "eligible_key_count",
            "semantic_digest",
        }
        assert proof["eligible_key_count"] == 1
        assert proof["comparison_version"] == "healthos-derived/2"
        assert len(proof["semantic_digest"]) == 64


async def test_no_derived_preserves_only_required_plugin_inputs(package_sessions):
    old_id, new_id, _ = await seed_projection_with_correction(package_sessions)
    options = export.ExportOptions(derived=False)
    async with package_sessions() as session:
        plan = await export.plan_export(session, options, CHECKS)
    with (
        await archive_at(package_sessions, export.ExportOptions(), CHECKS) as full,
        await archive_at(package_sessions, options, CHECKS) as slim,
    ):
        for name in (PLUGIN_INPUTS, SAMPLE_RECIPE, REBUILD_KEYS, DERIVED_DIGESTS):
            assert slim.read(name) == full.read(name)
        assert {row["id"] for row in table_rows(slim, "plugin_records")} == {old_id, new_id}
        assert table_rows(slim, "exercise_sessions") == []
        assert not any(name.startswith("derived/") for name in slim.namelist())
        assert json.loads(slim.read("MANIFEST.json"))["excluded"] == list(plan.excluded)
        assert b"Plugin inputs can contain personal" in slim.read("README.txt")


async def test_location_omission_closes_replay_receipt_and_output(package_sessions):
    await seed_location(package_sessions)
    receipt, provider = await _seed_projection(package_sessions, dependent=True)
    options = export.ExportOptions(derived=False, omit_gps_files_and_tracks=True)
    with await archive_at(package_sessions, options, CHECKS) as archive:
        assert archive.read(PLUGIN_INPUTS) == b""
        assert not table_rows(archive, "plugin_records")
        assert not table_rows(archive, "plugin_legacy_archives")
        assert not any(
            row["key"].get("provider") == provider for row in jsonl(archive, REBUILD_KEYS)
        )
        for name in archive.namelist():
            assert ROUTE not in archive.read(name)
            assert receipt.encode() not in archive.read(name)


async def test_sample_and_legacy_evidence_have_replay_inputs(package_sessions):
    await store(package_sessions, "steps", steps("fixture-legacy", 7, start=WHEN))
    zone = ZoneInfo("Europe/Brussels")
    [partial] = generate(WHEN.date(), zone, WHEN, days=1).rows[Steps]
    async with package_sessions.begin() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
        await _seed_legacy_reference(session, raw)
        session.add(Steps(**partial))
    with await archive_at(package_sessions, export.ExportOptions(derived=False), CHECKS) as archive:
        assert jsonl(archive, SAMPLE_RECIPE) == []
        [mapping] = table_rows(archive, "plugin_legacy_archives")
        [raw_row] = table_rows(archive, "raw_health_data")
        assert mapping["legacy_pk"] == raw_row["id"]
        assert mapping["content_hash"] == raw_row["payload_hash"]
        [sample] = table_rows(archive, "steps")
        assert sample["google_data_point_id"] == partial["google_data_point_id"]
        assert Decimal(sample["count"]) == partial["count"]
        [limitation] = json.loads(archive.read("MANIFEST.json"))["replay_limitations"]
        assert limitation["table"] == "steps"
        assert limitation["rows"] == 1
        assert limitation["reason"] == "sample_clock_unavailable"
    async with package_sessions.begin() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
        await _seed_legacy_reference(session, raw, relation="unregistered_fixture")
    sink = io.BytesIO()
    async with package_sessions() as session:
        with pytest.raises(RebuildContractError, match="plugin_legacy_evidence") as error:
            await export.export_snapshot(session, sink, export.ExportOptions(), CHECKS)
    assert "unregistered_fixture" not in str(error.value)
    assert sink.getvalue() == b""


@pytest.mark.parametrize("plan", [False, True], ids=["export", "plan"])
async def test_legacy_mapping_to_a_body_that_does_not_give_its_digest_stops_export(
    package_sessions, plan
):
    """A registered parent whose stored hash equals the mapping's digest
    while its stored body gives another one (13 steps stored under the 7-step digest, no
    version holding the 7-step body) is not the mapped evidence. The control with the real
    body is ``test_sample_and_legacy_evidence_have_replay_inputs``."""
    from app.core.normalization import payload_hash

    seven = steps("fixture-forged", 7, start=WHEN)
    async with package_sessions.begin() as session:
        forged = RawHealthData(
            id=UUID(int=0x7E5),
            google_data_point_id=seven["name"],
            data_type="steps",
            raw_json=steps("fixture-forged", 13, start=WHEN),
            payload_hash=payload_hash(seven),
            first_seen_at=WHEN,
            last_seen_at=WHEN,
        )
        session.add(forged)
        await session.flush()
        await _seed_legacy_reference(session, forged)
    sink = io.BytesIO()
    async with package_sessions() as session:
        with pytest.raises(RebuildContractError, match="plugin_legacy_evidence") as error:
            if plan:
                await export.plan_export(session, export.ExportOptions(), CHECKS)
            else:
                await export.export_snapshot(session, sink, export.ExportOptions(), CHECKS)
    assert str(forged.id) not in str(error.value) and forged.payload_hash not in str(error.value)
    with ZipFile(sink) if sink.getvalue() else nullcontext() as archive:
        assert archive is None or "MANIFEST.json" not in archive.namelist()


async def _seed_legacy_reference(session, raw, relation="raw_health_data"):
    from app.models.plugins import InstalledPlugin

    session.add(InstalledPlugin(id=relation, registry_identity=relation))
    await session.flush()
    session.add(
        PluginLegacyArchive(
            id=relation,
            plugin_id=relation,
            evidence_type="record",
            legacy_table=relation,
            legacy_pk=str(raw.id),
            channel="fixture",
            kind=raw.data_type,
            source_key=raw.google_data_point_id,
            content_hash=raw.payload_hash,
            canonical_record_id=f"legacy:{relation}",
            verified_count=1,
            verified_sha256="b" * 64,
        )
    )


@pytest.mark.parametrize("derived", [True, False])
async def test_unrepresentable_projection_retains_rows(package_sessions, monkeypatch, derived):
    from app.services.providers import package_replay_inputs

    await seed_projection_with_correction(package_sessions)
    convert = package_replay_inputs.projected_fields

    def wrong_value(output, receipt):
        fields, extra = convert(output, receipt)
        return fields | {"duration_seconds": 1}, extra

    monkeypatch.setattr(package_replay_inputs, "projected_fields", wrong_value)
    options = export.ExportOptions(derived=derived)
    async with package_sessions() as session:
        plan = await export.plan_export(session, options, CHECKS)
    with await archive_at(package_sessions, options, CHECKS) as archive:
        assert jsonl(archive, PLUGIN_INPUTS) == []
        [row] = table_rows(archive, "exercise_sessions")
        [ledger] = table_rows(archive, "plugin_projection_outputs")
        assert row["duration_seconds"] == "3600.000"
        assert ledger["row_id"] == row["id"]
        limitations = json.loads(archive.read("MANIFEST.json"))["replay_limitations"]
        assert limitations == list(plan.replay_limitations)
        assert [(item["table"], item["rows"], item["reason"]) for item in limitations] == [
            ("exercise_sessions", 1, "plugin_projection_roundtrip"),
            ("plugin_projection_outputs", 1, "plugin_projection_roundtrip"),
        ]


async def test_partial_day_replays_the_complete_daily_check(package_sessions, monkeypatch):
    zone = ZoneInfo("Europe/Brussels")
    clock = WHEN.replace(microsecond=918273)

    def one_day(day, zone, now):
        result = generate(day, zone, now, days=1)
        return type(result)({Steps: result.rows[Steps]})

    monkeypatch.setattr(demo_archive, "generate", one_day)
    async with package_sessions.begin() as session:
        await demo_archive.load_sample(session, zone, clock)
    options = export.ExportOptions(derived=False)
    with await archive_at(package_sessions, options, CHECKS) as source:
        [recipe] = jsonl(source, SAMPLE_RECIPE)
        [daily] = jsonl(source, "checks/daily.jsonl")
        assert daily["sources"]["steps"]["selected"]["evidence_ids"]
        assert table_rows(source, "steps") == []
        assert recipe["as_of"] == clock.isoformat(timespec="microseconds")
        original_daily = source.read("checks/daily.jsonl")
        original_proof = source.read(DERIVED_DIGESTS)
    [restored] = generate(
        clock.date(),
        ZoneInfo(recipe["timezone"]),
        datetime.fromisoformat(recipe["as_of"]),
        days=1,
        seed=recipe["seed"],
    ).rows[Steps]
    assert recipe["key"]["google_data_point_id"] == restored["google_data_point_id"]
    async with package_sessions.begin() as session:
        await session.execute(delete(Steps))
        session.add(Steps(**restored, id=UUID(recipe["row_id"]), created_at=clock))
    with await archive_at(package_sessions, options, CHECKS) as target:
        assert target.read("checks/daily.jsonl") == original_daily
        assert target.read(DERIVED_DIGESTS) == original_proof


@pytest.mark.parametrize("derived", [True, False])
async def test_hrv_shapes_roundtrip_through_plugin_writer(package_sessions, derived):
    receipt, _ = await _seed_projection(package_sessions, dependent=False)
    writer = PluginProjectionWriter("fixture.projection")
    measurements = {
        "rmssd": {"value": 31, "unit": "ms"},
        "sdnn": {"metrics": {"sdnn_ms": 42}},
        "combined": {"value": 31, "unit": "ms", "metrics": {"sdnn_ms": 42}},
    }
    async with package_sessions.begin() as session:
        for key, values in measurements.items():
            output = ProjectionOutput(
                "heart_rate_variability", key, receipt, {"start_time": WHEN, **values}
            )
            await writer(session, writer.binding, output)
    with await archive_at(package_sessions, export.ExportOptions(derived=derived), CHECKS) as a:
        found = {
            recipe["key"]: recipe["values"]
            for recipe in jsonl(a, PLUGIN_INPUTS)
            if recipe["kind"] == "heart_rate_variability"
        }
        assert found == {
            key: {"start_time": WHEN.isoformat(timespec="microseconds"), **values}
            for key, values in measurements.items()
        }


async def test_plugin_recipe_rebuilds_canonical_proof(package_sessions):
    receipt, _ = await _seed_projection(package_sessions, dependent=False)
    writer = PluginProjectionWriter("fixture.projection")
    async with package_sessions.begin() as session:
        output = ProjectionOutput(
            "exercise_sessions",
            "workout",
            receipt,
            {
                "start_time": WHEN,
                "end_time": WHEN + timedelta(minutes=11),
                "exercise_type": "walking",
                "activity_summary": {"z": 1, "a": [2, "é"]},
            },
        )
        await writer(session, writer.binding, output)
    options = export.ExportOptions(derived=False)
    with await archive_at(package_sessions, options, CHECKS) as source:
        [recipe] = jsonl(source, PLUGIN_INPUTS)
        original_proof = source.read(DERIVED_DIGESTS)
        original_recipe = source.read(PLUGIN_INPUTS)
        values = recipe["values"]
        for key in ("start_time", "end_time"):
            values[key] = datetime.fromisoformat(values[key])
    async with package_sessions.begin() as session:
        await session.execute(delete(PluginProjectionOutput))
        await session.execute(delete(ExerciseSession))
        await writer(
            session,
            writer.binding,
            ProjectionOutput("exercise_sessions", "workout", receipt, values),
        )
    with await archive_at(package_sessions, options, CHECKS) as rebuilt:
        assert rebuilt.read(DERIVED_DIGESTS) == original_proof
        assert rebuilt.read(PLUGIN_INPUTS) == original_recipe


@pytest.mark.parametrize("corrected", [False, True])
async def test_legacy_projection_receipt_resolves_retained_version(package_sessions, corrected):
    await _seed_projection(package_sessions, dependent=False)
    await store(package_sessions, "steps", steps("fixture-legacy", 7, start=WHEN))
    async with package_sessions.begin() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
        digest = raw.payload_hash
        session.add(
            PluginLegacyArchive(
                id="fixture-legacy",
                plugin_id="fixture.projection",
                evidence_type="record",
                legacy_table="raw_health_data",
                legacy_pk=str(raw.id),
                channel="fixture",
                kind="activity",
                source_key="workout",
                content_hash=digest,
                canonical_record_id="legacy:fixture",
                verified_count=1,
                verified_sha256="b" * 64,
            )
        )
        ledger = (await session.scalars(select(PluginProjectionOutput))).one()
        ledger.record_id = "legacy:fixture"
        ledger.source_record_id = "retained-fixture-label"
        target = (await session.scalars(select(ExerciseSession))).one()
        target.source_record_id = ledger.source_record_id
        target.source_timezone = "Europe/Brussels"
        target.device = "Synthetic legacy device"
    if corrected:
        await store(package_sessions, "steps", steps("fixture-legacy", 13, start=WHEN))
    for derived in (False, True):
        options = export.ExportOptions(derived=derived)
        with await archive_at(package_sessions, options, CHECKS) as archive:
            [recipe] = jsonl(archive, PLUGIN_INPUTS)
            assert recipe["record_id"] == "legacy:fixture"
            assert recipe["content_hash"] == digest
            assert recipe["legacy_labels"] == {
                "source_record_id": "retained-fixture-label",
                "source_timezone": "Europe/Brussels",
                "device": "Synthetic legacy device",
            }
            if corrected:
                [prior] = table_rows(archive, "raw_health_data_versions")
                assert prior["payload_hash"] == digest
                assert table_rows(archive, "raw_health_data")[0]["payload_hash"] != digest


async def _register_old_day(session, day, monkeypatch):
    from app.services.interpretation import derived

    previous = "source-daily/8"
    with monkeypatch.context() as old_reader:
        old_reader.setattr(derived, "METHOD", previous)
        await register_range(session, day, day, "UTC")
    row = await session.get(DerivedDay, (day, "UTC", previous))
    row.built_revision = row.revision
    row.result = {"method_version": row.method, "streams": []}
    await session.flush()
    await register_range(session, day, day, "UTC")


async def test_historical_and_failed_days_are_preserved(package_sessions, monkeypatch):
    day = WHEN.date()
    async with package_sessions.begin() as session:
        await _register_old_day(session, day, monkeypatch)
        current = await session.get(DerivedDay, (day, "UTC", METHOD))
        current.built_revision = current.revision
        current.result = {
            "build_error": {"reason_codes": [BUILD_FAILED], "error_type": "ValueError"}
        }
    async with package_sessions() as session:
        [actual] = (await derived_range(session, day, day, "UTC"))["days"]
        assert (actual["state"], actual["result"], actual["reason_codes"]) == (
            "error",
            None,
            [BUILD_FAILED],
        )
    options = export.ExportOptions(derived=False)
    with (
        await archive_at(package_sessions, options, CHECKS) as failed,
        await archive_at(package_sessions, export.ExportOptions(), CHECKS) as full,
    ):
        assert table_rows(failed, "derived_days") == table_rows(full, "derived_days")
        keys = [row for row in jsonl(failed, REBUILD_KEYS) if row["table"] == "derived_days"]
        assert {row["method"]: row["source_readiness"] for row in keys} == {
            "source-daily/8": "retained",
            METHOD: "error",
        }
        counts = json.loads(failed.read("MANIFEST.json"))["replay_limitations"]
        assert {item["reason"]: item["rows"] for item in counts} == {
            "derived_day_method": 1,
            "derived_day_error": 1,
        }
        failed_keys = failed.read(REBUILD_KEYS)
        failed_proof = failed.read(DERIVED_DIGESTS)
    async with package_sessions.begin() as session:
        current = await session.get(DerivedDay, (day, "UTC", METHOD))
        current.built_revision -= 1
        current.result = None
    with await archive_at(package_sessions, options, CHECKS) as pending:
        [old] = table_rows(pending, "derived_days")
        assert old["method"] == "source-daily/8"
        assert pending.read(REBUILD_KEYS) != failed_keys
        assert pending.read(DERIVED_DIGESTS) != failed_proof


async def test_heart_proof_ignores_identity_map(package_sessions):
    from test_heart_corrections import heart

    async with package_sessions.begin() as session:
        session.add(HeartProjectionState(id=1, ready=True))
        session.add(
            HeartHour(
                bucket=WHEN,
                revision=1,
                built_revision=1,
                method=heart_projection.METHOD,
                samples=[],
                digest=heart_projection.digest([]),
            )
        )
    options = export.ExportOptions(derived=False)
    async with package_sessions() as warmed:
        packet = await warmed.get(HeartHour, WHEN)
        await warmed.commit()
        await store(package_sessions, "heart-rate", heart("fixture-pulse", WHEN, beatsPerMinute=73))
        async with package_sessions.begin() as changed:
            (await changed.get(HeartHour, WHEN)).revision = 2
        sink = io.BytesIO()
        assert packet.revision == 1
        await export.export_snapshot(warmed, sink, options, CHECKS)
    with ZipFile(sink) as reused, await archive_at(package_sessions, options, CHECKS) as fresh:
        [key] = [row for row in jsonl(reused, REBUILD_KEYS) if row["table"] == "google_heart_hours"]
        assert key["source_readiness"] == "stale"
        assert reused.read(REBUILD_KEYS) == fresh.read(REBUILD_KEYS)
        assert reused.read(DERIVED_DIGESTS) == fresh.read(DERIVED_DIGESTS)


@pytest.mark.parametrize("observations", [1_000, 10_000])
async def test_ready_day_proof_streams_observations(package_sessions, observations):
    import gc
    import resource
    import sys
    import tracemalloc

    from app.services.archive.package.rebuild_contract import RebuildProofs

    day = WHEN.date()
    async with package_sessions.begin() as session:
        await register_range(session, day, day, "UTC")
        stored = await session.get(DerivedDay, (day, "UTC", METHOD))
        stored.built_revision = stored.revision
        stored.result = {
            "streams": [
                {
                    "metric": "steps",
                    "observations": [
                        {"record": f"example-{index:08d}", "value": index % 9}
                        for index in range(observations)
                    ],
                }
            ]
        }
    del stored
    async with package_sessions() as session:
        async with export._snapshot_read(session, export.ExportOptions()) as read:
            prepared = await CHECKS(session, read.snapshot)
            proofs = RebuildProofs(session, prepared.replay)
            gc.collect()
            tracemalloc.start()
            try:
                async for _ in export._rebuild_keys(read, proofs):
                    pass
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
    max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "linux":
        max_rss *= 1024  # Darwin reports bytes; Linux reports KiB.
    print(
        f"D2 ready day: {observations} observations, traced peak {peak:,} bytes, "
        f"process max RSS {max_rss:,} bytes"
    )
    assert proofs.totals["derived_days"][0] == 1
    assert peak < 2 * 1024**2


async def test_semantic_json_v1_vectors_and_chunk_boundaries():
    from app.services.archive.package.encode import ByteSource, JsonText
    from app.services.archive.package.semantic_json import json_digest

    data = b'{"b":[-0,1.00,null,true,false],"a":"\\u00e9"}'

    async def read(offset, length):
        return data[offset : offset + length]

    class Blocks(ByteSource):
        async def chunks(self, **_kwargs):
            async for block in super().chunks(block_bytes=3):
                yield block

    expected = await json_digest(JsonText(data))
    assert await json_digest(Blocks(len(data), read)) == expected
    assert (
        await json_digest(JsonText('{"a":"é","b":[0.0,1e0,null,true,false]}'.encode())) == expected
    )
    assert await json_digest(JsonText(b'{"a":"\\u00e9","b":[1,0,null,true,false]}')) != expected
    assert await json_digest(JsonText(b'{"b":[0,1,null,1,false],"a":"\\u00e9"}')) != expected
    assert expected == "8414890487e97ea55d6b3067d801afc57e2fb1cf6b0aef608b54c140fd75e7e3"


async def test_dirty_coverage_proof_reads_all_effective_sources(package_sessions, monkeypatch):
    from dataclasses import replace

    from sqlalchemy import literal, select

    from app.cli import package_checks
    from app.models.coverage_projection import (
        CoverageDirty,
        CoverageHour,
        CoverageProjectionState,
        CoverageSource,
    )

    old, new = "a" * 64, "b" * 64
    old_source, new_source = {"platform": "FITBIT"}, {"platform": "GARMIN"}
    counts = 1

    def cells(data_type, ranges):
        assert (data_type, ranges) == ("steps", [(WHEN, WHEN + timedelta(hours=1))])
        return select(
            literal(new).label("digest"),
            literal(json.dumps(new_source)).label("source"),
            literal(WHEN).label("first_counted"),
            literal(counts).label("counted"),
            literal(0).label("quarantined"),
            literal(0).label("source_deleted"),
            literal(0).label("superseded"),
        )

    monkeypatch.setattr(
        package_checks,
        "CACHE_READERS",
        replace(package_checks.CACHE_READERS, coverage_contents=cells),
    )
    async with package_sessions.begin() as session:
        session.add_all(
            [
                CoverageSource(digest=old, source=old_source),
                CoverageProjectionState(data_type="steps", ready=True),
                CoverageHour(
                    data_type="steps",
                    bucket=WHEN,
                    source_digest=old,
                    counted=3,
                    first_counted=WHEN,
                ),
                CoverageDirty(xact=1, data_type="steps", bucket=WHEN),
            ]
        )

    async def coverage():
        with await archive_at(package_sessions, export.ExportOptions(), CHECKS) as archive:
            [key] = [
                row for row in jsonl(archive, REBUILD_KEYS) if row["table"] == "coverage_hours"
            ]
            return key, archive.read(DERIVED_DIGESTS).splitlines()

    stale, one = await coverage()
    assert stale["source_readiness"] == "stale"
    assert stale["physical"]["source_count"] == 1
    counts += 1
    _, two = await coverage()
    assert one != two
    async with package_sessions.begin() as session:
        await session.execute(delete(CoverageDirty))
        cell = await session.get(CoverageHour, ("steps", WHEN, old))
        cell.counted, cell.first_counted = 0, None
        session.add_all(
            [
                CoverageSource(digest=new, source=new_source),
                CoverageHour(
                    data_type="steps",
                    bucket=WHEN,
                    source_digest=new,
                    counted=2,
                    first_counted=WHEN,
                ),
            ]
        )
    ready, rebuilt = await coverage()

    def hour(rows):
        return next(row for row in rows if json.loads(row)["table"] == "coverage_hours")

    assert ready["source_readiness"] == "ready"
    assert ready["physical"]["source_count"] == 2
    assert hour(rebuilt) == hour(two)


async def test_dangling_projection_still_withholds_manifest(package_sessions):
    await _seed_projection(package_sessions, dependent=False)
    async with package_sessions.begin() as session:
        await session.execute(delete(ExerciseSession))
    for derived in (False, True):
        sink = io.BytesIO()
        async with package_sessions() as session:
            with pytest.raises(RebuildContractError, match="plugin_projection_target"):
                await export.export_snapshot(
                    session, sink, export.ExportOptions(derived=derived), CHECKS
                )
        with ZipFile(sink) as archive:
            assert "MANIFEST.json" not in archive.namelist()
