"""Offline v1 verification against writer output and self-consistent corruptions."""

import asyncio
import base64
import hashlib
import json
import math
import shutil
import stat
import struct
import subprocess
import sys
import warnings
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial
from io import BytesIO
from pathlib import Path
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import fit_factory
import pytest
from sqlalchemy.dialects.postgresql import dialect
from support import peak_rss

from app.apple.records import body_digest
from app.core.normalization import payload_hash
from app.db.base import Base
from app.garmin.exchange import REDACTED_BODY
from app.services.archive.package import catalog, encode, export, options, rebuild_contract, writer
from app.services.archive.plugin_adoption import content_hash
from scripts import verify_package as verifier

WHEN = datetime(2092, 1, 2, 12, 0, tzinfo=UTC)
STAMP = encode.utc_timestamp(WHEN)
OWNER_ID = "fixture.verify"
PRIVATE_VALUE = "synthetic-personal-value"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def schema(name, derived):
    return encode.table_schema(
        Base.metadata.tables[name], catalog.row_class(name, include_derived=derived), dialect()
    )


def project(name, **values):
    defaults = {
        "integer": 1,
        "boolean": False,
        "text": "fixture",
        "timestamp": WHEN,
        "date": date(2092, 1, 2),
        "uuid": UUID(int=1),
        "decimal": Decimal("1.2"),
        "float": 1.0,
        "json": encode.JsonText(b"{}"),
        "jsonb": encode.JsonText(b"{}"),
    }
    return {
        column.name: values.get(column.name, None if column.nullable else defaults.get(column.type))
        for column in schema(name, True).columns
    }


def body(data):
    async def read(offset, length):
        return data[offset : offset + length]

    return encode.ByteSource(len(data), read)


async def stream(rows):
    for row in rows:
        yield row


def projected_names(head, derived, omit):
    names = {name for name in catalog.TABLE_CATALOG if catalog.row_columns(name)}
    if head == verifier.HEADS[0]:
        names -= {"context_journal_entries", "context_journal_labels"}
    if head in verifier.HEADS[:6]:
        names.discard("package_imports")
    if head in verifier.HEADS[:9]:
        names.discard("archive_redactions")
    if not derived:
        names -= set(verifier.SCHEMAS["derived"]) - verifier.NORMALIZED
    if omit:
        names -= options.WHOLE_LOCATION_TABLES
    return names


def exclusions(names, head, derived, omit):
    omitted = [
        {"name": name, "class": spec.category, "reason": spec.reason}
        for name, spec in catalog.TABLE_CATALOG.items()
        if (
            not catalog.row_columns(name)
            and not (head in verifier.HEADS[:2] and name == "plugin_read_source_grants")
            and not (head in verifier.HEADS[:8] and name == "google_summary_discordant_days")
        )
        or spec.column_policy in {catalog.GARMIN_EXCHANGES, catalog.WEBHOOK_HISTORY}
    ]
    if not derived:
        omitted.extend(
            {
                "name": name,
                "class": "derived",
                "reason": "synthetic",
                "switch": "derived",
                "rows": len(names.get(name, [])),
            }
            for name in verifier.SCHEMAS["derived"]
        )
    if omit:
        omitted.extend(
            {
                "name": name,
                "class": catalog.TABLE_CATALOG[name].category,
                "reason": "synthetic",
                "switch": "omit_gps_files_and_tracks",
                "rows": 0,
            }
            for name in options.WHOLE_LOCATION_TABLES
            if derived or name == "garmin_activity_files"
        )
    return (*omitted, *export._EXTRA_EXCLUSIONS)


async def package(path, rows=None, *, auxiliary=None, settings=None):
    rows, auxiliary, settings = rows or {}, auxiliary or {}, settings or {}
    head = settings.get("head", verifier.HEADS[-1])
    derived, omit = settings.get("derived", True), settings.get("omit", False)
    replay = settings.get("replay", True)
    manifest = writer.ManifestMetadata(
        STAMP,
        {"began_at": STAMP, "isolation": "repeatable read, read only"},
        {"version": "fixture", "alembic_heads": [head], "plugin_revisions": []},
        {"engine": "postgresql", "server_version": "fixture"},
        {},
        {},
        {
            "as_of": STAMP,
            "timezone": "UTC",
            "scope_version": "fixture",
            "apple_selected": False,
            "include_source_deleted": False,
            "reader_ids": [],
            "methods": {},
        },
        {"derived": derived, "omit_gps_files_and_tracks": omit},
        exclusions(rows, head, derived, omit),
        export._NOT_HELD,
        settings.get("residual", {}) if omit else None,
        rebuild_contract.DISCLOSURES if replay else None,
    )
    checks = [
        writer.Auxiliary(name, stream(map(rebuild_contract.document_row, auxiliary.get(name, ()))))
        for name in (verifier.OWNER, verifier.QUARANTINE)
    ]
    if replay:
        proofs = [
            {
                "table": name,
                "comparison_version": "healthos-derived/2",
                "eligible_key_count": 0,
                "semantic_digest": "0" * 64,
            }
            for name in sorted(verifier.SCHEMAS["derived"])
            if not omit or name not in options.WHOLE_LOCATION_TABLES
        ]
        for name in sorted(verifier.REPLAY):
            supplied = auxiliary.get(name, proofs if name == verifier.DERIVED else ())
            checks.append(
                writer.Auxiliary(name, stream(map(rebuild_contract.document_row, supplied)))
            )
    with path.open("wb") as file:
        return await writer.write_package(
            file,
            writer.Package(
                manifest,
                tuple(
                    writer.TableStream(schema(name, derived), partial(stream, rows.get(name, ())))
                    for name in sorted(projected_names(head, derived, omit))
                ),
                stream(map(rebuild_contract.document_row, auxiliary.get(verifier.DAILY, ()))),
                tuple(checks),
            ),
        )


def failure(path, expected):
    with pytest.raises(verifier.VerificationError) as error:
        verifier.verify_package(path)
    assert error.value.code == expected


def rewrite(path, mutate, *, refresh=True):
    with ZipFile(path) as source:
        entries = {name: source.read(name) for name in source.namelist()}
    manifest = json.loads(entries.pop("MANIFEST.json"))
    mutate(entries, manifest)
    if refresh:
        manifest["members"] = [
            {"name": name, "sha256": sha(data), "size": len(data)} for name, data in entries.items()
        ]
    with ZipFile(path, "w", ZIP_DEFLATED) as target:
        for name, data in entries.items():
            target.writestr(name, data, compress_type=0 if name.endswith(".bin") else ZIP_DEFLATED)
        target.writestr("MANIFEST.json", encode.compact_json(manifest))


def daily(selected=False):
    proof = dict(source="fixture", provider="google", evidence_ids=[], method=None, definition=None)
    return {
        "date": "2092-01-02",
        "timezone": "UTC",
        "scope": "daily",
        "status": "missing" if selected else "empty",
        **dict.fromkeys(verifier.DAILY_METRICS),
        "steps": 0 if selected else None,
        "sources": {
            name: {"selected": proof if name == "steps" and selected else None, "alternatives": []}
            for name in verifier.DAILY_METRICS
        },
    }


@pytest.mark.parametrize("head", verifier.HEADS)
async def test_standalone_without_healthos(tmp_path, head):
    archive = tmp_path / "synthetic.zip"
    digest = await package(
        archive, auxiliary={verifier.DAILY: [daily(True)]}, settings={"head": head}
    )
    copy = tmp_path / "verify_package.py"
    shutil.copyfile(Path(verifier.__file__), copy)
    isolated = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-I", "-S", str(copy), str(archive), "--manifest-sha256", digest],
        cwd=tmp_path,
        capture_output=True,
        check=True,
        text=True,
    )
    assert digest in isolated.stdout
    assert "Daily checks / Günlük denetimler 1" in isolated.stdout
    assert not isolated.stderr
    with archive.open("rb") as file:
        assert verifier.verify_package(file, digest).comparison_version == "healthos-derived/2"
        assert not file.closed


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("missing", "manifest"),
        ("extra", "manifest"),
        ("duplicate", "zip"),
        ("changed", "member"),
        ("path", "manifest"),
        ("special", "zip"),
        ("overlap", "zip"),
        ("encrypted", "zip"),
    ],
)
async def test_missing_extra_duplicate_or_changed_member(tmp_path, change, expected):
    archive = tmp_path / "synthetic.zip"
    await package(archive)

    def update(entries, _):
        if change == "missing":
            entries.pop(verifier.DAILY)
        if change == "extra":
            entries["extra"] = b"fixture"
        if change == "changed":
            entries["README.txt"] = b"X" * len(entries["README.txt"])
        if change == "path":
            entries["../example"] = b"fixture"

    if change in {"missing", "extra", "changed", "path"}:
        rewrite(archive, update, refresh=change not in {"missing", "changed"})
    elif change == "duplicate":
        with warnings.catch_warnings(), ZipFile(archive, "a") as source:
            warnings.simplefilter("ignore", UserWarning)
            source.writestr("MANIFEST.json", source.read("MANIFEST.json"))
    elif change == "special":
        with ZipFile(archive, "a") as source:
            entry = ZipInfo("symlink")
            entry.create_system = 3
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            source.writestr(entry, "readme")
    elif change in {"overlap", "encrypted"}:
        with ZipFile(archive) as source:
            offset = source.start_dir
        data = bytearray(archive.read_bytes())
        if change == "overlap":
            second = offset + 46 + sum(struct.unpack_from("<3H", data, offset + 28))
            struct.pack_into("<I", data, second + 42, 0)
        else:
            struct.pack_into("<H", data, offset + 8, 1)
        archive.write_bytes(data)
    failure(archive, expected)


def response(identifier, data, *, request=None):
    return project(
        "raw_api_responses",
        id=identifier,
        body=body(data),
        request_body=request,
        body_size=len(data),
        body_sha256=sha(data),
    )


async def test_row_loss_and_invalid_body_extent(tmp_path, monkeypatch):
    archive = tmp_path / "synthetic.zip"
    monkeypatch.setattr(writer, "_SEGMENT_BYTES", 13)
    rows = {"raw_api_responses": [response(1, b""), response(2, b"f" * 19, request=body(b""))]}
    await package(archive, rows)
    assert verifier.verify_package(archive).totals.rows == 2

    def change(entries, _):
        path = "tables/raw/raw_api_responses/part-0001.jsonl"
        lines = entries[path].splitlines()
        value = json.loads(lines[-1])
        value["body"]["$body_parts"][0]["offset"] += 1
        entries[path] = lines[0] + b"\n" + encode.compact_json(value) + b"\n"

    rewrite(archive, change)
    failure(archive, "body")
    await package(archive, {"raw_api_responses": [response(1, b""), response(2, b"")]})
    rewrite(
        archive,
        lambda entries, _: entries.update(
            {
                "tables/raw/raw_api_responses/part-0001.jsonl": entries[
                    "tables/raw/raw_api_responses/part-0001.jsonl"
                ].splitlines()[0]
                + b"\n"
            }
        ),
    )
    failure(archive, "table_digest")


def canonical_vector(wide=False):
    return {
        "z": [1.5, True, None, {"b": 0, "a": "Ö😀"}],
        "a": "\t" + ("ü🌾" * (30_000 if wide else 1)),
    }


@pytest.mark.parametrize(
    ("name", "column", "digest_column", "expected"),
    [
        ("apple_raw_records", "body", "body_sha256", body_digest),
        ("garmin_raw_records", "body", "body_sha256", payload_hash),
        ("plugin_records", "body", "content_hash", content_hash),
        ("raw_health_data", "raw_json", "payload_hash", payload_hash),
        ("raw_health_data_versions", "raw_json", "payload_hash", payload_hash),
        ("webhook_notifications", "raw_json", "element_hash", payload_hash),
    ],
)
async def test_self_consistent_bad_source_digest(tmp_path, name, column, digest_column, expected):
    archive = tmp_path / "synthetic.zip"
    value = canonical_vector(wide=True)
    owner = {
        "plugin_id": OWNER_ID,
        "version": None,
        "archive_sha256": None,
        "manifest_sha256": None,
    }
    parent = {}
    if name == "raw_health_data_versions":
        parent = {
            "raw_health_data": [
                project(
                    "raw_health_data",
                    raw_json=encode.JsonText(b"{}"),
                    payload_hash=payload_hash({}),
                )
            ]
        }
    row = project(
        name,
        **{
            column: encode.JsonText(json.dumps(value).encode()),
            digest_column: expected(value),
            "raw_id": UUID(int=1),
            "plugin_id": OWNER_ID,
        },
    )
    await package(archive, {**parent, name: [row]}, auxiliary={verifier.OWNER: [owner]})
    assert verifier.verify_package(archive).totals.rows == 1 + len(parent)
    row[digest_column] = "f" * 64
    await package(archive, {**parent, name: [row]}, auxiliary={verifier.OWNER: [owner]})
    failure(archive, "source")


@pytest.mark.parametrize("wide", [False, True], ids=["inline", "streamed"])
@pytest.mark.parametrize(
    ("name", "column", "digest_column", "expected"),
    [
        ("apple_raw_records", "body", "body_sha256", body_digest),
        ("garmin_raw_records", "body", "body_sha256", payload_hash),
        ("plugin_records", "body", "content_hash", content_hash),
        ("raw_health_data", "raw_json", "payload_hash", payload_hash),
        ("webhook_notifications", "raw_json", "element_hash", payload_hash),
    ],
)
async def test_retained_digest_reads_the_exact_number(
    tmp_path, name, column, digest_column, expected, wide
):
    # The exported text of jsonb keeps every digit; a float decoder rounds this changed decimal
    # to the writer's double, so only the text shows the change.
    archive = tmp_path / "synthetic.zip"
    written = {"a": "ü" * (40_000 if wide else 1), "z": [1.0000000000000002, 0.0]}
    owner = {
        "plugin_id": OWNER_ID,
        "version": None,
        "archive_sha256": None,
        "manifest_sha256": None,
    }
    text = json.dumps(written, ensure_ascii=False)
    for stored, valid in ((text, True), (text.replace("0000002", "0000003"), False)):
        row = project(
            name,
            **{
                column: encode.JsonText(stored.encode()),
                digest_column: expected(written),
                "plugin_id": OWNER_ID,
            },
        )
        await package(archive, {name: [row]}, auxiliary={verifier.OWNER: [owner]})
        if valid:
            assert verifier.verify_package(archive).totals.rows == 1
        else:
            failure(archive, "source")


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("count", "table_digest"),
        ("class", "schema"),
        ("unknown", "schema"),
        ("columns", "schema"),
        ("fk", "fk"),
        ("pk", "pk"),
        ("option", "scope"),
        ("proof_version", "checks"),
        ("formats", "manifest"),
    ],
)
async def test_bad_counts_unknown_table_and_fk(tmp_path, change, expected):
    archive = tmp_path / "synthetic.zip"
    item = response(1, b"fixture")
    rows = {"raw_api_responses": [item]}
    if change == "fk":
        rows = {
            "apple_import_package_members": [project("apple_import_package_members", kind="main")]
        }
    if change == "pk":
        rows["raw_api_responses"].append(item)
    await package(archive, rows)

    def update(entries, manifest):
        if change == "count":
            next(row for row in manifest["tables"] if row["name"] == "raw_api_responses")[
                "rows"
            ] = 2
        if change in {"class", "unknown", "columns"}:
            name = "schema/tables.json"
            schema = json.loads(entries[name])
            if change == "class":
                manifest["tables"][0]["class"] = schema["tables"][0]["class"] = "raw"
            elif change == "unknown":
                manifest["tables"][0]["name"] = schema["tables"][0]["name"] = "oauth_tokens"
            else:
                schema["tables"][0]["columns"][0]["type"] = "text"
            entries[name] = encode.compact_json(schema)
        if change == "option":
            manifest["options"]["omit_gps_files_and_tracks"] = True
        if change == "proof_version":
            entries[verifier.DERIVED] = entries[verifier.DERIVED].replace(
                b"healthos-derived/2", b"healthos-derived/1"
            )
        if change == "formats":
            manifest["format_version"] = True

    if change not in {"fk", "pk"}:
        rewrite(archive, update)
    failure(archive, expected)


@pytest.mark.parametrize(
    ("stored", "written"),
    [
        pytest.param(1.0, 1.0, id="direct"),
        # jsonb's 0.0 for the writer's -0.0: verified only through the respelling retry.
        pytest.param(0.0, -0.0, id="respelled"),
    ],
)
async def test_large_compressed_input_stays_bounded(tmp_path, stored, written):
    archive = tmp_path / "synthetic.zip"
    # The child's own peak (peak_rss: on Linux a child reports its parent's peak otherwise).
    code = f"""
import runpy, sys
{peak_rss.SOURCE}
verify = runpy.run_path(sys.argv[1])['verify_package']
respelled = verify(sys.argv[2]).totals.respelled
print(own_peak_rss(), respelled)
"""
    rss = []
    for size in (5, 50):
        text = "ü" * (size * 1024**2 // 2)
        value = {"z": text, "a": [[stored, False]]}
        wire = encode.compact_json(value)
        row = project(
            "garmin_raw_records",
            body=encode.JsonText(wire),
            body_sha256=payload_hash({"z": text, "a": [[written, False]]}),
        )
        await package(archive, {"garmin_raw_records": [row]})
        assert archive.stat().st_size < 800_000
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", "-S", "-c", code, verifier.__file__, str(archive)],
            capture_output=True,
            text=True,
            check=True,
        )
        peak, respelled = map(int, result.stdout.split())
        # The respelled case really took the retry path.
        assert respelled == int(math.copysign(1.0, written) < 0)
        rss.append(peak)
    assert rss[1] - rss[0] < 16 * 1024**2, rss


async def test_external_manifest_hash(tmp_path):
    archive = tmp_path / "synthetic.zip"
    digest = await package(archive)
    assert verifier.verify_package(archive, digest).manifest_sha256 == digest
    rewrite(archive, lambda _, manifest: manifest.update(created_at=STAMP))
    assert verifier.verify_package(archive, digest).manifest_sha256 == digest
    rewrite(archive, lambda _, manifest: manifest["application"].update(version=PRIVATE_VALUE))
    with pytest.raises(verifier.VerificationError, match="SHA-256 differs"):
        verifier.verify_package(archive, digest)
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-I", verifier.__file__, str(archive), "--manifest-sha256", digest],
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 1 and not result.stdout
    assert PRIVATE_VALUE not in result.stderr and str(archive) not in result.stderr
    assert len(result.stderr) < 200


def receipts():
    owner = {
        "plugin_id": OWNER_ID,
        "version": None,
        "archive_sha256": None,
        "manifest_sha256": None,
    }
    data = b"chunk-a" + b"chunk-b"
    chunks = [
        project(
            "plugin_payload_chunks",
            stream_id=stream,
            ordinal=ordinal,
            plugin_id=OWNER_ID,
            body=body(piece),
            sha256=sha(piece),
            size_bytes=len(piece),
        )
        for stream, ordinal, piece in (
            ("together", 0, b"chunk-a"),
            ("together", 1, b"chunk-b"),
            ("open", 0, b"chunk-c"),
        )
    ]
    return owner, {
        "garmin_api_responses": [
            project(
                "garmin_api_responses",
                kind="activity",
                method="GET",
                path="/synthetic",
                request_sha256=sha(b"GET /synthetic"),
                body=body(REDACTED_BODY),
                body_sha256=sha(b"synthetic redacted"),
                body_size=18,
            ),
            project(
                "garmin_api_responses",
                id=2,
                kind="token",
                body=body(b"synthetic redacted"),
                body_sha256=sha(b"synthetic redacted"),
                body_size=18,
            ),
        ],
        "plugin_payload_chunks": chunks,
        "plugin_payloads": [
            project(
                "plugin_payloads",
                id="together",
                stream_id="together",
                plugin_id=OWNER_ID,
                body_sha256=sha(data),
                body_size=len(data),
                complete=False,
            ),
            project(
                "plugin_payloads",
                id="inline",
                plugin_id=OWNER_ID,
                body=body(b""),
                body_sha256=sha(b""),
                body_size=0,
                complete=True,
            ),
        ],
        "apple_imports": [project("apple_imports")],
        "apple_import_packages": [
            project(
                "apple_import_packages",
                sha256=sha(b"synthetic upload"),
                byte_size=16,
                format="zip",
                member_list="complete",
                member_count=1,
                members_listed=1,
                skipped_members=encode.JsonText(b'{"route":0,"ecg":0,"other":0}'),
            ),
        ],
        "apple_import_package_members": [
            project("apple_import_package_members", position=0, kind="main"),
        ],
    }


async def test_redacted_garmin_and_partial_plugin_receipts(tmp_path):
    archive = tmp_path / "synthetic.zip"
    owner, rows = receipts()
    await package(archive, rows, auxiliary={verifier.OWNER: [owner]})
    totals = verifier.verify_package(archive).totals
    assert totals.garmin_originals_unavailable == 2
    assert totals.apple_uploads_unavailable == 1
    assert totals.unfinished_plugin_streams == totals.incomplete_plugin_receipts == 1
    member = rows.pop("apple_import_package_members")
    await package(archive, rows, auxiliary={verifier.OWNER: [owner]})
    failure(archive, "source")
    rows["apple_import_package_members"] = member
    rows["plugin_payloads"][0]["body_sha256"] = sha(b"different aggregate")
    await package(archive, rows, auxiliary={verifier.OWNER: [owner]})
    failure(archive, "source")


async def test_typed_nonfinite_decimals_from_writer(tmp_path):
    archive = tmp_path / "decimal.zip"
    rows = [
        project("manual_measurements", id=UUID(int=index), value=Decimal(spelling))
        for index, spelling in enumerate(("NaN", "Infinity", "-Infinity"), start=1)
    ]
    digest = await package(archive, {"manual_measurements": rows})
    assert verifier.verify_package(archive, digest).totals.rows == 3


async def test_honest_location_and_derived_omissions_and_embedded_fit(tmp_path):
    archive = tmp_path / "synthetic.zip"
    fit = fit_factory.activity()
    document = {
        "name": "fit-fixture",
        "garminFitFile": {
            "body": base64.b64encode(fit).decode(),
            "encoding": "base64",
            "sha256": sha(fit),
        },
    }
    row = project(
        "raw_health_data",
        data_type="garmin-fit-file",
        raw_json=encode.JsonText(encode.compact_json(document)),
        payload_hash=payload_hash(document),
    )
    await package(archive, {"raw_health_data": [row]})
    assert verifier.verify_package(archive).totals.rows == 1
    document["garminFitFile"]["sha256"] = sha(b"different FIT")
    row.update(
        raw_json=encode.JsonText(encode.compact_json(document)), payload_hash=payload_hash(document)
    )
    await package(archive, {"raw_health_data": [row]})
    failure(archive, "source")
    await package(archive, settings={"derived": False, "omit": True})
    result = verifier.verify_package(archive)
    assert not result.derived and result.omit_gps_files_and_tracks
    await package(archive, {"raw_health_data": [row]}, settings={"omit": True})
    failure(archive, "scope")


_DISCORDANT = "google_summary_discordant_days"


@pytest.mark.parametrize("index", [7, -1], ids=["0062", "newest"])
async def test_discordant_days_exclusion_follows_head(tmp_path, monkeypatch, index):
    """0063 adds an operational table: its packages list the exclusion, older ones never do."""
    head = verifier.HEADS[index]
    listed = any(entry["name"] == _DISCORDANT for entry in exclusions({}, head, True, False))
    assert listed == (head >= "20261213_0063_daily_validity")
    spec = catalog.TABLE_CATALOG[_DISCORDANT]
    entry = {"name": _DISCORDANT, "class": spec.category, "reason": spec.reason}
    original = exclusions

    def toggled(names, head, derived, omit):
        rows = [row for row in original(names, head, derived, omit) if row["name"] != _DISCORDANT]
        return (*rows, *(() if listed else (entry,)))

    monkeypatch.setitem(globals(), "exclusions", toggled)
    archive = tmp_path / "toggled.zip"
    await package(archive, settings={"head": head})
    failure(archive, "scope")


def test_frozen_postgresql_schemas_match_catalogue():
    for name, spec in catalog.TABLE_CATALOG.items():
        if not catalog.row_columns(name):
            assert name in verifier.EXCLUDED_TABLES[spec.category]
            continue
        description = asdict(schema(name, True))
        del description["category"]
        assert verifier.SCHEMAS[spec.category][name] == sha(encode.compact_json(description))
    assert verifier.NORMALIZED == {
        name
        for name, spec in catalog.TABLE_CATALOG.items()
        if spec.column_policy == catalog.SOLE_MEASUREMENTS
    }
    assert verifier.LOCATION_TABLES == {
        name for name in options.location_omissions() if catalog.row_columns(name)
    } | {options.QUARANTINE_MEMBER}
    assert (
        set().union(
            *(value.keys() for value in verifier.SCHEMAS.values()),
            *verifier.EXCLUDED_TABLES.values(),
        )
        == catalog.TABLE_CATALOG.keys()
    )


async def test_zip64_directory_and_preflight_limits(tmp_path, monkeypatch):
    import zipfile

    archive = tmp_path / "synthetic.zip"
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 256)
    await package(archive)
    assert verifier.verify_package(archive).totals.rows == 0
    data = bytearray(archive.read_bytes())
    # The Zip64 record and legacy end record both declare the count.
    struct.pack_into("<2Q", data, len(data) - 98 + 24, 32_769, 32_769)
    struct.pack_into("<2H", data, len(data) - 22 + 8, 32_769, 32_769)
    archive.write_bytes(data)
    failure(archive, "limit")


async def test_unsupported_central_directory_version_is_a_zip_error(tmp_path):
    archive = tmp_path / "synthetic.zip"
    await package(archive)
    data = bytearray(archive.read_bytes())
    (directory,) = struct.unpack_from("<I", data, len(data) - 6)
    assert data[directory : directory + 4] == b"PK\x01\x02"
    struct.pack_into("<H", data, directory + 6, 100)
    archive.write_bytes(data)
    failure(archive, "zip")


async def test_regular_path_open_without_posix_nonblocking_flag(tmp_path, monkeypatch):
    archive = tmp_path / "synthetic.zip"
    digest = await package(archive)
    os_module = verifier.os

    class WithoutNonblocking:
        def __getattr__(self, name):
            if name == "O_NONBLOCK":
                raise AttributeError(name)
            return getattr(os_module, name)

    monkeypatch.setattr(verifier, "os", WithoutNonblocking())
    assert verifier.verify_package(archive, digest).manifest_digest_matched


async def test_scratch_space_and_declared_expansion(tmp_path, monkeypatch):
    archive = tmp_path / "synthetic.zip"
    await package(archive, {"raw_api_responses": [response(1, b"x" * 100_000)]})
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    assert verifier.verify_package(archive, scratch_directory=private).totals.rows == 1
    assert not list(private.iterdir())
    private.chmod(0o755)
    with pytest.raises(verifier.VerificationError, match="Private disk"):
        verifier.verify_package(archive, scratch_directory=private)
    with monkeypatch.context() as patch:
        patch.setattr(
            verifier.shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(0, 0, 50_000)
        )
        failure(archive, "space")

    rewrite(archive, lambda *_: None)
    with ZipFile(archive) as source:
        offset = source.getinfo("README.txt").header_offset
        directory = source.start_dir
        manifest = json.loads(source.read("MANIFEST.json"))
    manifest["members"][0]["size"] -= 1
    # Change both headers. The DEFLATE stream still expands beyond the claimed size.
    data = bytearray(archive.read_bytes())
    new_size = manifest["members"][0]["size"]
    struct.pack_into("<I", data, offset + 22, new_size)
    struct.pack_into("<I", data, directory + 24, new_size)
    archive.write_bytes(data)
    with archive.open("rb") as file:
        parsed = verifier.Archive(file, len(data))
        with pytest.raises(verifier.VerificationError, match="CRC"):
            parsed.document("README.txt")


@pytest.mark.parametrize("storage", [False, True])
def test_canonical_digest_runs_under_an_open_index_statement(tmp_path, storage):
    # The webhook batch walk and its item walk keep a statement stepping while an element
    # is digested. Keys are written out of code-point order, so only the object order of
    # this digest (not the byte order of the spill file) gives the expected value. The
    # padding is longer than one block, so both modes take the spill path.
    pad = "x" * (verifier.BLOCK + 1)
    raw = b'{"pad":"%s","later":2,"earlier":{"zeta":1,"alpha":[{"b":1,"a":2}]}}' % pad.encode()
    one, two = (b"1e0", b"2e0") if storage else (b"1", b"2")
    canonical = b'{"earlier":{"alpha":[{"a":%s,"b":%s}],"zeta":%s},"later":%s,"pad":"%s"}' % (
        two,
        one,
        one,
        two,
        pad.encode(),
    )
    with closing(verifier._index(tmp_path, 1 << 30)) as db:
        db.executemany(
            "INSERT INTO webhook_batches VALUES (?, 1, NULL, NULL)", [("a" * 64,), ("b" * 64,)]
        )
        pending = db.execute("SELECT digest FROM webhook_batches")
        assert next(pending) == ("a" * 64,)
        row = verifier.JsonRow(BytesIO(raw), len(raw), tmp_path)
        digest = verifier._canonical_digest(row, verifier.Span(0, len(raw)), db, storage=storage)
        assert digest == sha(canonical)
        assert next(pending) == ("b" * 64,)
        assert db.execute("SELECT count(*) FROM object_items").fetchone() == (0,)
