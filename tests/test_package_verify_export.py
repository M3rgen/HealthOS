"""Exercise the isolated verifier against actual snapshot export and independent damage."""

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
from datetime import date, timedelta
from io import BytesIO, TextIOWrapper
from itertools import product
from pathlib import Path
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import fit_factory
import pytest
from derived_records import steps, store, summary
from sqlalchemy import JSON, select
from sqlalchemy.dialects.postgresql import dialect
from support import peak_rss
from support.sqlite_database import SQLite
from test_package_export import empty_checks, response, seed_split_chunks, table_rows
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_options import WHEN, jsonl
from test_package_replay_inputs import _register_old_day, _releases, seed_projection_with_correction
from test_package_verify import rewrite, sha

from app.apple.package import PackageReader
from app.cli.package_checks import daily_checks
from app.core.config import Settings
from app.core.normalization import payload_hash
from app.core.plugin_types import ProjectionOutput
from app.garmin.exchange import GarminExchange
from app.models.apple import AppleImport
from app.models.derived import DerivedDay
from app.models.garmin import GarminApiResponse, GarminRawRecord
from app.models.garmin_files import GarminActivityFile
from app.models.health import ScalarMetric, Steps
from app.models.state import WebhookBatchItem, WebhookEvent, WebhookNotification
from app.services.archive.package import encode, export, writer
from app.services.interpretation.canonical_daily import METHOD
from app.services.interpretation.derived import BUILD_FAILED
from app.services.providers import demo_archive
from app.services.providers.apple_packages import record_package
from app.services.providers.demo_data import generate
from app.services.providers.fit_import import import_fit_bytes
from app.services.providers.plugin_sources import PluginProjectionWriter
from scripts import verify_package as verifier

DAILY = "checks/daily.jsonl"
REBUILD = "checks/rebuild-keys.jsonl"
PLUGIN_INPUT = "checks/plugin-projection-inputs.jsonl"
OWNER = "schema/plugin-owners.jsonl"
QUARANTINE = "tables/provenance/normalized_quarantine.jsonl"
FICTITIOUS_POSITION = {"latitude": 0.003456, "longitude": 0.004567}
RESTING = "daily-resting-heart-rate"


@pytest.fixture
def copied_cli(tmp_path, monkeypatch):
    # The fixture has an in-process test database. Use the production wire schema and
    # engine label. Snapshot queries, column values, readers and ZIP output are real.
    monkeypatch.setattr(SQLite, "archive_database_info", lambda *_: ("postgresql", "fixture"))
    monkeypatch.setattr(
        export,
        "describe_table",
        lambda table, category, _: encode.table_schema(table, category, dialect()),
    )
    script = tmp_path / "verify_package.py"
    shutil.copyfile(Path(verifier.__file__), script)
    return script


async def run_cli(script, path=None, digest=None, *, encoding=None):
    arguments = [] if digest is None else ["--manifest-sha256", digest]
    operands = [] if path is None else [str(path), *arguments]
    runner = []
    if encoding is not None:
        runner = [
            "-c",
            "import runpy, sys; "
            "sys.stdout.reconfigure(encoding=sys.argv[1], errors='strict'); "
            "sys.stderr.reconfigure(encoding=sys.argv[1], errors='strict'); "
            "sys.argv = sys.argv[2:]; runpy.run_path(sys.argv[0], run_name='__main__')",
            encoding,
        ]
    return await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-I", "-S", *runner, str(script), *operands],
        cwd=script.parent,
        capture_output=True,
        text=True,
        encoding=encoding,
        timeout=60,
        check=False,
    )


async def snapshot(sessions, path, options=None, checks=None):
    if checks is None:
        checks = daily_checks(Settings(_env_file=None), timezone="UTC")
    async with sessions() as session:
        with path.open("wb") as file:
            digest = await export.export_snapshot(
                session, file, options or export.ExportOptions(), checks
            )
    return digest


async def verified(script, path, digest):
    result = await run_cli(script, path, digest)
    assert result.returncode == 0, result.stderr
    assert f"Verified against the supplied manifest digest {digest[:12]}" in result.stdout
    return result.stdout


async def seed_apple(session, scratch):
    archive = scratch / "apple.zip"
    with ZipFile(archive, "w") as file:
        file.writestr("fictional/other.txt", "example")
        file.writestr("fictional/route.gpx", "example")
        file.writestr("fictional/export.xml", "<example/>")
    for identifier, cap in ((1, 10_000), (2, 1)):
        reader = PackageReader()
        reader.feed(archive.read_bytes())
        reader.close()
        session.add(
            AppleImport(
                id=identifier,
                channel="export",
                origin="upload",
                status="completed",
                started_at=WHEN,
            )
        )
        await session.flush()
        await record_package(
            session, identifier, reader.summary("zip", "fictional/export.xml", cap), {}
        )


async def seed_plugin(sessions):
    _, receipt, _ = await seed_projection_with_correction(sessions)
    await _releases(sessions)
    plugin = PluginProjectionWriter("fixture.projection")
    async with sessions.begin() as session:
        await plugin(
            session,
            plugin.binding,
            ProjectionOutput(
                "steps",
                "walk",
                receipt,
                {
                    "start_time": WHEN,
                    "end_time": WHEN + timedelta(minutes=15),
                    "value": 27,
                    "unit": "count",
                },
            ),
        )
        await plugin(
            session,
            plugin.binding,
            ProjectionOutput(
                "scalar_metrics",
                "#coordinates",
                receipt,
                {
                    "start_time": WHEN,
                    "value": 1,
                    "unit": "count",
                    "metric_type": "fixture",
                    "attributes": FICTITIOUS_POSITION,
                },
            ),
        )


async def seed_sample(sessions):
    zone = ZoneInfo("UTC")
    [sample] = generate(WHEN.date(), zone, WHEN, days=1).rows[Steps]
    key = sample["google_data_point_id"]
    async with sessions.begin() as session:
        session.add(Steps(**sample, id=demo_archive.sample_identity(key, WHEN), created_at=WHEN))


def garmin_record(identifier, content):
    return GarminRawRecord(
        id=identifier,
        key=str(identifier),
        kind="activity",
        body=content,
        body_sha256=payload_hash(content),
        first_seen_at=WHEN,
    )


async def seed_receipts(sessions, scratch, *, notification=True):
    await seed_split_chunks(sessions, (b"example-1", b"example-2"), one_stream=True)
    async with sessions.begin() as session:
        await seed_apple(session, scratch)
        for identifier, (kind, metadata_only) in enumerate(
            (("token", False), ("activity", True)), 1
        ):
            exchange = GarminExchange(
                fetched_at=WHEN,
                kind=kind,
                context_id=None,
                method="GET",
                path="/fixture",
                query="example=1",
                attempt=0,
                status_code=200,
                headers={},
                body=b"example",
                metadata_only=metadata_only,
            )
            session.add(GarminApiResponse(id=identifier, **exchange.row()))
        session.add_all(
            [
                WebhookEvent(
                    payload_hash=sha(b"historical signed representation"), raw_json={"fixture": 1}
                ),
            ]
        )

        if notification:
            session.add(
                WebhookNotification(
                    element_hash=payload_hash(None),
                    raw_json=JSON.NULL,
                    is_valid=False,
                )
            )


async def seed_daily(sessions, first):
    for offset in range(3):
        await store(
            sessions,
            RESTING,
            summary(
                RESTING,
                f"fixture-{offset}",
                day=first + timedelta(days=offset),
                beatsPerMinute=59,
            ),
        )


async def seed_caches(sessions, monkeypatch):
    async with sessions.begin() as session:
        await _register_old_day(session, WHEN.date(), monkeypatch)
        current = await session.get(DerivedDay, (WHEN.date(), "UTC", METHOD))
        current.built_revision = current.revision
        current.result = {
            "build_error": {"reason_codes": [BUILD_FAILED], "error_type": "ValueError"}
        }


@pytest.mark.parametrize("derived,omit,replay", list(product((False, True), repeat=3)))
async def test_real_export_option_combinations(
    copied_cli,
    package_sessions,
    tmp_path,
    monkeypatch,
    derived,
    omit,
    replay,
):
    path = tmp_path / "synthetic.zip"
    deep = {"reading": 1}
    for _ in range(258):
        deep = {"a": deep}
    wide = "ĝ" * 262_145
    # The producer's GPS inventory currently reads a nonexistent notification raw_body
    # column. Cover notification evidence in the GPS-on cases and the damage matrix.
    await seed_receipts(package_sessions, tmp_path, notification=not omit)
    await seed_plugin(package_sessions)
    await seed_sample(package_sessions)
    await seed_caches(package_sessions, monkeypatch)
    fit = fit_factory.activity()
    async with package_sessions.begin() as session:
        await import_fit_bytes(session, fit)
        session.add_all(
            [
                garmin_record(1, deep),
                garmin_record(2, {wide + "z": 1, wide + "a": deep}),
                garmin_record(3, FICTITIOUS_POSITION),
                ScalarMetric(
                    provider="fit",
                    google_data_point_id="fixture-lowercase",
                    data_type="garmin-fit-file",
                    start_time=WHEN,
                    is_quarantined=True,
                ),
            ]
        )
        await session.flush()
        session.add(
            GarminActivityFile(
                id=1,
                activity_id="fixture",
                raw_record_id=1,
                activity_sha256=payload_hash(deep),
                body=fit,
                sha256=sha(fit),
                size=len(fit),
                fetched_at=WHEN,
            )
        )
    checks = daily_checks(Settings(_env_file=None), timezone="UTC") if replay else empty_checks
    options = export.ExportOptions(derived=derived, omit_gps_files_and_tracks=omit)
    digest = await snapshot(package_sessions, path, options, checks)
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        assert ("replay_inputs" in manifest) is replay
        assert any(row["provider"] == "fit" for row in jsonl(archive, QUARANTINE))
        residual = manifest["residual_location"]
        assert residual is None or residual["garmin_raw_records"] == 1
        assert {r["member_list"] for r in table_rows(archive, "apple_import_packages")} == {
            "complete",
            "capped",
        }
        if replay:
            assert jsonl(archive, "checks/sample-recipe.jsonl")
            assert jsonl(archive, PLUGIN_INPUT)
    output = await verified(copied_cli, path, digest)
    assert "Garmin originals unavailable / Garmin özgün gövdeleri yok 2" in output
    assert "Webhook bodies unavailable / Webhook özgün gövdeleri yok 1" in output
    assert "Son makbuzu bulunmayan eklenti akışları 1" in output


async def test_empty_export_both_modes_and_bad_arguments(copied_cli, package_sessions, tmp_path):
    path = tmp_path / "empty.zip"
    digest = await snapshot(package_sessions, path)
    await verified(copied_cli, path, digest)
    unpinned = await run_cli(copied_cli, path)
    assert unpinned.returncode == 3
    assert "Self-consistent; no manifest digest supplied" in unpinned.stdout
    assert "does not prove the package is the one that was exported" in unpinned.stdout
    invalid = await run_cli(copied_cli, tmp_path / "--unknown")
    assert invalid.returncode == 1 and invalid.stderr.startswith("io |")
    usage = await run_cli(copied_cli)
    assert usage.returncode == 2 and "Invalid command arguments" in usage.stderr


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
async def test_real_export_strict_console(copied_cli, package_sessions, tmp_path, encoding):
    path = tmp_path / "console.zip"
    digest = await snapshot(package_sessions, path)
    for pin, status, prefix in (
        (digest, 0, "Verified against the supplied manifest digest"),
        (None, 3, "Self-consistent; no manifest digest supplied"),
        ("0" * 64, 1, "manifest_digest | Manifest SHA-256 differs"),
    ):
        result = await run_cli(copied_cli, path, pin, encoding=encoding)
        assert result.returncode == status
        if status == 1:
            assert not result.stdout and result.stderr.startswith(prefix)
        else:
            assert not result.stderr and result.stdout.startswith(prefix)
    invalid = await run_cli(copied_cli, encoding=encoding)
    assert invalid.returncode == 2 and invalid.stderr.startswith("Invalid command arguments")
    help_ = await run_cli(copied_cli, "--help", encoding=encoding)
    assert help_.returncode == 0 and "3 self-consistent" in help_.stdout
    for code, message in verifier.MESSAGES.items():
        with TextIOWrapper(BytesIO(), encoding=encoding, errors="strict") as stream:
            verifier._console(f"{code} | {message}", stream)
            stream.flush()
            assert stream.buffer.getvalue().decode(encoding).startswith(f"{code} | ")


async def test_real_export_legacy_daily_callback(copied_cli, package_sessions, tmp_path):
    async def checks(session, clock):
        return export.PreparedChecks(
            empty_checks(session, clock), {}, {}, {"scope_id": "daily", "core_daily_complete": True}
        )

    path = tmp_path / "legacy-daily.zip"
    digest = await snapshot(package_sessions, path, checks=checks)
    await verified(copied_cli, path, digest)


async def test_real_export_skipped_civil_day(copied_cli, package_sessions, tmp_path):
    path = tmp_path / "civil-day.zip"
    await seed_daily(package_sessions, date(2011, 12, 29))
    checks = daily_checks(Settings(_env_file=None), timezone="Pacific/Apia")
    digest = await snapshot(package_sessions, path, checks=checks)
    with ZipFile(path) as archive:
        _, row, _ = jsonl(archive, DAILY)
        context = json.loads(archive.read("MANIFEST.json"))["read_context"]
        assert (row["date"], row["status"], row["resting_bpm"]) == ("2011-12-30", "incomplete", 59)
        assert context["unrepresentable_days"] == [
            {"first": "2011-12-30", "last": "2011-12-30", "reason": "civil_day_unrepresentable"}
        ]
    await verified(copied_cli, path, digest)


async def test_real_export_multiple_parts(copied_cli, package_sessions, tmp_path, monkeypatch):
    monkeypatch.setattr(writer, "_LINE_BYTES", 32 * 1024)
    async with package_sessions.begin() as session:
        session.add_all(response(i + 1, b"example", when=WHEN) for i in range(300))
    path = tmp_path / "parts.zip"
    digest = await snapshot(package_sessions, path)
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        table = next(row for row in manifest["tables"] if row["name"] == "raw_api_responses")
        assert (
            table["rows"] == 300 and sum(name.endswith(".jsonl") for name in table["members"]) > 1
        )
    await verified(copied_cli, path, digest)


@pytest.mark.parametrize("derived", [True, False])
async def test_real_export_sample_keys_for_each_generated_table(
    copied_cli, package_sessions, tmp_path, derived
):
    zone = ZoneInfo("Europe/Brussels")
    generated = generate(WHEN.date(), zone, WHEN, days=7)
    async with package_sessions.begin() as session:
        for model, (sample, *_) in generated.rows.items():
            identity = demo_archive.sample_identity(sample["google_data_point_id"], WHEN)
            session.add(model(**sample, id=identity, created_at=WHEN))
    path = tmp_path / "sample-keys.zip"
    digest = await snapshot(package_sessions, path, export.ExportOptions(derived=derived))
    with ZipFile(path) as archive:
        recipes = jsonl(archive, "checks/sample-recipe.jsonl")
        assert {recipe["table"] for recipe in recipes} == verifier.SAMPLE_KINDS.keys()
    await verified(copied_cli, path, digest)


def change_line(entries, name, index, change):
    lines = entries[name].splitlines()
    if change is None:
        lines.pop(index)
    else:
        row = json.loads(lines[index])
        change(row)
        lines[index] = encode.compact_json(row)
    entries[name] = b"".join(line + b"\n" for line in lines)


def change_table(entries, manifest, table, index, change):
    record = next(row for row in manifest["tables"] if row["name"] == table)
    [part] = [name for name in record["members"] if name.endswith(".jsonl")]
    lines = entries[part].splitlines()
    before = lines[index]
    change_line(entries, part, index, change)
    # The affected rows either have no binary fields or leave their extents untouched.
    # Substitute only the edited logical contribution, leaving other rows' commitments alone.
    after = None if change is None else entries[part].splitlines()[index]
    if table == "garmin_api_responses":
        before, after = (logical_garmin(line) for line in (before, after))
    adjusted = int(record["content_digest"], 16) - int(sha(before), 16)
    if after is None:
        record["rows"] -= 1
        if not entries[part]:
            record["members"].remove(part)
            entries.pop(part)
    else:
        adjusted += int(sha(after), 16)
    record["content_digest"] = f"{adjusted % (1 << 256):064x}"


def logical_garmin(line):
    row = json.loads(line)
    token = row["body"]["$body"]
    row["body"] = {"$bytes": {key: token[key] for key in ("size", "sha256")}}
    return encode.compact_json(row)


async def seed_damage(sessions, scratch, change, monkeypatch):
    omit = change in {"fit-provider", "quarantine-provider", "raw-residual", "recipe-residual"}
    derived = change not in {
        "retained-day",
        "recipe-required",
        "recipe-type",
        "recipe-key",
        "recipe-missing",
    }
    if change == "daily-gap":
        await seed_daily(sessions, WHEN.date())
    elif change == "retained-day":
        await seed_caches(sessions, monkeypatch)
    elif change.startswith("recipe-") or change in {"release", "revision"}:
        await seed_plugin(sessions)
    elif change in {
        "apple-member",
        "apple-position",
        "webhook-retention",
        "element-hash",
        "request-hash",
    }:
        await seed_receipts(sessions, scratch)
    elif change != "fit-download-instead-of-manual":
        async with sessions.begin() as session:
            if change == "raw-residual":
                session.add(garmin_record(1, FICTITIOUS_POSITION))
            else:
                session.add(
                    ScalarMetric(
                        provider="fit",
                        google_data_point_id="fixture-lowercase",
                        data_type="garmin-fit-file",
                        start_time=WHEN,
                        is_quarantined=True,
                    )
                )
    else:
        await seed_fit_download(sessions, manual=True)
    return export.ExportOptions(derived=derived, omit_gps_files_and_tracks=omit)


async def seed_fit_download(sessions, *, manual):
    from app.models.garmin_tracks import GarminTrack

    fit = fit_factory.activity()
    async with sessions.begin() as session:
        if manual:
            await import_fit_bytes(session, fit)
        else:
            session.add(
                GarminTrack(
                    source_sha256=sha(fit),
                    method_version=1,
                    status="invalid",
                    sample_count=0,
                    samples=b"",
                    laps=b"",
                    events=b"",
                    summary={},
                )
            )
        record = garmin_record(1, {"example": 1})
        session.add(record)
        await session.flush()
        session.add(
            GarminActivityFile(
                id=1,
                activity_id="fixture",
                raw_record_id=1,
                activity_sha256=record.body_sha256,
                body=fit,
                sha256=sha(fit),
                size=len(fit),
                fetched_at=WHEN,
            )
        )


def damage(entries, manifest, change):
    if change == "daily-gap":
        change_line(entries, DAILY, 1, None)
    elif change == "quarantine-provider":
        change_line(entries, QUARANTINE, 0, lambda row: row.update(provider="FIT"))
    elif change == "fit-provider":
        change_table(entries, manifest, "scalar_metrics", 0, lambda row: row.update(provider="FIT"))
    elif change == "raw-residual":
        manifest["residual_location"].pop("garmin_raw_records")
    elif change == "recipe-residual":
        manifest["residual_location"].pop(PLUGIN_INPUT)
    elif change == "apple-member":
        change_table(entries, manifest, "apple_import_package_members", 0, None)
    elif change == "apple-position":
        change_table(
            entries, manifest, "apple_import_package_members", 0, lambda row: row.update(position=5)
        )
    elif change == "retained-day":
        change_table(entries, manifest, "derived_days", 0, None)
    elif change == "normalized-row":
        change_table(entries, manifest, "scalar_metrics", 0, None)
    elif change == "webhook-retention":
        change_table(
            entries,
            manifest,
            "webhook_events",
            0,
            lambda row: row.update(raw_json=None, **{"$sql_null": ["raw_json"]}),
        )
    elif change == "element-hash":
        change_table(
            entries, manifest, "webhook_notifications", 0, lambda row: row.update(raw_json={})
        )
    elif change == "request-hash":
        change_table(
            entries, manifest, "garmin_api_responses", 1, lambda row: row.update(query="altered=1")
        )
    elif change == "fit-download-instead-of-manual":
        table = next(row for row in manifest["tables"] if row["name"] == "raw_health_data")
        [part] = table["members"]
        index = next(
            i
            for i, line in enumerate(entries[part].splitlines())
            if json.loads(line)["data_type"] == "garmin-fit-file"
        )
        change_table(entries, manifest, "raw_health_data", index, None)
    elif change == "release":
        change_line(entries, OWNER, 0, lambda row: row.update(version="fictional-invalid-release"))
    elif change == "revision":
        manifest["application"]["plugin_revisions"][0]["revision"] = "fictional/path/revision"
    else:
        change_recipe(entries, change)


def change_recipe(entries, change):
    rows = [json.loads(line) for line in entries[PLUGIN_INPUT].splitlines()]
    kind = "scalar_metrics" if change == "recipe-key" else "steps"
    index = next(i for i, row in enumerate(rows) if row["kind"] == kind)

    def mutate(row):
        if change == "recipe-required":
            row["values"].pop("value")
        elif change == "recipe-type":
            row["values"].update(value="synthetic-not-a-number")
        elif change == "recipe-size":
            row.update(key="x" * 513)
        else:
            row["values"].update(metric_type="other")

    change_line(entries, PLUGIN_INPUT, index, None if change == "recipe-missing" else mutate)


@pytest.mark.parametrize(
    ("change", "code", "diagnostic"),
    [
        ("daily-gap", "checks", "Invalid offline check record"),
        ("fit-provider", "scope", "Inconsistent package scope"),
        ("quarantine-provider", "scope", "Inconsistent package scope"),
        ("raw-residual", "scope", "Inconsistent package scope"),
        ("recipe-residual", "scope", "Inconsistent package scope"),
        ("apple-member", "source", "Source evidence differs"),
        ("apple-position", "source", "Source evidence differs"),
        ("retained-day", "scope", "Inconsistent package scope"),
        ("normalized-row", "checks", "Invalid offline check record"),
        ("webhook-retention", "source", "Source evidence differs"),
        ("element-hash", "source", "Source evidence differs"),
        ("request-hash", "source", "Source evidence differs"),
        ("fit-download-instead-of-manual", "source", "Source evidence differs"),
        ("recipe-required", "checks", "Invalid offline check record"),
        ("recipe-type", "checks", "Invalid offline check record"),
        ("recipe-key", "checks", "Invalid offline check record"),
        ("recipe-missing", "checks", "Invalid offline check record"),
        ("recipe-size", "checks", "Invalid offline check record"),
        ("release", "checks", "Invalid offline check record"),
        ("revision", "manifest", "Invalid manifest"),
    ],
)
async def test_real_export_damage_matrix(
    copied_cli,
    package_sessions,
    tmp_path,
    monkeypatch,
    change,
    code,
    diagnostic,
):
    path = tmp_path / "changed.zip"
    options = await seed_damage(package_sessions, tmp_path, change, monkeypatch)
    digest = await snapshot(package_sessions, path, options)
    await verified(copied_cli, path, digest)
    rewrite(path, lambda entries, manifest: damage(entries, manifest, change))
    with ZipFile(path) as archive:
        altered_digest = sha(archive.read("MANIFEST.json"))
    result = await run_cli(copied_cli, path, altered_digest)
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.startswith(f"{code} | {diagnostic}"), result.stderr
    assert "fictional" not in result.stderr and "synthetic-not" not in result.stderr


async def test_download_is_sufficient_for_an_ordinary_track(copied_cli, package_sessions, tmp_path):
    await seed_fit_download(package_sessions, manual=False)
    path = tmp_path / "download.zip"
    digest = await snapshot(package_sessions, path)
    with ZipFile(path) as archive:
        assert len(table_rows(archive, "garmin_tracks")) == 1
        assert not table_rows(archive, "garmin_track_sessions")
    await verified(copied_cli, path, digest)


def oversized_auxiliary(original, damaged):
    from zipfile import ZIP_DEFLATED

    chunk = b"x" * (1024**2)
    checksum = hashlib.sha256()
    size = 0
    with (
        ZipFile(original) as baseline,
        ZipFile(damaged, "w", ZIP_DEFLATED, compresslevel=1) as modified,
    ):
        manifest = json.loads(baseline.read("MANIFEST.json"))
        for entry in baseline.infolist()[:-1]:
            if entry.filename != QUARANTINE:
                modified.writestr(
                    entry.filename, baseline.read(entry), compress_type=entry.compress_type
                )
                continue
            with modified.open(QUARANTINE, "w", force_zip64=True) as member:
                fragments = (
                    fragment
                    for index in range(126)
                    for fragment in (
                        (b"{" if index == 0 else b",") + f'"unknown-{index:03d}":"'.encode(),
                        *(chunk for _ in range(7)),
                        chunk[:-2],
                        b'"',
                    )
                )
                for fragment in fragments:
                    member.write(fragment)
                    checksum.update(fragment)
                    size += len(fragment)
                member.write(b"}\n")
                checksum.update(b"}\n")
                size += 2
        row = next(item for item in manifest["members"] if item["name"] == QUARANTINE)
        row.update(size=size, sha256=checksum.hexdigest())
        modified.writestr("MANIFEST.json", encode.compact_json(manifest))
    return size


@pytest.mark.skipif(sys.platform == "win32", reason="Peak RSS measurement uses resource")
async def test_auxiliary_rejection_has_bounded_peak_rss(copied_cli, package_sessions, tmp_path):
    baseline, damaged = (tmp_path / name for name in ("empty.zip", "malformed.zip"))
    await snapshot(package_sessions, baseline)
    size = await asyncio.to_thread(oversized_auxiliary, baseline, damaged)
    # The child's own peak (peak_rss: on Linux a child reports its parent's peak otherwise).
    code = f"""
import runpy, sys
{peak_rss.SOURCE}
module = runpy.run_path(sys.argv[1])
try:
    module['verify_package'](sys.argv[2])
except module['VerificationError'] as error:
    print(error.code)
else:
    print('ok')
print(own_peak_rss())
"""
    peaks = []
    for path, expected in ((baseline, "ok"), (damaged, "checks")):
        measured = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", "-S", "-c", code, str(copied_cli), str(path)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=90,
            check=True,
        )
        result, rss = measured.stdout.splitlines()
        assert result == expected and not measured.stderr
        peaks.append(int(rss))
    print(
        f"Malformed auxiliary row {size:,} bytes. Peak RSS {peaks[1]:,} bytes "
        f"(baseline {peaks[0]:,})."
    )
    assert peaks[1] < peaks[0] + 32 * 1024**2


async def test_corrected_legacy_recipe_uses_the_retained_version(
    copied_cli, package_sessions, tmp_path
):
    from derived_records import steps
    from sqlalchemy import select
    from test_package_options import _seed_projection

    from app.models.health import ExerciseSession
    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugin_projection import PluginProjectionOutput
    from app.models.state import RawHealthData

    await _seed_projection(package_sessions, dependent=False)
    await store(package_sessions, "steps", steps("fixture-legacy", 7, start=WHEN))
    async with package_sessions.begin() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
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
                content_hash=raw.payload_hash,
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
        target.source_timezone = "UTC"
        target.device = "Synthetic legacy device"
    await store(package_sessions, "steps", steps("fixture-legacy", 13, start=WHEN))
    path = tmp_path / "legacy.zip"
    digest = await snapshot(package_sessions, path, export.ExportOptions(derived=False))
    with ZipFile(path) as archive:
        [recipe] = jsonl(archive, PLUGIN_INPUT)
        [prior] = table_rows(archive, "raw_health_data_versions")
        assert (
            recipe["record_id"] == "legacy:fixture"
            and recipe["content_hash"] == prior["payload_hash"]
        )
    await verified(copied_cli, path, digest)


async def seed_physical_coverage(sessions):
    from app.models.coverage_projection import CoverageHour, CoverageProjectionState, CoverageSource

    source = "a" * 64
    async with sessions.begin() as session:
        session.add_all(
            [
                CoverageSource(digest=source, source={"platform": "FITBIT"}),
                CoverageProjectionState(data_type="steps", ready=True),
                CoverageHour(data_type="steps", bucket=WHEN, source_digest=source, counted=0),
            ]
        )


@pytest.mark.parametrize("derived", [True, False])
async def test_coverage_accepts_physical_only_bucket(
    copied_cli, package_sessions, tmp_path, derived
):
    await seed_physical_coverage(package_sessions)
    path = tmp_path / "coverage.zip"
    digest = await snapshot(package_sessions, path, export.ExportOptions(derived=derived))
    with ZipFile(path) as archive:
        [key] = [row for row in jsonl(archive, REBUILD) if row["table"] == "coverage_hours"]
        [proof] = [
            row
            for row in jsonl(archive, "checks/derived-digests.jsonl")
            if row["table"] == "coverage_hours"
        ]
        assert key["physical"]["source_count"] == 1 and proof["eligible_key_count"] == 0
    await verified(copied_cli, path, digest)


SIGNED_ZERO_BODY = b'[{"fixture":-0.0,"exponent":1e20}]'


async def seed_stored_webhook(sessions, *, signed_zero):
    body = SIGNED_ZERO_BODY if signed_zero else b'[{"fixture":7}]'
    batch = sha(body)
    original = json.loads(body)[0]
    normalized = {"fixture": 0.0, "exponent": 10**20} if signed_zero else original
    element = payload_hash(original)
    async with sessions.begin() as session:
        session.add_all(
            [
                WebhookEvent(
                    payload_hash=batch,
                    raw_body=body,
                    raw_json=[normalized],
                    element_count=1,
                    signature_verified_at=WHEN,
                ),
                WebhookNotification(element_hash=element, raw_json=normalized, is_valid=False),
            ]
        )
        await session.flush()
        session.add(WebhookBatchItem(batch_hash=batch, ordinal=1, element_hash=element))


# A signed batch whose second element is written with its keys out of code-point order: the
# verifier's object order, not the byte order, must decide its stored digest.
SIGNED_BATCH_BODIES = {
    "one-element": b'[{"fixture":7}]',
    "two-elements": b'[{"fixture":7},{"later":2,"earlier":1}]',
}
UNSIGNED_BATCH = "f" * 64


async def seed_signed_batch(sessions, body, *, unsigned_after):
    """A signed batch with its items; optionally an unsigned batch that sorts after it."""
    batch = sha(body)
    originals = json.loads(body)
    async with sessions.begin() as session:
        session.add(
            WebhookEvent(
                payload_hash=batch,
                raw_body=body,
                raw_json=originals,
                element_count=len(originals),
                signature_verified_at=WHEN,
            )
        )
        if unsigned_after:
            # The verifier walks batches by digest, so this one is still pending when the
            # signed batch's elements are digested.
            assert batch < UNSIGNED_BATCH
            session.add(WebhookEvent(payload_hash=UNSIGNED_BATCH, raw_json={"fixture": 1}))
        for original in originals:
            stored = dict(sorted(original.items()))
            session.add(
                WebhookNotification(
                    element_hash=payload_hash(original), raw_json=stored, is_valid=False
                )
            )
        await session.flush()
        for ordinal, original in enumerate(originals, 1):
            session.add(
                WebhookBatchItem(
                    batch_hash=batch, ordinal=ordinal, element_hash=payload_hash(original)
                )
            )
    return batch


def damage_signed_batch(entries, manifest, change):
    rows = [
        json.loads(line)
        for line in entries[_table_part(manifest, "webhook_batch_items")].splitlines()
    ]
    if change == "membership":
        change_table(entries, manifest, "webhook_batch_items", 0, None)
    elif change == "ordinal-swap":
        first, second = (
            next(i for i, row in enumerate(rows) if row["ordinal"] == ordinal) for ordinal in (1, 2)
        )
        change_table(
            entries, manifest, "webhook_batch_items", first, lambda row: row.update(ordinal=2)
        )
        change_table(
            entries, manifest, "webhook_batch_items", second, lambda row: row.update(ordinal=1)
        )
    else:
        notifications = [
            json.loads(line)
            for line in entries[_table_part(manifest, "webhook_notifications")].splitlines()
        ]
        index = next(i for i, row in enumerate(notifications) if "later" in row["raw_json"])
        change_table(
            entries,
            manifest,
            "webhook_notifications",
            index,
            lambda row: row["raw_json"].update(later=3),
        )


def _table_part(manifest, table):
    record = next(row for row in manifest["tables"] if row["name"] == table)
    [part] = [name for name in record["members"] if name.endswith(".jsonl")]
    return part


async def seed_e2_damage(sessions, scratch, change):
    if change.startswith("daily-"):
        await seed_daily(sessions, date(2011, 12, 29))
    elif change.startswith("webhook-"):
        await seed_stored_webhook(sessions, signed_zero=change == "webhook-stored-value")
    elif change == "retained-native":
        await store(sessions, "steps", steps("fixture-native", 7))
        async with sessions.begin() as session:
            row = (await session.scalars(select(Steps))).one()
            row.count = 8
    elif change == "session-manual-fit":
        await seed_fit_download(sessions, manual=True)
    elif change == "coverage-physical-digest":
        await seed_physical_coverage(sessions)
    elif change in {"ledger-row-id", "recipe-stored-value"}:
        await seed_plugin(sessions)
    elif change == "sample-date":
        await seed_sample(sessions)
    elif change == "apple-receipt-route":
        async with sessions.begin() as session:
            await seed_apple(session, scratch)
    else:
        async with sessions.begin() as session:
            session.add(
                ScalarMetric(
                    provider="GOOGLE",
                    google_data_point_id="fixture-quarantine",
                    data_type="fixture",
                    start_time=WHEN,
                    is_quarantined=True,
                    quarantine_reason="synthetic decision",
                )
            )


def damage_e2(entries, manifest, change):
    if change == "daily-complete-flag":
        manifest["read_context"]["core_daily_complete"] = True
    elif change == "daily-skipped-status":
        change_line(entries, DAILY, 1, lambda row: row.update(status="complete"))
    elif change == "session-manual-fit":
        damage(entries, manifest, "fit-download-instead-of-manual")
    elif change == "coverage-physical-digest":
        rows = [json.loads(line) for line in entries[REBUILD].splitlines()]
        index = next(i for i, row in enumerate(rows) if row["table"] == "coverage_hours")
        change_line(
            entries, REBUILD, index, lambda row: row["physical"].update(sources_sha256="b" * 64)
        )
    elif change == "recipe-stored-value":
        rows = [json.loads(line) for line in entries[PLUGIN_INPUT].splitlines()]
        index = next(i for i, row in enumerate(rows) if row["kind"] == "steps")
        change_line(entries, PLUGIN_INPUT, index, lambda row: row["values"].update(value=28))
    elif change == "sample-date":
        change_line(
            entries,
            "checks/sample-recipe.jsonl",
            0,
            lambda row: row.update(first_day="1999-01-01", last_day="1999-01-01"),
        )
    elif change == "quarantine-missing":
        change_line(entries, QUARANTINE, 0, None)
    else:
        table, mutation = {
            "webhook-membership": ("webhook_batch_items", None),
            "webhook-ordinal": ("webhook_batch_items", lambda row: row.update(ordinal=2)),
            "webhook-stored-value": (
                "webhook_notifications",
                lambda row: row["raw_json"].update(fixture=1),
            ),
            "retained-native": ("steps", None),
            "ledger-row-id": (
                "plugin_projection_outputs",
                lambda row: row.update(row_id="00000000-0000-4000-8000-000000000001"),
            ),
            "apple-receipt-route": (
                "apple_import_packages",
                lambda row: row["skipped_members"].update(route=2, other=0),
            ),
        }[change]
        change_table(entries, manifest, table, 0, mutation)


@pytest.mark.parametrize(
    ("change", "code", "derived"),
    [
        ("daily-complete-flag", "checks", True),
        ("daily-skipped-status", "checks", True),
        ("webhook-membership", "source", True),
        ("webhook-ordinal", "source", True),
        ("webhook-stored-value", "source", True),
        ("retained-native", "checks", False),
        ("session-manual-fit", "source", False),
        ("coverage-physical-digest", "checks", True),
        ("ledger-row-id", "checks", True),
        ("recipe-stored-value", "checks", True),
        ("sample-date", "checks", False),
        ("apple-receipt-route", "source", True),
        ("quarantine-missing", "checks", True),
    ],
)
async def test_real_export_e2_damage_matrix(
    copied_cli, package_sessions, tmp_path, change, code, derived
):
    path = tmp_path / "evidence.zip"
    await seed_e2_damage(package_sessions, tmp_path, change)
    zone = "Pacific/Apia" if change.startswith("daily-") else "UTC"
    checks = daily_checks(Settings(_env_file=None), timezone=zone)
    digest = await snapshot(package_sessions, path, export.ExportOptions(derived=derived), checks)
    await verified(copied_cli, path, digest)
    if change == "retained-native":
        with ZipFile(path) as archive:
            [retained] = table_rows(archive, "steps")
            assert retained["count"] == "8.000"
    rewrite(path, lambda entries, manifest: damage_e2(entries, manifest, change))
    with ZipFile(path) as archive:
        altered_digest = sha(archive.read("MANIFEST.json"))
    result = await run_cli(copied_cli, path, altered_digest, encoding="ascii")
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.startswith(f"{code} | "), result.stderr


SIGNED_BATCH_SHAPES = [
    pytest.param("one-element", True, id="batch-before-another-batch"),
    pytest.param("two-elements", False, id="two-element-batch"),
]


@pytest.mark.parametrize(("shape", "unsigned_after"), SIGNED_BATCH_SHAPES)
async def test_signed_webhook_batch_verifies_with_statements_still_open(
    copied_cli, package_sessions, tmp_path, shape, unsigned_after
):
    # Digesting an element while the batch walk or the item walk still has a row pending
    # used to end in `io`: SQLite refuses to replace a collation under an active statement.
    await seed_signed_batch(
        package_sessions, SIGNED_BATCH_BODIES[shape], unsigned_after=unsigned_after
    )
    path = tmp_path / "signed.zip"
    digest = await snapshot(package_sessions, path)
    await verified(copied_cli, path, digest)


@pytest.mark.parametrize(
    ("shape", "unsigned_after", "change"),
    [
        ("one-element", True, "membership"),
        ("two-elements", False, "ordinal-swap"),
        ("two-elements", False, "stored-value"),
    ],
)
async def test_signed_webhook_batch_damage_still_fails(
    copied_cli, package_sessions, tmp_path, shape, unsigned_after, change
):
    await seed_signed_batch(
        package_sessions, SIGNED_BATCH_BODIES[shape], unsigned_after=unsigned_after
    )
    path = tmp_path / "signed.zip"
    await snapshot(package_sessions, path)
    rewrite(path, lambda entries, manifest: damage_signed_batch(entries, manifest, change))
    with ZipFile(path) as archive:
        altered_digest = sha(archive.read("MANIFEST.json"))
    result = await run_cli(copied_cli, path, altered_digest, encoding="ascii")
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.startswith("source | "), result.stderr
