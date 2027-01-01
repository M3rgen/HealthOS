"""Unit G, part Pz: a fixed-byte package round trip, shared by both engines.

One small nonempty archive, written by the application's own Apple writers: a positive resting
sample and a real zero step, one version each, one zone, no other provider, no plugin state, no
receipt and no selected cache registration. Everything the database or the clock would draw
at creation is fixed by this module, at creation, from an explicit map keyed by logical key:
normalized row IDs and their creation and update times. Nothing is copied into a candidate or
patched after creation; the rebuild draws the same values because it creates the same keys.
"""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from apple_norm_records import quantity
from sqlalchemy import ColumnDefault

from app.cli.package_checks import daily_checks
from app.core.config import Settings
from app.db.dialect import PostgreSQL
from app.models.health import RestingHeartRate, Steps
from app.services.archive.package import export
from app.services.archive.package.encode import compact_json
from app.services.providers import apple_archive
from app.services.providers.apple_normalize import normalize_records
from support.sqlite_database import SQLite

# Invented: a Tuesday morning, and the snapshot clock of every export of the fixture.
DAY = datetime(2026, 10, 6, tzinfo=UTC)
CREATED = DAY + timedelta(hours=20)
SNAPSHOT = DAY + timedelta(days=2, hours=9)
# The application version the pins below were measured under. MANIFEST.json names the running
# version (application.version), which a release bump changes in every package; for these pins it
# is an input of the fixture like the snapshot clock.
PINNED_VERSION = "0.3.0.1"
# The fixture-owned map: each normalized row's ID is a name-based UUID of its logical key.
_NAMESPACE = uuid.UUID("6f1c3d1e-0d4f-4c8e-9a51-1f0d7a2b9c11")
FROZEN_MODELS = (RestingHeartRate, Steps)


def frozen_id(table: str, data_type: str | None, key: str) -> uuid.UUID:
    return uuid.uuid5(_NAMESPACE, f"{table}/{data_type or ''}/{key}")


def _id_of(table):
    def draw(context):
        row = context.get_current_parameters()
        return frozen_id(table.name, row.get("data_type"), row["google_data_point_id"])

    return draw


_FROZEN_COLUMNS = ("id", "created_at", "updated_at")


def _forget_compiled(sessions) -> None:
    # SQLAlchemy keeps a column's default in two places beyond the column: the engine's
    # statement cache and a memo on the column itself. Both are dropped on entry and exit so
    # the map applies exactly inside the scope.
    for model in FROZEN_MODELS:
        for name in _FROZEN_COLUMNS:
            model.__table__.c[name].__dict__.pop("_default_description_tuple", None)
    if sessions is not None:
        sessions.kw["bind"].sync_engine._compiled_cache.clear()


@contextmanager
def frozen_creation(sessions=None) -> Iterator[None]:
    """Normalized IDs and creation clocks drawn from the map, for every insert in scope, on
    ``sessions``' engine (or on an engine created inside the scope, as the rebuild's is)."""
    try:
        with pytest.MonkeyPatch.context() as patch:
            for model in FROZEN_MODELS:
                table = model.__table__
                patch.setattr(table.c.id.default, "arg", _id_of(table))
                for name in ("created_at", "updated_at"):
                    column = table.c[name]
                    fixed = ColumnDefault(CREATED)
                    # Record the original first: _set_parent would replace it before the patch.
                    patch.setattr(column, "default", fixed)
                    fixed.column = column
            _forget_compiled(sessions)
            yield
    finally:
        # After the originals are back: nothing compiled under the map survives the scope.
        _forget_compiled(sessions)


def fixed_snapshot(monkeypatch) -> None:
    """The snapshot clock and the application version every export of the fixture writes."""

    async def clock(_self, _session):
        return SNAPSHOT

    for dialect in (PostgreSQL, SQLite):
        monkeypatch.setattr(dialect, "archive_snapshot_time", clock)
    monkeypatch.setattr(export, "app_version", lambda: PINNED_VERSION)


def records():
    return [
        quantity("RestingHeartRate", 58, "count/min", DAY + timedelta(hours=7)),
        quantity(
            "StepCount", 0, "count", DAY + timedelta(hours=9), DAY + timedelta(hours=9, minutes=5)
        ),
    ]


async def seed(sessions) -> None:
    with frozen_creation(sessions):
        async with sessions.begin() as session:
            new = await apple_archive.write_records(session, records(), now=CREATED)
            await normalize_records(session, new)


def settings() -> Settings:
    return Settings(_env_file=None, app_env="test", healthos_sources="apple")


async def export_bytes(sessions, *, derived: bool) -> bytes:
    sink = io.BytesIO()
    async with sessions() as session:
        await export.export_snapshot(
            session, sink, export.ExportOptions(derived=derived), daily_checks(settings())
        )
    return sink.getvalue()


def first_difference(left: bytes, right: bytes) -> str:
    """Where two packages part: the first differing member and offset, then the ZIP offset."""
    if left == right:
        return "equal"
    with ZipFile(io.BytesIO(left)) as one, ZipFile(io.BytesIO(right)) as other:
        names = one.namelist(), other.namelist()
        if names[0] != names[1]:
            return f"members differ: {names[0]} != {names[1]}"
        for name in names[0]:
            a, b = one.read(name), other.read(name)
            if a != b:
                at = next(
                    (i for i, pair in enumerate(zip(a, b, strict=False)) if pair[0] != pair[1]),
                    min(len(a), len(b)),
                )
                return (
                    f"member {name} at {at}: {a[at - 40 : at + 80]!r} != {b[at - 40 : at + 80]!r}"
                )
    at = next(i for i, pair in enumerate(zip(left, right, strict=False)) if pair[0] != pair[1])
    return f"container bytes differ at {at} (lengths {len(left)}, {len(right)})"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _WriteOnly:
    """The writer's sink shape (writer._Pipe): no seek, so every member has a data descriptor."""

    def __init__(self) -> None:
        self.buffer = io.BytesIO()

    def write(self, data: bytes) -> int:
        return self.buffer.write(data)

    def flush(self) -> None:
        pass


def _rebuilt(package: bytes, edit: Callable[[str, bytes], bytes]) -> bytes:
    """A copy of ``package`` with each member's bytes through ``edit``, rebuilt as the writer
    writes: members in their order, ZIP_DEFLATED at level 1 with zip64 headers."""
    sink = _WriteOnly()
    with ZipFile(io.BytesIO(package)) as source:
        with ZipFile(sink, "w", ZIP_DEFLATED, compresslevel=1) as rebuilt:
            for info in source.infolist():
                data = edit(info.filename, source.read(info.filename))
                with rebuilt.open(info.filename, "w", force_zip64=True) as member:
                    member.write(data)
    return sink.buffer.getvalue()


def with_manifest(package: bytes, edit: Callable[[dict], None]) -> bytes:
    """A copy of ``package`` whose MANIFEST.json is edited, encoded as encode.compact_json.
    Every other member keeps its bytes, so its manifest digest holds."""

    def member(name: str, data: bytes) -> bytes:
        if name != "MANIFEST.json":
            return data
        manifest = json.loads(data)
        edit(manifest)
        return compact_json(manifest)

    return _rebuilt(package, member)


def before_0064(package: bytes) -> bytes:
    """The same archive's package as revision 0063 writes it: that head and no empty
    ``archive_redactions``, the table 0064 adds (0065 moves the head only). Nothing else moved."""
    schema = b""

    def member(name: str, data: bytes) -> bytes:
        nonlocal schema
        if name == "schema/tables.json":
            tables = json.loads(data)["tables"]
            kept = [table for table in tables if table["name"] != "archive_redactions"]
            assert len(kept) == len(tables) - 1
            schema = compact_json({"tables": kept})
            return schema
        if name != "MANIFEST.json":
            return data
        manifest = json.loads(data)
        assert manifest["application"]["alembic_heads"] == ["20261227_0065_token_rewrite"]
        manifest["application"]["alembic_heads"] = ["20261213_0063_daily_validity"]
        [ledger] = [row for row in manifest["tables"] if row["name"] == "archive_redactions"]
        assert ledger["rows"] == 0 and ledger["members"] == []
        manifest["tables"].remove(ledger)
        [entry] = [row for row in manifest["members"] if row["name"] == "schema/tables.json"]
        entry.update(size=len(schema), sha256=sha256(schema))
        return compact_json(manifest)

    return _rebuilt(package, member)


def read_context_v1(manifest: dict) -> None:
    """The one field unit G part Pd moved: the daily method the package declares."""
    methods = manifest["read_context"]["methods"]
    assert methods["daily"] == "dashboard_selected_days/2"
    methods["daily"] = "dashboard_selected_days/1"


def before_weight_index(package: bytes) -> bytes:
    """Compare with the pinned 0065 exports and prove the stamp change is byte-reversible."""
    old, new = "20261227_0065_token_rewrite", "20261227_0066_weight_provider"

    def stamp(manifest: dict, expected: str, replacement: str) -> None:
        app = manifest["application"]
        assert app["alembic_heads"] == [expected]
        app["alembic_heads"] = [replacement]

    previous = with_manifest(package, lambda manifest: stamp(manifest, new, old))
    assert_same_bytes(package, with_manifest(previous, lambda manifest: stamp(manifest, old, new)))
    return previous


# --- Pins of the fixed fixture -----------------------------------------------------------------
#
# The ZIP SHA-256 per engine and mode. The parent's were measured on the previous join (before
# part Pd), with this module and a measuring test copied into that tree, on SQLite with the
# verifier's engine seam (test_package_verify_export.copied_cli) and on PostgreSQL 17.10, each
# export repeated byte-identically. They are the trusted original digests of a genuine /1
# package. The pins at 0065 differ from them in read_context.methods.daily (/1 -> /2) and in what
# migration 0064 moved (before_0064: the head and one empty table):
# before_weight_index reverses only the 0066 stamp before comparison with either set of pins.
PARENT_V1_ZIP = {
    ("sqlite", True): "3a5c6f542fabf4316707b211c20babc66e9adc1e7688aaad57588d217392c17e",
    ("sqlite", False): "c2c213c0e1fbafa70b19ca0a2fa69d93c3b673aaeddd5efc162cb70bfdfee24c",
    ("postgres", True): "072f29db184635ea2e1506e4add1f6561882b6cd4932624a7246f885ae85a30a",
    ("postgres", False): "286170b5b1c516c9dfd3327406305be94a4f384c03b69f8791015f7e79c09abf",
}
CURRENT_V2_ZIP = {
    ("sqlite", True): "21b547c3174d93ce448732b30b66deb8217d9778c3c0d277766302fea56603e0",
    ("sqlite", False): "44becd66e37a69d93311d2a0851868f48fb9dd62ae6a8a4796d473a5081fac8b",
    ("postgres", True): "3168f0eb8c460da43e8b0fbcf2099a3b854f1e15130da6d44e39c007c8464e0d",
    ("postgres", False): "7b662b4ea0913452fc38ab36690e0f54046a63b7ea927c1d99076e9baa3f6439",
}
_BLOCK = 64 * 1024


def assert_same_bytes(expected: bytes, actual: bytes) -> None:
    """Byte equality in bounded blocks; a failure names the first differing member and block."""
    for start in range(0, max(len(expected), len(actual)), _BLOCK):
        if expected[start : start + _BLOCK] != actual[start : start + _BLOCK]:
            raise AssertionError(
                f"block {start // _BLOCK} differs (lengths {len(expected)}, {len(actual)}): "
                + first_difference(expected, actual)
            )


@contextmanager
def parent_writer() -> Iterator[None]:
    """The parent's exporter for this fixture: its only difference is the daily method it
    declared. The bytes it writes must equal PARENT_V1_ZIP, measured on the parent itself."""
    from app.services.dashboard_views.package_checks import PackageDayContext

    written = PackageDayContext.manifest

    def manifest(self, unavailable):
        value = written(self, unavailable)
        read_context_v1({"read_context": value})
        return value

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(PackageDayContext, "manifest", manifest)
        yield


def check_fixture(package: bytes, *, derived: bool) -> None:
    """The package is not empty: its daily line, witnesses and rows are the fixture's own."""
    with ZipFile(io.BytesIO(package)) as archive:
        names = archive.namelist()
        application = json.loads(archive.read("MANIFEST.json"))["application"]
        raw = [json.loads(line) for line in archive.read(_RAW).splitlines()]
        [line] = [json.loads(line) for line in archive.read("checks/daily.jsonl").splitlines()]
        rows = {
            table: [
                json.loads(row)
                for row in archive.read(f"{_ROWS[derived]}/{table}/part-0001.jsonl").splitlines()
            ]
            for table in ("resting_heart_rate", "steps")
        }
    assert names[-1] == "MANIFEST.json" and "checks/daily.jsonl" in names
    assert application["version"] == PINNED_VERSION
    kinds = {row["body"]["type"]: row for row in raw}
    assert {row["kind"] for row in raw} == {"quantity"}
    assert set(kinds) == {
        "HKQuantityTypeIdentifierRestingHeartRate",
        "HKQuantityTypeIdentifierStepCount",
    }
    assert (line["date"], line["timezone"], line["resting_bpm"], line["steps"]) == (
        DAY.date().isoformat(),
        "UTC",
        58,
        0,
    )
    assert line["status"] == "missing" and line["scope"] == "daily"
    for metric, kind, method, definition in (
        (
            "resting_bpm",
            "HKQuantityTypeIdentifierRestingHeartRate",
            "apple/resting_bpm/last_sample/1",
            None,
        ),
        (
            "steps",
            "HKQuantityTypeIdentifierStepCount",
            "apple/steps/device_channel_selection/1",
            "daily_step_total",
        ),
    ):
        proof = line["sources"][metric]
        selected = proof["selected"]
        assert proof["alternatives"] == []
        assert (selected["provider"], selected["source"], selected["method"]) == (
            "APPLE",
            "HEALTH_KIT",
            method,
        )
        assert selected["definition"] == definition
        [witness] = selected["evidence_ids"]
        prefix, store, identifier, mac = witness.split(".")
        assert (prefix, store, int(identifier)) == ("raw", "apple", kinds[kind]["id"])
        assert len(mac) == 64
    for metric in ("sleep_seconds", "hrv_ms", "spo2"):
        assert line[metric] is None
        assert line["sources"][metric] == {"selected": None, "alternatives": []}
    for table, rows_of in rows.items():
        [row] = rows_of
        assert row["id"] == str(frozen_id(table, None, row["google_data_point_id"]))
        assert row["created_at"] == row["updated_at"] == CREATED.isoformat(timespec="microseconds")
        assert row["provider"] == "APPLE" and not row["is_quarantined"]
    assert rows["resting_heart_rate"][0]["bpm"] == "58.000"
    assert rows["steps"][0]["count"] == "0.000"


_RAW = "tables/raw/apple_raw_records/part-0001.jsonl"
# A full package carries normalized rows as derived; a slim one retains them as provenance.
_ROWS = {True: "derived", False: "tables/provenance"}
