"""Generate v1 archives on demand, including pipe, part and memory boundaries."""

import hashlib
import io
import json
import resource
import struct
import subprocess
import sys
import tracemalloc
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.dialects import postgresql

from app.core.fit import FIT_HEART_RATE
from app.core.providers import GARMIN, GOOGLE
from app.core.timeutil import as_utc
from app.db.base import Base
from app.google_health.client import Page
from app.google_health.data_types import REGISTRY
from app.services.archive.package import catalog, encode, writer
from app.services.archive.package.catalog import TableClass
from app.services.archive.storage import store_page

C = encode.ColumnSchema
STAMP = "2026-01-02T03:04:05.000000+00:00"


class Pipe(io.RawIOBase):
    def __init__(self):
        self.data = io.BytesIO()

    def write(self, data):
        return self.data.write(data[:71])


class Discard(io.RawIOBase):
    def __init__(self):
        self.size = 0

    def write(self, data):
        self.size += len(data)
        return len(data)


async def stream(iterable):
    for value in iterable:
        yield value


def byte_source(value, *, verified=False, calls=None):
    if value is None:
        return None

    async def read(offset, length):
        if calls is not None:
            calls.append((offset, length))
        assert length <= encode.READ_BYTES
        return value[offset : offset + length]

    digest = hashlib.sha256(value).hexdigest() if verified else None
    return encode.ByteSource(len(value), read, digest)


def table_stream(name, records, *, with_bodies=False, category=TableClass.RAW):
    primary = C("id", "integer", False, 1)
    if not with_bodies:
        schema = encode.TableSchema(name, category, (primary,))
        return writer.TableStream(schema, stream({"id": key} for key in records))
    schema = encode.TableSchema(name, category, (primary, C("body", "bytes", True)))
    return writer.TableStream(
        schema,
        lambda: stream({"id": key, "body": byte_source(body)} for key, body in records),
        stream(writer.BodyRow((key,), (byte_source(body),)) for key, body in records),
    )


def package(tables, auxiliary=()):
    metadata = writer.ManifestMetadata(
        created_at=STAMP,
        snapshot={"began_at": STAMP, "isolation": "repeatable read"},
        application={"version": "0.0.0", "alembic_heads": ["synthetic"], "plugin_revisions": []},
        database={"engine": "synthetic", "server_version": "0"},
        source_precedence={},
        provider_scope={"version": "1", "parts": []},
        read_context={"timezone": "UTC", "as_of": STAMP},
        options={"omit_gps_files_and_tracks": False, "derived": True},
        excluded=({"name": "credentials", "class": "secret", "reason": "Synthetic exclusion"},),
        not_held_at_source=("synthetic missing item",),
    )
    return writer.Package(metadata, tables, stream(()), auxiliary)


async def export_synthetic(tables, *auxiliary):
    sink, diagnostics = Pipe(), io.StringIO()
    digest = await writer.write_package(sink, package(tables, auxiliary), diagnostics=diagnostics)
    assert diagnostics.getvalue() == f"MANIFEST.json SHA-256 {digest}\n"
    assert not sink.closed
    with ZipFile(sink.data) as zip_file:
        manifest = zip_file.read("MANIFEST.json")
        assert hashlib.sha256(manifest).hexdigest() == digest
        return json.loads(manifest), sink.data.getvalue()


async def test_no_derived_writes_mandatory_normalized_rows():
    table = Base.metadata.tables["steps"]
    category = catalog.row_class(table.name, include_derived=False)
    schema = encode.table_schema(table, category, postgresql.dialect())
    timestamp = datetime.fromisoformat(STAMP)
    normalized = {
        "id": uuid4(),
        "google_data_point_id": "synthetic-step",
        "count": Decimal("12"),
        "start_time": timestamp,
        "end_time": timestamp,
        "provider": "GARMIN",
        "source_record_id": None,
        "device": "synthetic",
        "source_timezone": "UTC",
        "is_quarantined": True,
        "quarantine_reason": "synthetic",
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    export = package((writer.TableStream(schema, stream([normalized])),))
    export = replace(
        export,
        metadata=replace(
            export.metadata,
            options={
                "derived": False,
                "omit_gps_files_and_tracks": False,
            },
        ),
    )
    with io.BytesIO() as sink:
        await writer.write_package(sink, export, diagnostics=io.StringIO())
        with ZipFile(sink) as archive:
            row = json.loads(archive.read("tables/provenance/steps/part-0001.jsonl"))
            assert row == normalized | {
                "id": str(normalized["id"]),
                "count": "12.000",
                "start_time": STAMP,
                "end_time": STAMP,
                "created_at": STAMP,
                "updated_at": STAMP,
            }
            assert json.loads(archive.read("MANIFEST.json"))["options"]["derived"] is False


@pytest.mark.parametrize(
    ("spec", "provider"), [(REGISTRY["heart-rate"], GOOGLE), (FIT_HEART_RATE, GARMIN)]
)
async def test_no_derived_omits_only_exact_replays(sessions, spec, provider):
    table = Base.metadata.tables["heart_rate"]
    raw_table = Base.metadata.tables["raw_health_data"]
    stamp = datetime.fromisoformat(STAMP)
    points = [
        {
            "name": f"synthetic-heart/{bpm}",
            "dataSource": {"platform": provider, "device": {"displayName": "Synthetic watch"}},
            spec.json_key: {
                "sampleTime": {"physicalTime": STAMP, "utcOffset": "0s"},
                "beatsPerMinute": bpm,
                "metadata": {"motionContext": "REST"},
            },
        }
        for bpm in (64, 65)
    ]
    async with sessions() as session:
        stats = await store_page(session, spec, Page(points, None))
        assert stats.normalized == 2
        raw_keys = dict(
            (
                await session.execute(
                    select(raw_table.c.google_data_point_id, raw_table.c.raw_json)
                )
            ).all()
        )
        resolved = {point["name"]: key for key, point in raw_keys.items()}
        replayable = resolved["synthetic-heart/64"]
        divergent = resolved["synthetic-heart/65"]
        await session.execute(
            update(table)
            .where(table.c.google_data_point_id == divergent)
            .values(device="Historical synthetic watch")
        )
        sole_copy = "synthetic-heart/no-raw"
        await session.execute(
            insert(table).values(
                google_data_point_id=sole_copy,
                provider=provider,
                timestamp=stamp,
                bpm=Decimal("66"),
            )
        )
        for include_derived, expected in (
            (True, {replayable: "64.000", divergent: "65.000", sole_copy: "66.000"}),
            (False, {divergent: "65.000", sole_copy: "66.000"}),
        ):
            statement = catalog.select_rows(table.name, include_derived=include_derived)
            assert statement is not None
            records = [
                {
                    key: as_utc(value) if isinstance(value, datetime) else value
                    for key, value in row.items()
                }
                for row in (await session.execute(statement)).mappings()
            ]
            category = TableClass.DERIVED if include_derived else TableClass.PROVENANCE
            schema = encode.table_schema(table, category, postgresql.dialect())
            export = package((writer.TableStream(schema, stream(records)),))
            export = replace(
                export,
                metadata=replace(
                    export.metadata,
                    options={"omit_gps_files_and_tracks": False, "derived": include_derived},
                ),
            )
            sink = io.BytesIO()
            await writer.write_package(sink, export, diagnostics=io.StringIO())
            prefix = "derived" if include_derived else "tables/provenance"
            with ZipFile(sink) as archive:
                data = archive.read(f"{prefix}/heart_rate/part-0001.jsonl")
                rows = {
                    row["google_data_point_id"]: row for row in map(json.loads, data.splitlines())
                }
                assert {key: row["bpm"] for key, row in rows.items()} == expected
                assert rows[divergent]["device"] == "Historical synthetic watch"
                assert rows[divergent]["source_timezone"] == "0s"
                assert all(row["provider"] == provider and len(row) == 13 for row in rows.values())


async def test_writer_refuses_dispatch_fields_on_webhook_history():
    name = "plugin_webhook_deliveries"
    schema = encode.table_schema(
        Base.metadata.tables[name], TableClass.PROVENANCE, postgresql.dialect()
    )
    assert all(column.pk_position is None for column in schema.columns)
    for columns in (
        (*schema.columns, C("delivery_id", "text", False)),
        tuple(
            replace(column, type="bytes") if column.name == "status" else column
            for column in schema.columns
        ),
    ):
        invalid = replace(schema, columns=columns)
        export = package((writer.TableStream(invalid, stream(())),))
        sink = io.BytesIO()
        with pytest.raises(ValueError, match="Invalid table projection"):
            await writer.write_package(sink, export, diagnostics=io.StringIO())
        assert not sink.getvalue()


async def test_writer_projects_webhook_rows():
    name = "plugin_webhook_deliveries"
    schema = encode.table_schema(
        Base.metadata.tables[name], TableClass.PROVENANCE, postgresql.dialect()
    )
    pending = {
        "plugin_id": "synthetic-plugin",
        "source": "synthetic-handler",
        "payload_id": None,
        "import_id": None,
        "status": "pending",
        "error_code": None,
        "received_at": datetime.fromisoformat(STAMP),
    }
    rows = [
        pending | {"status": "nonce", "delivery_id": "synthetic-nonce-marker"},
        pending | {"delivery_id": "synthetic-delivery-marker"},
    ]
    manifest, data = await export_synthetic((writer.TableStream(schema, stream(rows)),))
    assert manifest["tables"][0]["rows"] == 1
    with ZipFile(io.BytesIO(data)) as archive:
        name = "tables/provenance/plugin_webhook_deliveries/part-0001.jsonl"
        assert json.loads(archive.read(name)) == pending | {
            "status": "incomplete",
            "received_at": STAMP,
        }


def _garmin_exchange(identifier, kind, body, headers, *, calls=None):
    return {
        "id": identifier,
        "kind": kind,
        "fetched_at": datetime.fromisoformat(STAMP),
        "context_id": None,
        "method": "POST",
        "path": "/synthetic",
        "query": None,
        "request_sha256": "0" * 64,
        "attempt": 0,
        "status_code": 200,
        "headers": encode.JsonText(headers),
        "body": byte_source(body, calls=calls),
        "body_size": len(body),
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "complete": True,
        "error": None,
    }


def _garmin_table(rows, bodies):
    schema = encode.table_schema(
        Base.metadata.tables["garmin_api_responses"], TableClass.RAW, postgresql.dialect()
    )
    return writer.TableStream(schema, lambda: stream(rows), stream(bodies))


async def test_writer_masks_historical_token_before_either_pass_reads_it():
    calls = []
    marker = b"synthetic-token-body-marker"
    header = b'{"authorization":"synthetic-token-header-marker"}'
    health = b'{"totalSteps":42}'
    health_header = b'{"content-type":"application/json"}'
    token = _garmin_exchange(1, "token", marker, header, calls=calls)
    token["headers"] = byte_source(header, calls=calls)
    steps = _garmin_exchange(2, "steps", health, health_header)
    table = _garmin_table(
        [token, steps],
        [
            writer.BodyRow((1,), (token["body"],), "token"),
            writer.BodyRow((2,), (steps["body"],), "steps"),
        ],
    )
    manifest, data = await export_synthetic((table,))
    assert not calls
    assert marker not in data and b"synthetic-token-header-marker" not in data
    with ZipFile(io.BytesIO(data)) as archive:
        binary, rows = manifest["tables"][0]["members"]
        wire = archive.read(rows)
        redacted, kept = map(json.loads, wire.splitlines())
        assert b"synthetic-token-header-marker" not in wire
        assert redacted.pop("$sql_null") == ["headers"]
        assert {key for key, value in redacted.items() if value is not None} == {
            "id",
            "fetched_at",
            "status_code",
            "body_size",
            "body_sha256",
        }
        assert redacted["body_size"] == len(marker)
        assert redacted["body_sha256"] == hashlib.sha256(marker).hexdigest()
        assert archive.read(binary) == health
        assert kept["body"]["$body"]["offset"] == 0
        assert kept["headers"] == json.loads(health_header)
        assert b'"headers":' + health_header in wire


async def test_writer_rejects_unclassified_body_in_middle_before_reading_it():
    calls = []
    marker = b"synthetic-unclassified-body-marker"
    steps = _garmin_exchange(1, "steps", b"first-body", b"{}")
    token = _garmin_exchange(2, "token", marker, b"{}", calls=calls)
    projected = {
        key: token[key]
        if key in {"id", "fetched_at", "status_code", "body_size", "body_sha256"}
        else None
        for key in token
    }
    table = _garmin_table(
        [steps, projected],
        [
            writer.BodyRow((1,), (steps["body"],), "steps"),
            writer.BodyRow((2,), (token["body"],)),
        ],
    )
    sink, diagnostics = Pipe(), io.StringIO()
    with pytest.raises(ValueError, match="Missing exchange kind"):
        await writer.write_package(sink, package((table,)), diagnostics=diagnostics)
    assert not calls and not diagnostics.getvalue()
    assert marker not in sink.data.getvalue()
    with ZipFile(sink.data) as archive:
        assert archive.read("bodies/garmin_api_responses/segment-0001.bin") == b"first-body"
        assert "MANIFEST.json" not in archive.namelist()


@pytest.mark.parametrize("category", [TableClass.SECRET, TableClass.RAW])
async def test_writer_refuses_secret_table_before_opening_sink(category):
    table = table_stream("oauth_tokens", [1], category=category)
    sink, diagnostics = Pipe(), io.StringIO()
    with pytest.raises(ValueError, match="Invalid .*table"):
        await writer.write_package(sink, package((table,)), diagnostics=diagnostics)
    assert not sink.data.getvalue() and not diagnostics.getvalue()


async def test_nonseekable_zip64_manifest_last():
    notes = encode.encode_row((C("note", "text", False),), {"note": "Ö"})
    manifest, data = await export_synthetic(
        (
            table_stream("sample", [(1, b"bytes")], with_bodies=True),
            table_stream("cached", [2], category=TableClass.DERIVED),
            table_stream("empty", []),
        ),
        writer.Auxiliary("tables/provenance/normalized_quarantine.jsonl", stream([notes])),
    )
    assert manifest["format"] == "healthos-export"
    assert manifest["format_version"] == 1
    assert manifest["snapshot"] == {"isolation": "repeatable read", "began_at": STAMP}
    assert [entry["class"] for entry in manifest["tables"]] == ["raw", "derived", "raw"]
    assert manifest["tables"][-1] == {
        "name": "empty",
        "class": "raw",
        "rows": 0,
        "content_digest": "0" * 64,
        "members": [],
    }
    names = [
        "README.txt",
        "schema/tables.json",
        "bodies/sample/segment-0001.bin",
        "tables/raw/sample/part-0001.jsonl",
        "derived/cached/part-0001.jsonl",
        "tables/provenance/normalized_quarantine.jsonl",
        "checks/daily.jsonl",
        "MANIFEST.json",
    ]
    with ZipFile(io.BytesIO(data)) as zip_file:
        assert zip_file.namelist() == names
        assert zip_file.testzip() is None
        assert zip_file.read(names[4]) == b'{"id":2}\n'
        assert zip_file.read(names[5]) == '{"note":"Ö"}\n'.encode()
        assert zip_file.read(names[6]) == b""
        readme = zip_file.read(names[0]).decode()
        assert "This package contains all your personal data." in readme
        assert "Bu paket tüm kişisel verilerinizi içerir." in readme
        schema = json.loads(zip_file.read(names[1]))["tables"]
        assert [table["name"] for table in schema] == ["sample", "cached", "empty"]
        assert schema[0]["columns"][0]["pk_position"] == 1
        assert schema[0]["columns"][1]["type"] == "bytes"
        assert not manifest["oversized_members"]
        assert [entry["name"] for entry in manifest["members"]] == names[:-1]
        for member in manifest["members"]:
            content = zip_file.read(member["name"])
            assert member == {
                "name": member["name"],
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        for info in zip_file.infolist():
            assert info.flag_bits & 8  # Data descriptor follows the file data.
            local = info.header_offset
            assert struct.unpack_from("<LL", data, local + 18) == (0xFFFFFFFF, 0xFFFFFFFF)
            name_size, extra_size = struct.unpack_from("<HH", data, local + 26)
            assert struct.unpack_from("<HH", data, local + 30 + name_size) == (1, 16)
            assert extra_size == 20
            descriptor = local + 30 + name_size + extra_size + info.compress_size
            assert struct.unpack_from("<IIQQ", data, descriptor) == (
                0x08074B50,
                info.CRC,
                info.compress_size,
                info.file_size,
            )
            assert info.compress_type == (
                ZIP_STORED if info.filename.endswith(".bin") else ZIP_DEFLATED
            )


async def test_spanning_blob_and_empty_blob(monkeypatch):
    monkeypatch.setattr(writer, "_SEGMENT_BYTES", 6)
    manifest, archive = await export_synthetic(
        (
            table_stream(
                "sample", [(1, b"abcd"), (2, b"efghi"), (3, b""), (4, None)], with_bodies=True
            ),
        )
    )
    segment1, segment2, rows = manifest["tables"][0]["members"]
    with ZipFile(io.BytesIO(archive)) as zip_file:
        assert zip_file.read(segment1) == b"abcdef"
        assert zip_file.read(segment2) == b"ghi"
        first, spanning, empty, missing = [
            json.loads(line)["body"] for line in zip_file.read(rows).splitlines()
        ]

    def ref(segment, offset, part):
        return {
            "segment": segment,
            "offset": offset,
            "size": len(part),
            "sha256": hashlib.sha256(part).hexdigest(),
        }

    assert first == {"$body": ref(segment1, 0, b"abcd")}
    assert spanning == {
        "$body_parts": [ref(segment1, 4, b"ef"), ref(segment2, 0, b"ghi")],
        "size": 5,
        "sha256": hashlib.sha256(b"efghi").hexdigest(),
    }
    assert empty == {"$body": ref(segment2, 3, b"")}
    assert missing is None

    manifest, data = await export_synthetic((table_stream("sample", [(1, b"")], with_bodies=True),))
    with ZipFile(io.BytesIO(data)) as zip_file:
        segment, rows = manifest["tables"][0]["members"]
        assert zip_file.read(segment) == b""
        assert json.loads(zip_file.read(rows))["body"] == {"$body": ref(segment, 0, b"")}


async def test_body_pass_checks_order_and_uses_verified_digest_for_single_segment():
    schema = encode.TableSchema(
        "sample", TableClass.RAW, (C("id", "integer", False, 1), C("body", "bytes", True))
    )
    calls = []
    first = byte_source(b"body", calls=calls)
    verified = byte_source(b"body", verified=True, calls=calls)
    table = writer.TableStream(
        schema,
        lambda: stream([{"id": 1, "body": verified}]),
        stream([writer.BodyRow((1,), (first,))]),
    )
    await export_synthetic((table,))
    assert calls == [(0, 4)]
    for wrong_rows in (
        [{"id": 1, "body": verified}, {"id": 2, "body": verified}],
        [{"id": 2, "body": verified}, {"id": 1, "body": verified}],
        [{"id": 1, "body": byte_source(b"BODY")}],
    ):
        table = writer.TableStream(
            schema, lambda rows=wrong_rows: stream(rows), stream([writer.BodyRow((2,), (first,))])
        )
        sink, diagnostics = Pipe(), io.StringIO()
        with pytest.raises(ValueError, match="Body passes differ"):
            await writer.write_package(sink, package((table,)), diagnostics=diagnostics)
        assert not diagnostics.getvalue()
        with ZipFile(sink.data) as zip_file:
            assert "MANIFEST.json" not in zip_file.namelist()


async def test_rolls_before_next_line_and_keeps_oversized_row_whole(monkeypatch):
    monkeypatch.setattr(writer, "_LINE_BYTES", 22)
    schema = encode.TableSchema(
        "sample", TableClass.RAW, (C("id", "integer", False), C("s", "text", False))
    )
    values = [{"id": i, "s": text} for i, text in enumerate(("", "", "x" * 32, ""), 1)]
    manifest, data = await export_synthetic((writer.TableStream(schema, stream(values)),))
    parts = manifest["tables"][0]["members"]
    assert len(parts) == 4 and manifest["oversized_members"] == [parts[2]]
    with ZipFile(io.BytesIO(data)) as zip_file:
        for index, name in enumerate(parts):
            line = zip_file.read(name)
            assert line.endswith(b"\n") and line.count(b"\n") == 1
            assert json.loads(line) == values[index]

    # Reaching the limit exactly keeps the part; only the next line rolls it.
    monkeypatch.setattr(writer, "_LINE_BYTES", 20)
    manifest, data = await export_synthetic((table_stream("sample", [10, 11, 12]),))
    with ZipFile(io.BytesIO(data)) as zip_file:
        first, second = manifest["tables"][0]["members"]
        assert zip_file.read(first) == b'{"id":10}\n{"id":11}\n'
        assert zip_file.read(second) == b'{"id":12}\n'


def _generated_body(size):
    async def read(_offset, length):
        assert length <= 8 * 1024**2
        return b"x" * length

    return encode.ByteSource(size, read)


async def _memory_run(count):
    # Exercise directory growth too, with many JSONL parts and a field larger than a read slice.
    writer._LINE_BYTES = 4096
    schema = encode.TableSchema(
        "sample", TableClass.RAW, (C("id", "integer", False, 1), C("body", "bytes", False))
    )

    def body(key):
        return _generated_body(9 * 1024**2 if key == 0 else 20 * 1024)

    table = writer.TableStream(
        schema,
        lambda: stream({"id": key, "body": body(key)} for key in range(count)),
        stream(writer.BodyRow((key,), (body(key),)) for key in range(count)),
    )
    sink = Discard()
    tracemalloc.start()
    await writer.write_package(sink, package((table,)), diagnostics=io.StringIO())
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print(json.dumps({"bytes": sink.size, "peak": peak, "rss": _peak_rss()}))


def _peak_rss() -> int:
    """This process's own peak resident size. Linux carries ru_maxrss over fork and exec, so a
    child of a large test worker reports the worker's peak there; VmHWM is the peak of this
    process's own memory alone (as in plugin_validation)."""
    if sys.platform == "linux":
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                value, unit = line.split()[1:]
                assert unit == "kB", line
                return int(value) * 1024
        raise AssertionError("no VmHWM line in /proc/self/status")
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss * (1 if sys.platform == "darwin" else 1024)


def _memory_process(count):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import asyncio, runpy, sys; "
                "module = runpy.run_path('tests/test_package_writer.py'); "
                "asyncio.run(module['_memory_run'](int(sys.argv[1])))"
            ),
            str(count),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_n_and_10n_peak_memory():
    small, large = _memory_process(256), _memory_process(2560)
    print(f"v1 writer N=256 {small}, 10N=2560 {large}")
    budget = 16 * 1024**2
    assert large["bytes"] > small["bytes"] * 4
    assert max(small["rss"], large["rss"]) < 128 * 1024**2
    assert large["rss"] - small["rss"] <= budget
    assert large["peak"] - small["peak"] <= budget


async def test_wide_json_does_not_scale_the_batch(monkeypatch, tmp_path):
    monkeypatch.setattr(writer, "_LINE_BYTES", 1024**2)
    schema = encode.TableSchema(
        "sample",
        TableClass.RAW,
        (
            C("id", "integer", False, 1),
            C("doc", "json", False),
        ),
    )
    max_read = 0

    def document(length):
        async def read(offset, size):
            nonlocal max_read
            max_read = max(max_read, size)
            leading = b' {"z": "' if offset == 0 else b""
            trailing = b'","a":1.20e-01 }' if offset + size == length else b""
            return leading + b"x" * (size - len(leading) - len(trailing)) + trailing

        return encode.ByteSource(length, read)

    results = []
    for width in (2 * 1024**2, 20 * 1024**2):
        table = writer.TableStream(
            schema,
            stream(
                {"id": key, "doc": document(width) if key == 2 else encode.JsonText(b"null")}
                for key in range(1, 4)
            ),
        )
        path = tmp_path / "wide.zip"
        with path.open("wb") as file:
            tracemalloc.start()
            try:
                await writer.write_package(file, package((table,)), diagnostics=io.StringIO())
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        with ZipFile(path) as zip_file:
            manifest = json.loads(zip_file.read("MANIFEST.json"))
            first, oversized, last = manifest["tables"][0]["members"]
            assert manifest["oversized_members"] == [oversized]
            assert zip_file.read(first) == b'{"doc":null,"id":1}\n'
            assert zip_file.read(last) == b'{"doc":null,"id":3}\n'
            with zip_file.open(oversized) as member:
                assert member.read(13) == b'{"doc":{"z":"'
                count = 0
                tail = b""
                while block := member.read(65536):
                    count += block.count(b"x")
                    tail = (tail + block)[-25:]
                assert count == width - len(b' {"z": "') - len(b'","a":1.20e-01 }')
                assert tail.endswith(b'","a":1.20e-01},"id":2}\n')
        results.append(peak)
    print(f"wide JSON max fetch={max_read} bytes, peak allocations {results}")
    assert max_read <= 256 * 1024
    assert max(results) < 4 * 1024**2
    assert results[1] - results[0] < 1024**2


async def test_interrupted_row_source_closes_without_manifest():
    closed = False

    async def rows():
        nonlocal closed
        try:
            yield {"id": 1}
            yield {"id": "invalid"}
        finally:
            closed = True

    schema = encode.TableSchema("sample", TableClass.RAW, (C("id", "integer", False, 1),))
    sink, diagnostics = Pipe(), io.StringIO()
    with pytest.raises(ValueError, match="Invalid column"):
        await writer.write_package(
            sink, package((writer.TableStream(schema, rows()),)), diagnostics=diagnostics
        )
    assert closed and not diagnostics.getvalue()
    with ZipFile(sink.data) as zip_file:
        assert "MANIFEST.json" not in zip_file.namelist()


async def test_writer_refuses_mismatched_exchange_kind_before_body_read():
    calls = []
    exchange = _garmin_exchange(1, "token", b"fixture canary", b"{}", calls=calls)
    table = _garmin_table([exchange], [writer.BodyRow((1,), (exchange["body"],), "steps")])
    sink, diagnostics = Pipe(), io.StringIO()
    with pytest.raises(ValueError, match="Body passes differ"):
        await writer.write_package(sink, package((table,)), diagnostics=diagnostics)
    assert not calls and not diagnostics.getvalue()
    with ZipFile(sink.data) as archive:
        assert "MANIFEST.json" not in archive.namelist()
        assert not any(name.startswith("bodies/") for name in archive.namelist())
