"""Part I's reader rule, run on the candidate after the comparison (see
``app/services/providers/package_reader_parity.py`` for its map).

What a reader serves from a cache must equal what the same reader returns through the
product's own raw read path, the one it takes when there is no cache; nothing here
reimplements a reader or a fill. Each ready hour is also held to the exporter's raw fallback
by its semantic hash, of which the low 64 bits are kept (not exact: a collision of those bits
would pass), which tells apart numbers a decoded comparison cannot (raw 1.0 against a
packet's 1.00000000000000001). Every effective coverage cell is bound to raw one by one
(``package_reader_parity.cells_bound_to_raw``). Boundary: stored state is not
trusted, the product's code is.
"""

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.cli import package_checks
from app.services.archive.package.encode import utc_timestamp
from app.services.archive.package.rebuild_contract import key_proof_hash
from app.services.archive.package.rebuild_normalized import ReadyKeys
from app.services.interpretation.google_daily_readers import read_steps
from app.services.interpretation.google_step_packets import packed_steps
from app.services.providers import package_reader_parity, package_replay_inputs
from app.services.providers.package_replay_inputs import hour_stop
from app.services.readers import (
    CalendarRead,
    DashboardSources,
    DashboardWindow,
    coverage_maintenance,
    heart_projection,
    step_packets,
)
from app.services.readers.current_heart import heart_rate_samples
from app.services.synchronization.coverage_types import Window
from app.services.synchronization.retrieval_coverage import CoverageLimit, presence

ReaderMismatch = package_reader_parity.ReaderMismatch
_UTC = ZoneInfo("UTC")
_INSTANT = timedelta(microseconds=1)


@dataclass(slots=True)
class Compared:
    counts: dict[str, int]

    def add(self, table: str) -> None:
        self.counts[table] = self.counts.get(table, 0) + 1


async def _hashed(
    session: AsyncSession, table: str, data_type: str, start: datetime, stored: int
) -> None:
    """The ready hour's semantic hash equals the exporter's raw fallback's (low 64 bits)."""
    readers = package_checks.CACHE_READERS
    key: dict[str, str] = {"bucket": utc_timestamp(start)}
    if table == "coverage_hours":
        key["data_type"] = data_type
        proof = await package_replay_inputs.raw_coverage_hour(session, data_type, start, readers)
    else:
        proof, _empty = await package_replay_inputs.raw_hour(session, table, start, readers)
    if not ReadyKeys.same(stored, key_proof_hash(key, proof)):
        raise ReaderMismatch(table)


async def _heart(session: AsyncSession, start: datetime) -> None:
    """The chart reader's samples of the hour from its packet against its raw path."""
    stop = hour_stop(start)
    sources = package_reader_parity.heart_sources()
    cached = await heart_projection.packets(session, start, stop, sources)
    served = None if cached is None else cached.get(start)
    if served is None:
        return  # not served from the packet: the reader reads raw itself
    if served != await heart_rate_samples(session, start, stop, sources):
        raise ReaderMismatch("google_heart_hours")


def _daily(reads: dict) -> list:
    """A step read's output, platform spelling included (not part of value equality)."""
    output = []
    for source, read in sorted(reads.items()):
        days = [
            (day, name, value.value, value.source, value.provider, value.reported_platform())
            for day, values in sorted(read.days.items())
            for name, value in sorted(values.items())
        ]
        output.append((source, days, read.step_hours))
    return output


async def _steps_read(
    session: AsyncSession, start: datetime, stop: datetime, *, packets: bool
) -> list | None:
    day = start.date()
    window = DashboardWindow(day, day, start, stop)
    calendar = CalendarRead(day, _UTC, DashboardSources())
    reads: dict = {}
    if packets:
        if not await packed_steps(session, window, reads, calendar):
            return None  # the packets cannot serve this window: the reader reads raw
    else:
        await read_steps(session, window, reads, calendar=calendar)
    return _daily(reads)


async def _steps(session: AsyncSession, start: datetime, stop: datetime) -> bool:
    """The daily step reader over ``[start, stop)`` from packets against its raw read; False
    when the packets do not serve the window."""
    served = await _steps_read(session, start, stop, packets=True)
    if served is None:
        return False
    if served != await _steps_read(session, start, stop, packets=False):
        raise ReaderMismatch("google_step_hours")
    return True


def _gaps(start: datetime, stop: datetime, rows: list[tuple[datetime, datetime]]):
    """The windows of ``[start, stop)`` no unpacked row reaches (a row ``[left, right]``
    reaches ``[a, b)`` when ``left < b`` and ``right >= a``, the gate's own test)."""
    cursor = start
    for left, right in rows:
        if left > cursor:
            yield cursor, min(left, stop)
        try:
            cursor = max(cursor, right + _INSTANT)
        except OverflowError:
            return
        if cursor >= stop:
            return
    if cursor < stop:
        yield cursor, stop


async def _by_design(session: AsyncSession, start: datetime) -> int:
    """An hour read raw by design: every shorter window the packet still serves."""
    stop = hour_stop(start)
    rows = await step_packets.unpacked_intervals(session, start, stop)
    return sum([await _steps(session, left, right) for left, right in _gaps(start, stop, rows)])


# The westernmost civil offset (Etc/GMT+12, UTC-12): its last representable day ends at
# 9999-12-31 12:00 UTC, the latest instant any coverage window can reach.
_WEST = ZoneInfo("Etc/GMT+12")


def _window(start: datetime, daily: bool) -> Window | None:
    """A coverage window holding the hour: its UTC day, or where that day's window cannot be
    formed (the calendar's last day), the westernmost zone's day that still reaches it. A
    daily type is read over whole UTC days whatever the zone (``presence``), so for it only
    the UTC day counts. None when no coverage window can reach the hour (9999-12-31 12:00
    UTC and later; for daily types, the whole of 9999-12-31)."""
    for zone in (_UTC,) if daily else (_UTC, _WEST):
        day = start.astimezone(zone).date()
        window = Window(day, day, day, zone)
        try:
            if window.start <= start < window.stop:
                return window
        except OverflowError:
            continue
    return None


async def _presence(session: AsyncSession, spec: Any, window: Window, *, cells: bool) -> Any:
    """The coverage reader's outcome for the window: its result, or the limit it reports
    (a matching limit on both paths is agreement on that read; the API cap stays)."""
    try:
        return await presence(session, spec, window, cells=cells)
    except CoverageLimit as limit:
        return ("coverage_limit", str(limit))


async def _coverage(session: AsyncSession, spec: Any, window: Window) -> None:
    """Presence of one coverage window from the hour cells against the raw path; a matching
    limit on both paths is agreement on that read. The per-cell binding check below holds
    every cell exactly, whatever the windows add up to."""
    served = await _presence(session, spec, window, cells=True)
    if served != await _presence(session, spec, window, cells=False):
        raise ReaderMismatch("coverage_hours")


async def _bindings(session: AsyncSession, data_types: Iterable[str], compared: Compared) -> None:
    """Every effective coverage cell of every type, including the hours no window reaches and
    the types no reader serves, against the raw rows (``cells_bound_to_raw``)."""
    readers = package_checks.CACHE_READERS
    # Every dictionary entry and every retired cell, used or not: no stored row unaccounted.
    if await coverage_maintenance.dictionary_mismatch(session):
        raise ReaderMismatch("coverage_sources")
    if not await package_reader_parity.retired_cells_clean(session):
        raise ReaderMismatch("coverage_hours")
    for data_type in sorted(set(data_types)):
        checked = await package_reader_parity.cells_bound_to_raw(session, data_type, readers)
        if checked is None:
            raise ReaderMismatch("coverage_hours")
        compared.counts["coverage_cells"] = compared.counts.get("coverage_cells", 0) + checked


async def _coverages(
    session: AsyncSession,
    hours: list[tuple[str, datetime]],
    extras: Iterable[str],
    compared: Compared,
) -> None:
    """Every coverage window reaching a ready hour, once. A type is read as the coverage
    reader resolves it (``supported_data_types`` with the configured extras, through
    ``package_reader_parity.coverage_types``); a type it does not serve, or an hour no window
    reaches, is counted unread there (the binding check and the hour hash, 64 bits kept,
    still hold it)."""
    types = package_reader_parity.coverage_types(extras)
    windows: dict[tuple[str, str, date], tuple[Window, list[datetime]]] = {}
    for data_type, start in hours:
        resolved = types.get(data_type)
        window = None if resolved is None else _window(start, resolved.daily)
        if window is None:
            compared.add("coverage_unread_hours")
            continue
        key = (data_type, str(window.zone), window.first)
        windows.setdefault(key, (window, []))[1].append(start)
    for (data_type, _zone, _day), (window, _starts) in sorted(windows.items()):
        await _coverage(session, types[data_type].spec, window)
        compared.add("coverage_windows")


async def readers_match_raw(
    session: AsyncSession,
    ready: ReadyKeys,
    by_design: Iterable[datetime],
    *,
    hours: bool,
    extras: Iterable[str] = (),
) -> dict[str, int]:
    """Every ready hour (hash, 64 bits kept, and reader), every step hour read raw by design (its
    shorter windows) and every ready canonical day; ``hours`` where the caches exist;
    ``extras``: the installation's configured extra types."""
    compared = Compared({})
    readers = package_checks.CACHE_READERS
    coverage: list[tuple[str, datetime]] = []
    for table, data_type, start, stored in ready.hour_keys() if hours else iter(()):
        await _hashed(session, table, data_type, start, stored)
        if table == "google_heart_hours":
            await _heart(session, start)
        elif table == "google_step_hours":
            await _steps(session, start, hour_stop(start))
        else:
            coverage.append((data_type, start))
        compared.add(table)
    await _coverages(session, coverage, extras, compared)
    if hours:
        projected = await coverage_maintenance.projected_types(session)
        types = await package_reader_parity.cell_types(session, projected)
        await _bindings(session, types, compared)
    for start in by_design if hours else ():
        if await _by_design(session, start):
            compared.add("step_shorter_windows")
    for day, zone in ready.day_keys(readers.day_method):
        if not await package_reader_parity.day_matches_fresh(session, day, zone, readers):
            raise ReaderMismatch("derived_days")
        compared.add("derived_days")
    return compared.counts


def hours_from_keys(keys: Iterable[str]) -> Iterator[datetime]:
    """The hour starts of settled step keys (sorted JSON keys with a bucket)."""
    for key in keys:
        yield datetime.fromisoformat(json.loads(key)["bucket"]).astimezone(UTC)


__all__ = ["ReaderMismatch", "hours_from_keys", "readers_match_raw"]
