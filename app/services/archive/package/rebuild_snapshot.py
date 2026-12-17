"""Hold a package's proof members to its own derived rows (I, derived snapshots).

A package with derived snapshots carries the physical rows its rebuild-key lines and semantic
digests describe. The rebuild compares the candidate with the proof members only, so a package
whose proof members disagree with its own rows would pass while claiming another result: such a
package is contradictory and refused. The proofs are recomputed from the packaged rows with the
exporter's own proof code on the candidate session (key, method, readiness label, limitation,
value) for normalized rows, FIT route packs and links, canonical day caches, heart and step hour
packets, and coverage hours (their packaged cells resolved through the packaged dictionary).

A stale entry is proven through the readers' fallback over the restored evidence, as the
exporter proved it. Readiness of hour caches also depends on projection state the package does
not carry (the heart cursor, the step fill cursor, coverage dirty markers): the lines' own
labels stand in for it (``SnapshotContext`` in providers/package_replay_inputs), and a stale
label that only that missing state could explain is counted as unverified, never as a confirmed
refresh. Plugin outputs are part J's; the coverage dictionary is compared through the cells.
"""

import io
import json
import tempfile
from collections import Counter
from collections.abc import AsyncGenerator, Iterable, Iterator, Mapping
from contextlib import aclosing
from datetime import datetime
from pathlib import Path
from typing import IO

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import Base
from scripts import verify_package as wire

from .admission import VerifiedPackage
from .encode import ByteSource, ColumnSchema, JsonText, decode_scalar, utc_timestamp
from .rebuild_contract import DERIVED_DIGESTS, REBUILD_KEYS, RebuildProofs, ReplayAdapters
from .rebuild_normalized import NORMALIZED, ProofLedger, RebuildError, encoded_object

# Tables whose proof is a function of the packaged row (and, for a stale day, of the restored
# evidence through the readers' fallback).
SNAPSHOT_TABLES = frozenset(
    {
        *NORMALIZED,
        "derived_days",
        "garmin_tracks",
        "garmin_track_sessions",
        "google_heart_hours",
        "google_step_hours",
    }
)
# Hour caches whose proof needs the projection context the lines stand in for.
_CONTEXT_TABLES = frozenset({"derived_days", "google_heart_hours", "google_step_hours"})
COVERAGE = "coverage_hours"
_COUNTS = ("counted", "quarantined", "source_deleted", "superseded")


def _lines(blocks: Iterable[bytes]) -> Iterator[tuple[io.BytesIO, int]]:
    """One in-memory file per line: no row of a derived table is spilled to disk."""
    line = io.BytesIO()
    for block in blocks:
        offset = 0
        while offset < len(block):
            end = block.find(b"\n", offset)
            line.write(block[offset : end if end >= 0 else len(block)])
            if end < 0:
                break
            if not line.tell():
                raise RebuildError("member_line")
            yield line, line.tell()
            line = io.BytesIO()
            offset = end + 1
    if line.tell():
        raise RebuildError("member_line")


def _bytes(package: VerifiedPackage, token: object) -> ByteSource | None:
    if token is None:
        return None
    parts, size, digest = wire._body_parts(token)
    data = b"".join(
        block
        for part in parts
        for block in package.body(part["segment"], part["offset"], part["size"], part["sha256"])
    )
    if len(data) != size:
        raise RebuildError("member_line")

    async def read(offset: int, length: int) -> bytes:
        return data[offset : offset + length]

    return ByteSource(size, read, verified_sha256=digest)


def _value(package: VerifiedPackage, row: wire.TableRow, column: ColumnSchema) -> object:
    span = row.spans[column.name]
    if column.type in wire.JSON_TYPES:
        if column.name in row.sql_null:
            return None
        return JsonText(b"".join(row.row.blocks(span)))
    token = row.row.scalar(span, wire.METADATA_BYTES)
    if column.type == "bytes":
        return _bytes(package, token)
    return decode_scalar(column, token)


def snapshot_rows(package: VerifiedPackage, name: str) -> Iterator[dict]:
    """The packaged rows of one derived table, as the exporter's proof path reads rows."""
    table = package.tables.get(name)
    if table is None:
        return
    columns = package.adapter.tables[name].columns
    for member in table.members:
        if member.endswith(".bin"):
            continue
        with package.member(member) as blocks:
            for line, size in _lines(blocks):
                try:
                    row = wire.TableRow(wire.JsonRow(line, size, None), table)
                    values = {column.name: _value(package, row, column) for column in columns}
                except (wire.VerificationError, ValueError, TypeError, KeyError):
                    raise RebuildError("member_line", name) from None
                yield values


async def _rows(package: VerifiedPackage, name: str, context: object) -> AsyncGenerator[dict, None]:
    for row in snapshot_rows(package, name):
        if name in _CONTEXT_TABLES:
            row["_context"] = context
        yield row


class CoverageIndex:
    """The package's coverage lines and cells, grouped by data type in anonymous temporary
    files (removed when closed or when the process ends), and its source dictionary.

    Packaged cells are in no particular order and an hour holds several, so they are grouped
    here: only one data type's cells are held in memory at a time. Holds coverage cells and
    source labels only, never a measurement value."""

    def __init__(self, directory: Path | None = None) -> None:
        # The run's private scratch; the files are anonymous there and removed on close.
        self.directory = directory
        self.closed = False
        self._listed_type: str | None = None
        self._listed: dict[tuple, str] = {}
        self._matched: set[tuple] = set()
        self._visited: set[str] = set()
        self._retired: Counter[str] = Counter()
        self._finished = False
        self.lines: dict[str, IO[bytes]] = {}
        self.cells: dict[str, IO[bytes]] = {}
        self.sources: dict[str, str | None] = {}

    def _write(self, files: dict[str, IO[bytes]], data_type: str, record: list) -> None:
        if data_type not in files:
            files[data_type] = tempfile.TemporaryFile(dir=self.directory)
        files[data_type].write(json.dumps(record, separators=(",", ":")).encode() + b"\n")

    def line(self, line: Mapping[str, object]) -> None:
        key = line["key"]
        if not isinstance(key, dict) or not isinstance(key.get("data_type"), str):
            raise RebuildError("member_line", COVERAGE)
        method = line.get("method")
        if not isinstance(method, str):
            raise RebuildError("member_line", COVERAGE)
        record = [key.get("bucket"), line.get("source_readiness"), method]
        self._write(self.lines, key["data_type"], record)

    def listed(self, key: Mapping[str, object], method: str) -> bool:
        """Whether a coverage line of the package names this key with this method, marking
        the line matched. One data type's (hour, method) pairs are held at a time; the
        exporter's proof stream orders the effective hours by data type, then hour."""
        data_type = key.get("data_type")
        if not isinstance(data_type, str) or self._finished:
            return False
        if self._listed_type != data_type:
            if data_type in self._visited:
                # Never from the exporter's ordered stream: a type seen twice would count
                # its lines twice.
                raise RebuildError("rebuild_keys", COVERAGE)
            self._leave()
            self._listed_type = data_type
            self._visited.add(data_type)
            self._listed = {
                (bucket, listed): label
                for bucket, label, listed in self._records(self.lines.get(data_type))
            }
        pair = (key.get("bucket"), method)
        if pair not in self._listed:
            return False
        self._matched.add(pair)
        return True

    def _leave(self) -> None:
        for pair, label in self._listed.items():
            if pair not in self._matched:
                self._retired[label] += 1
        self._listed, self._matched = {}, set()

    def retired(self) -> Counter[str]:
        """Per label, the lines no effective candidate key matched (the hours whose cells all
        retired), once the comparison stream has passed every data type."""
        if not self._finished:
            self._leave()
            self._finished = True
            for data_type in sorted(self.lines.keys() - self._visited):
                for _bucket, label, _method in self._records(self.lines[data_type]):
                    self._retired[label] += 1
        return Counter(self._retired)

    def load(self, package: VerifiedPackage) -> None:
        for row in snapshot_rows(package, COVERAGE):
            first = row["first_counted"]
            record = [
                utc_timestamp(row["bucket"]),
                row["source_digest"],
                None if first is None else utc_timestamp(first),
                *(row[name] for name in _COUNTS),
            ]
            self._write(self.cells, row["data_type"], record)
        for row in snapshot_rows(package, "coverage_sources"):
            source = row["source"]
            self.sources[row["digest"]] = (
                source.data.decode() if isinstance(source, JsonText) else None
            )
        if self.cells.keys() - self.lines.keys():
            # A packaged cell no line lists: the lines do not describe the rows.
            raise RebuildError("snapshot_proof", COVERAGE)

    @staticmethod
    def _records(file: IO[bytes] | None) -> Iterator[list]:
        if file is None:
            return
        file.seek(0)
        for record in file:
            yield json.loads(record)

    def _cell(self, record: tuple) -> dict:
        digest, first, *counts = record
        return {
            "source_digest": digest,
            "first_counted": None if first is None else datetime.fromisoformat(first),
            **dict(zip(_COUNTS, counts, strict=True)),
            # Held (its source may be SQL NULL or JSON null) or missing.
            "has_source": digest in self.sources,
            "source": self.sources.get(digest),
        }

    def hours(self, context: object) -> Iterator[dict]:
        for data_type in sorted(self.lines):
            # One data type's cells, as compact tuples until their hour is proven.
            grouped: dict[str, list[tuple]] = {}
            for bucket, *record in self._records(self.cells.get(data_type)):
                grouped.setdefault(bucket, []).append(tuple(record))
            for bucket, label, _method in self._records(self.lines[data_type]):
                records = sorted(grouped.pop(bucket, ()), key=lambda record: record[0])
                yield {
                    "data_type": data_type,
                    "bucket": datetime.fromisoformat(bucket),
                    "_label": label,
                    "_context": context,
                    "_cells": [self._cell(record) for record in records],
                }
            if grouped:
                raise RebuildError("snapshot_proof", COVERAGE)

    def close(self) -> None:
        """Close every file, even when one close fails (a full disk), then report one fixed
        failure; closing again is harmless."""
        failed = False
        for file in (*self.lines.values(), *self.cells.values()):
            try:
                file.close()
            except OSError:
                failed = True
        self.closed = True
        if failed:
            raise RebuildError("temporary_files")


async def _coverage_rows(index: CoverageIndex, context: object) -> AsyncGenerator[dict, None]:
    for row in index.hours(context):
        yield row


async def snapshot_ledger(
    session: AsyncSession,
    package: VerifiedPackage,
    adapters: ReplayAdapters,
    context: object,
    coverage: CoverageIndex | None = None,
) -> ProofLedger:
    """Both proof members of every covered table, recomputed from the packaged rows.

    ``context`` is the providers' snapshot context, passed through to the cache adapter."""
    ledger = ProofLedger()
    proofs = RebuildProofs(session, adapters, {})
    for name in sorted(SNAPSHOT_TABLES & package.tables.keys()):
        rows = proofs.keys(Base.metadata.tables[name], _rows(package, name, context))
        async with aclosing(rows) as lines:
            async for line in lines:
                ledger.add(REBUILD_KEYS, await encoded_object(line))
    if coverage is not None and COVERAGE in package.tables:
        coverage.load(package)
        rows = proofs.keys(Base.metadata.tables[COVERAGE], _coverage_rows(coverage, context))
        async with aclosing(rows) as lines:
            async for line in lines:
                ledger.add(REBUILD_KEYS, await encoded_object(line))
    async for line in proofs.digests():
        ledger.add(DERIVED_DIGESTS, await encoded_object(line))
    return ledger


def check_snapshot(packaged: ProofLedger, rows: ProofLedger) -> Mapping[str, int]:
    """Every covered table's proof members say exactly what its packaged rows say."""
    for name in sorted(rows.digests):
        if name not in packaged.digests:
            continue
        same = (
            packaged.digests[name] == rows.digests[name]
            and packaged.lines[name] == rows.lines[name]
            and packaged.labelled.get(name, 0) == rows.labelled.get(name, 0)
            and packaged.limitations.get(name, {}) == rows.limitations.get(name, {})
        )
        if not same:
            raise RebuildError("snapshot_proof", name)
    return {name: rows.lines[name] for name in sorted(rows.digests) if name in packaged.digests}
