"""Part I's reader rule: after the rebuild, what a reader serves from a derived table equals
what the same reader returns from the raw records through the product's own raw read path
(the one it takes when there is no cache), compared at the reader's output. The rule runs in
``app/cli/package_reader_rule.py``; this module holds its map, the day comparison and what
the rule needs from the models and the data type registry, which the CLI layer may not import
(the heart reader's sources, the coverage reader's types).

Boundary (stored state or code): the rebuild does not trust stored state and
verifies it against the packaged raw rows through the product's own readers; it does trust
the product's code: a defect in a shared function present identically at export and at
rebuild is a product defect, for that function's own tests.

``VERIFICATION`` states, for every derived table of the package catalogue, how it is verified
against raw or why that does not apply; a table without an entry fails its test.
"""

import json
from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import ColumnElement, Text, and_, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.normalization import canonical_json, payload_hash
from app.core.timeutil import as_utc
from app.google_health.data_types import DataTypeSpec, RecordKind, supported_data_types
from app.models.coverage_projection import CoverageHour, CoverageSource
from app.models.derived import DerivedDay
from app.models.health import HeartRate
from app.services.readers import DashboardSources

from .package_replay_inputs import CacheReaders


@dataclass(frozen=True, slots=True)
class Verification:
    """How one derived table is verified against the raw records after the rebuild."""

    reader_parity: bool  # compared here, reader output from the cache against raw
    how: str


_NORMALIZED = Verification(
    False,
    "no cache and no distinct raw read path: readers serve the rows themselves. The rebuild "
    "writes each row in this run from its raw row with the ingestion normalizer, whose "
    "code is trusted (boundary); compared with the package by value. Sole measurements of a "
    "package without derived data are restored, reported apart as kept_rows, and their "
    "whether to publish them is decided apart from the rebuild",
)
VERIFICATION: Mapping[str, Verification] = {
    "google_heart_hours": Verification(
        True,
        "heart chart reader: every ready hour's samples from its packet "
        "(heart_projection.packets) against the reader's raw path for the same hour "
        "(current_heart.heart_rate_samples); also the semantic hash (low 64 bits kept) against the "
        "exporter's raw fallback",
    ),
    "google_step_hours": Verification(
        True,
        "step daily reader: every ready hour read from packets (packed_steps) against the "
        "raw read (read_steps) of the same window, and for an hour read raw by design every "
        "shorter window the packet still serves; also the semantic hash (low 64 bits kept) "
        "against the exporter's raw fallback",
    ),
    "coverage_hours": Verification(
        True,
        "every effective cell of every type, in every hour (read or unread), bound to raw: "
        "the same hours and, per hour, exactly the same digests with the same four class "
        "counts, first counted time and the fingerprint the reader serves for the source its "
        "dictionary entry resolves to (cells_bound_to_raw, against coverage_contents over the "
        "restored rows); independent of windows, zones and the reader's limit. In addition, "
        "the coverage reader itself (retrieval_coverage.presence) from the hour cells against "
        "its raw path, for every window reaching a ready hour (its UTC day, or the "
        "westernmost zone's day for the last UTC day; daily types only over UTC days), a "
        "matching limit being agreement; and every ready hour's semantic hash (64 bits "
        "kept) against the exporter's raw fallback. Hours no window reaches and types no "
        "reader serves are counted unread for the reader step only",
    ),
    "coverage_sources": Verification(
        False,
        "dictionary, read only through coverage_hours: every entry an effective cell refers "
        "to is resolved and fingerprinted there as the reader serves it",
    ),
    "derived_days": Verification(
        True,
        "derived_range: every ready canonical day's stored result against canonical_day, "
        "the build derived_range itself falls back to, computed afresh for its day and zone "
        "(as stored); days of another method are retained, not rebuilt",
    ),
    "garmin_tracks": Verification(
        False,
        "no reader has a raw read path: every current pack, listed or filled, is derived "
        "again from its retained file and compared (cache_content / unverified_fill), the "
        "exact current set is required (route_set); file lineage is not established by the rebuild",
    ),
    "garmin_track_sessions": Verification(
        False,
        "as garmin_tracks: workout links derived in this run from the retained uploads, the "
        "exact set required (route_set)",
    ),
    "plugin_projection_outputs": Verification(
        False,
        "owned by part J (the plugin replay hook); a package holding them is refused "
        "without it (plugin_replay_required)",
    ),
    **dict.fromkeys(
        (
            "active_zone_minutes",
            "distance",
            "energy_expenditure",
            "exercise_sessions",
            "heart_rate",
            "heart_rate_variability",
            "oxygen_saturation",
            "respiratory_rate",
            "resting_heart_rate",
            "scalar_metrics",
            "sleep_sessions",
            "steps",
            "temperature",
            "vo2_max",
            "weight",
        ),
        _NORMALIZED,
    ),
}


class ReaderMismatch(Exception):
    """A cache the readers would serve differently from the raw records (a table name)."""


def heart_sources() -> ColumnElement[bool]:
    """The rows the heart chart reader shows (``DashboardSources().normalized``), on both of
    its paths: from the hour packets and raw."""
    return DashboardSources().normalized(HeartRate, "heart-rate")


@dataclass(frozen=True, slots=True)
class CoverageType:
    """A type as the coverage reader resolves it; ``daily``: read over whole UTC days whatever
    the zone (``presence``)."""

    spec: DataTypeSpec
    daily: bool


def coverage_types(extras: Iterable[str]) -> dict[str, CoverageType]:
    """The types the coverage reader serves: ``supported_data_types`` with the installation's
    configured extra types."""
    return {
        name: CoverageType(spec, spec.kind == RecordKind.daily)
        for name, spec in supported_data_types(list(extras)).items()
    }


async def day_matches_fresh(
    session: AsyncSession, day: date, zone: str, readers: CacheReaders
) -> bool:
    """A ready canonical day's stored result is what canonical_day (the build derived_range
    falls back to) computes afresh, as the build stores it."""
    stored = await session.scalar(
        select(DerivedDay.result).where(
            DerivedDay.day == day,
            DerivedDay.timezone == zone,
            DerivedDay.method == readers.day_method,
        )
    )
    # As stored: the build serialises its result with the column's JSON encoder.
    fresh = json.loads(json.dumps(await readers.canonical_day(session, day, zone)))
    return canonical_json(stored) == canonical_json(fresh)


# Rows a coverage binding check streams per batch (one hour's cells are held at a time).
CELL_BATCH = 1000
_COUNTS = ("counted", "quarantined", "source_deleted", "superseded")
_MISSING = "missing"  # a cell whose digest the dictionary does not hold (the reader refuses it)


def _fingerprint(text: str | None) -> str:
    """The reader's source fingerprint (``stream_of``: ``payload_hash`` of the decoded source);
    SQL NULL and JSON null both decode to None, as in the reader."""
    return payload_hash(None if text is None else json.loads(text))


def _cell(row: Any, digest: str, fingerprint: str) -> tuple:
    first = row.first_counted
    counts = tuple(int(getattr(row, name)) for name in _COUNTS)
    moment = None if first is None else as_utc(first).isoformat(timespec="microseconds")
    return getattr(row, digest), (counts, moment, fingerprint)


async def _hours(session: AsyncSession, statement: Any, held: bool) -> AsyncGenerator[tuple]:
    """(hour, {digest: (classes, first counted, fingerprint)}) in hour order, one hour held."""
    rows = await session.stream(statement.execution_options(yield_per=CELL_BATCH))
    bucket, cells = None, {}
    try:
        async for row in rows:
            moment = as_utc(row.bucket)
            if moment != bucket and bucket is not None:
                yield bucket, cells
                cells = {}
            bucket = moment
            if held:
                fingerprint = _fingerprint(row.source) if row.held else _MISSING
                key, value = _cell(row, "source_digest", fingerprint)
            else:
                key, value = _cell(row, "digest", _fingerprint(row.source))
            cells[key] = value
        if bucket is not None:
            yield bucket, cells
    finally:
        await rows.close()


def _held_cells(data_type: str):
    """The candidate's effective cells of a type with what their dictionary entry resolves to."""
    cell, entry = CoverageHour, CoverageSource
    # Each count on its own: +1/-1 or a negative count is no retired cell.
    effective = or_(*(getattr(cell, name) != 0 for name in _COUNTS))
    return (
        select(
            cell.bucket,
            cell.source_digest,
            *(getattr(cell, name) for name in _COUNTS),
            cell.first_counted,
            entry.digest.is_not(None).label("held"),
            sql_cast(entry.source, Text).label("source"),
        )
        .outerjoin(entry, entry.digest == cell.source_digest)
        .where(cell.data_type == data_type, effective)
        .order_by(cell.bucket)
    )


async def cells_bound_to_raw(
    session: AsyncSession, data_type: str, readers: CacheReaders
) -> int | None:
    """Every effective cell of the type, whatever its hour or readiness, against the raw rows:
    the same hours, and in each hour exactly the same digests, each with the same four class
    counts, first counted time and the fingerprint the reader serves for its source (from the
    candidate's dictionary entry; from the raw source the digest names). The raw side is the
    product's own cell calculation (``coverage_contents``) over the restored rows. Two
    streams, ``CELL_BATCH`` rows a fetch, one hour held per side. Returns the cells checked,
    or None at the first difference."""
    contents = readers.coverage_contents(data_type, [(None, None)]).subquery()
    raw = select(contents).order_by(contents.c.bucket)
    checked = 0
    held = _hours(session, _held_cells(data_type), True)
    async with aclosing(held) as candidate, aclosing(_hours(session, raw, False)) as restored:
        while True:
            left = await anext(candidate, None)
            right = await anext(restored, None)
            if left != right:
                return None
            if left is None:
                return checked
            checked += len(left[1])
            left = right = None  # one hour held per side, not two while the next is fetched


async def cell_types(session: AsyncSession, projected: Iterable[str]) -> list[str]:
    """Every type with a coverage cell on the candidate or a projected raw row (``projected``:
    ``coverage_maintenance.projected_types``)."""
    held = await session.scalars(select(CoverageHour.data_type).distinct())
    return sorted({*held, *projected})


async def retired_cells_clean(session: AsyncSession) -> bool:
    """Every cell that no reader reads (all four counts zero) is retired as the fill retires
    one: with no first counted time."""
    cell = CoverageHour
    retired = and_(*(getattr(cell, name) == 0 for name in _COUNTS))
    stray = select(1).where(retired, cell.first_counted.is_not(None)).limit(1)
    return not await session.scalar(stray)
