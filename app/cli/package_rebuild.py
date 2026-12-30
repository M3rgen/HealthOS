"""Compose part I: rebuild core derived state on the private candidate, then compare it.

Runs inside H2's handoff (``package_load.loaded_candidate``), before K appends a receipt or
publishes. Order: read the package's proofs, regenerate normalized rows from the restored raw
records (Google and FIT records; Apple and native Garmin records when the package carried
derived snapshots, see below), let J add its host projection and sample rows, apply the
package's quarantine decisions, rebuild FIT tracks, fill the heart, step and coverage
projections until each reports ready, build every registered canonical day, and compare the
candidate's rebuild keys and semantic digests, recomputed by the exporter's own proof path,
with the package's. Nothing derived is copied from the package.

With ``--no-derived`` the package keeps every normalized row that cannot be replayed from a
raw record as a sole measurement, and H2 restores it exactly: all Apple and native Garmin rows,
and any Google or FIT row the normalizer no longer reproduces. The rebuild never overwrites a
restored row; it only fills the rows the package left out.

Not a registered command: K composes it with publication.
"""

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType

import psycopg
from psycopg import sql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.cli import package_checks, package_reader_rule
from app.cli.package_load import LoadedCandidate, head_parity
from app.core.config import get_settings
from app.services.archive.package.admission import VerifiedPackage
from app.services.archive.package.catalog import TABLE_CATALOG, TableClass
from app.services.archive.package.encode import utc_timestamp
from app.services.archive.package.export import ExportOptions, derived_proofs
from app.services.archive.package.load import LoadError, TableReadback, candidate_identity
from app.services.archive.package.options import QUARANTINE_MEMBER
from app.services.archive.package.rebuild_contract import (
    DERIVED_DIGESTS,
    PLUGIN_INPUTS,
    REBUILD_KEYS,
    SAMPLE_RECIPE,
    ReplayAdapters,
    key_proof_hash,
    row_proof_hash,
)
from app.services.archive.package.rebuild_normalized import (
    NORMALIZED,
    EffectiveKeys,
    Fill,
    FillObserver,
    ProjectionProbes,
    ProofLedger,
    QuarantineMark,
    QuarantineResult,
    RawRebuild,
    ReadyKeys,
    RebuildError,
    TableOutcome,
    account_labels,
    apply_quarantine,
    compare_proofs,
    confirm_refreshes,
    held_while,
    hour_differences,
    jsonl_objects,
    ledger_from_rows,
    materialise_hours,
    omitted_rows,
    projected_types,
    projection_marks,
    provider_rows,
    quarantine_mark,
    rebuild_raw_measurements,
    table_counts,
    unknown_provider,
    unmatched_links,
    without_fills,
)
from app.services.archive.package.rebuild_snapshot import (
    CoverageIndex,
    check_snapshot,
    snapshot_ledger,
)
from app.services.interpretation import canonical_daily, derived
from app.services.providers import (
    apple_normalize,
    garmin_bounded,
    garmin_tracks,
    package_replay,
    package_replay_inputs,
)
from app.services.readers import (
    coverage_maintenance,
    heart_fill,
    heart_maintenance,
    step_maintenance,
    step_packets,
)
from scripts import verify_package as wire
from scripts.package_candidate import PRIVATE_LOGGING, owner_connection
from scripts.package_target import TargetRefusal

type Sessions = async_sessionmaker[AsyncSession]
type PluginReplay = Callable[[Sessions], Awaitable[package_replay.ReplayResult | None]]


STEP_TABLE = "google_step_hours"


def cache_readers() -> package_replay_inputs.CacheReaders:
    """The exporter's cache readers: the single instance its proofs were computed with."""
    return package_checks.CACHE_READERS


# The readers' own readiness checks, not a second implementation of them.
PROBES = ProjectionProbes(
    heart_ready=heart_maintenance.fill_is_ready,
    steps_ready=step_maintenance.fill_is_ready,
    coverage_ready=coverage_maintenance.fill_is_ready,
    step_dirty=step_packets.dirty,
)
# A pass that changes nothing this many times in a row means the projection is stuck.
IDLE_ROUNDS = 3
MAX_ROUNDS = 100_000
_ENGINE_NAME = "healthos_package_rebuild"
_PRIVATE_LOGGERS = (
    f"sqlalchemy.engine.Engine.{_ENGINE_NAME}",
    f"sqlalchemy.pool.impl.NullPool.{_ENGINE_NAME}",
)
# Operational projection queues and cursors the rebuild and its triggers maintain.
PROJECTION_STATE = (
    "coverage_dirty",
    "coverage_projection_state",
    "derived_day_pending",
    "google_heart_pending",
    "google_heart_projection_state",
    "google_step_pending",
    "google_step_projection_state",
    "google_summary_discordant_days",
)
# Cache tables unchanged triggers may already have touched while H2 inserted raw rows.
_TRIGGER_TOUCHED = frozenset({"derived_days", "google_heart_hours", "google_step_hours"})


@dataclass(frozen=True, slots=True)
class RebuildOptions:
    # This installation's Garmin device label (``garmin_device_name``), as its own normalizer
    # uses it. Only used when the package carried derived snapshots.
    device: str
    # J: host projection replay and sample regeneration, run before quarantine and the
    # projections. Required whenever the package carries plugin or sample inputs;
    # ``rebuild_candidate`` supplies part J's (``replay_from``) when it is left unset.
    plugin_replay: PluginReplay | None = None
    # This installation's configured extra data types (``extra_data_types``), as its ingestion
    # and readers know them; None reads them from its settings.
    extra_data_types: tuple[str, ...] | None = None

    def extras(self) -> tuple[str, ...]:
        if self.extra_data_types is not None:
            return self.extra_data_types
        return tuple(get_settings().extra_data_types)


@dataclass(frozen=True, slots=True)
class PackageProofs:
    """What I reads from the pinned package before writing anything."""

    derived: bool
    omit_location: bool
    ledger: ProofLedger
    days: tuple[tuple[date, str, str], ...]
    replay_rows: int
    # The pinned package, with derived snapshots only: its proof members are held to its rows.
    snapshots: VerifiedPackage | None = None
    # Its coverage lines, indexed while they were read (``read_proofs``, both modes).
    coverage: CoverageIndex | None = None

    def close(self) -> None:
        """Remove the coverage index's temporary files (idempotent)."""
        if self.coverage is not None:
            self.coverage.close()


@dataclass(frozen=True, slots=True)
class RebuildReport:
    """What the rebuild established, table by table.

    A report with any table's ``labels_unverified``, ``lines_unverified`` or
    ``shorter_reads_unverified`` above zero, with hours filled without a source line
    (``prefilled``), or with retained uploads that do not read or parse
    (``unreadable_uploads``, ``unparsed_uploads``), is a **partial verification**: those were
    counted, not checked, and
    part K must surface that before any receipt. A report that is not partial still does not
    establish complete reader parity for every window. Authenticity is not established here
    at all: a package rewritten together with its checksums and manifest digest restores as
    self-consistent; only the owner's separately kept manifest digest, supplied and matching,
    establishes it.
    """

    raw: RawRebuild
    providers: Mapping[str, int]
    quarantine: QuarantineResult
    tracks: int
    days: int
    tables: Mapping[str, TableOutcome]
    # Keys per table whose package proofs were recomputed from the packaged rows.
    snapshot: Mapping[str, int] = MappingProxyType({})
    # FIT route packs and workout links derived from retained files the package did not list.
    filled: Mapping[str, int] = MappingProxyType({})
    # Heart and step hours the package lists that this candidate had not touched, built here.
    materialised: Mapping[str, int] = MappingProxyType({})
    # Hours only this candidate holds, proven empty from the raw rows and left out.
    empty_unlisted: Mapping[str, int] = MappingProxyType({})
    # Workout links checked against their retained file but matching no workout row: the file's
    # lineage to the workout is not established here (part K).
    unmatched_links: int = 0
    # Retained manual uploads that do not parse: their workout links cannot be derived.
    unparsed_uploads: int = 0
    # Non-empty hours only the candidate holds (an archive exported before its first fill),
    # equal to the raw fallback: counted, the source's cache state for them unverified.
    prefilled: Mapping[str, int] = MappingProxyType({})
    # Retained manual uploads whose bytes do not read (size, encoding, digest): neither their
    # route pack nor their links can be derived; counted apart from parse failures.
    unreadable_uploads: int = 0
    # Ready heart, step and coverage hours whose content was checked against the raw records.
    raw_checked: Mapping[str, int] = MappingProxyType({})
    # Part J: recorded plugin decisions reproduced through the host's projection path (the
    # plugin's algorithm was not run again) and sample rows regenerated; None when the replay
    # step was not part J's.
    replayed: package_replay.ReplayResult | None = None

    @property
    def partially_verified(self) -> bool:
        """True when some table's labels or lines were counted rather than checked."""
        return any(
            outcome.labels_unverified
            or outcome.lines_unverified
            or outcome.shorter_reads_unverified
            for outcome in self.tables.values()
        ) or bool(self.unparsed_uploads or self.unreadable_uploads or self.prefilled)


@dataclass(frozen=True, slots=True)
class HourReconciliation:
    built: dict[str, int]
    # Per hour table, each hour only the candidate holds: its raw-fallback hash and whether
    # the raw rows leave it empty.
    unlisted: dict[str, dict[str, tuple[int, bool]]]

    def counts(self, empty: bool) -> dict[str, int]:
        found = {
            table: sum(1 for _hash, blank in hours.values() if blank == empty)
            for table, hours in self.unlisted.items()
        }
        return {table: count for table, count in found.items() if count}


def plugin_input_lines(blocks: Iterable[bytes], scratch: Path | None) -> Iterator[dict]:
    """Plugin projection input lines read as the standalone verifier reads them: a line past
    one block is spooled to a private file in ``scratch``, its metadata and its ``values``
    bounded separately (``METADATA_BYTES``; the API-1 projection budget). The generic proof
    reader's single line limit cannot hold a v1 line carrying an API-1-sized value beside its
    binding, so where that line fell in an inflate block would decide whether it was read."""
    try:
        for line, size in wire._lines(blocks, scratch):
            yield wire._auxiliary_value(wire.JsonRow(line, size, scratch), wire.PLUGIN_INPUTS)
    except wire.VerificationError:
        raise RebuildError("member_line") from None


def _lines(package: VerifiedPackage, name: str) -> Iterator[dict]:
    """Every line of a check member, across all of its verified parts, in order (plugin
    inputs through ``plugin_input_lines``, for counting and replay alike)."""
    parts = package.parts(name)
    if not parts:
        raise RebuildError("member_line")
    for part in parts:
        try:
            with package.member(part) as blocks:
                if name == PLUGIN_INPUTS:
                    yield from plugin_input_lines(blocks, package.scratch)
                else:
                    yield from jsonl_objects(blocks)
        except KeyError:
            raise RebuildError("member_line") from None


type Lines = Callable[[str], Iterator[dict]]


def proofs_from(
    lines: Lines, *, derived: bool, omit_location: bool, scratch: Path | None = None
) -> PackageProofs:
    """Read the package's proof members through ``lines`` (one decoded object per line).

    The coverage lines are indexed on the way (in ``scratch``, anonymous files): every
    effective rebuilt coverage hour is matched to one, in both package modes."""
    coverage = CoverageIndex(scratch)
    try:
        return _proofs_from(lines, derived, omit_location, coverage)
    except BaseException:
        coverage.close()
        raise


def _proofs_from(
    lines: Lines, derived: bool, omit_location: bool, coverage: CoverageIndex
) -> PackageProofs:
    ledger = ProofLedger()
    days = []
    for member in (REBUILD_KEYS, DERIVED_DIGESTS):
        for line in lines(member):
            ledger.add(member, line)
            if member == REBUILD_KEYS and line["table"] == "coverage_hours":
                coverage.line(line)
            if member == REBUILD_KEYS and line["table"] == "derived_days":
                key = line["key"]
                try:
                    days.append(
                        (date.fromisoformat(key["day"]), str(key["timezone"]), line["method"])
                    )
                except (KeyError, TypeError, ValueError):
                    raise RebuildError("member_line") from None
    replay = sum(1 for name in (PLUGIN_INPUTS, SAMPLE_RECIPE) for _ in lines(name))
    return PackageProofs(derived, omit_location, ledger, tuple(days), replay, coverage=coverage)


def read_proofs(package: VerifiedPackage) -> PackageProofs:
    scope = package.comparison
    proofs = proofs_from(
        partial(_lines, package),
        derived=scope.derived,
        omit_location=scope.omit_location,
        scratch=package.scratch,
    )
    # With derived snapshots the coverage index also groups the packaged cells.
    return replace(proofs, snapshots=package if scope.derived else None)


def quarantine_marks(lines: Lines) -> Iterator[QuarantineMark]:
    for line in lines(QUARANTINE_MEMBER):
        yield quarantine_mark(line)


def replay_from(lines: Lines) -> PluginReplay:
    """Part J's replay step over the package's two recipe members (every verified part):
    recorded plugin outputs and sample rows, written through the host's own paths."""

    async def replay(sessions: Sessions) -> package_replay.ReplayResult:
        return await package_replay.replay_package(
            sessions, lines(PLUGIN_INPUTS), lines(SAMPLE_RECIPE)
        )

    return replay


# --- The rebuild, on any session factory ------------------------------------------------------


async def _require_empty(sessions: Sessions, proofs: PackageProofs) -> None:
    """Derived tables start empty, except sole measurements of a ``--no-derived`` package and
    the work rows unchanged invalidation triggers write while raw rows are inserted; every
    restored sole measurement comes from a provider this release reads or replays."""
    names = [
        name
        for name, spec in TABLE_CATALOG.items()
        if spec.category == TableClass.DERIVED
        and name not in _TRIGGER_TOUCHED
        and (proofs.derived or name not in NORMALIZED)
    ]
    async with sessions() as session:
        counts = await table_counts(session, sorted(names))
        # A restored sole measurement this release can neither read nor replay.
        unknown = await unknown_provider(session)
    for name, count in sorted(counts.items()):
        if count:
            raise RebuildError("not_empty", name)
    if unknown is not None:
        raise RebuildError(*unknown)


async def _providers(sessions: Sessions, proofs: PackageProofs, device: str) -> dict[str, int]:
    """Apple and native Garmin rows. With ``--no-derived`` the package kept all of them as sole
    measurements and H2 restored them: counted, not rebuilt. Otherwise ``_require_empty``
    proved the tables empty and both normalizers run, Apple one transaction per page."""
    if not proofs.derived:
        async with sessions() as session:
            restored = await provider_rows(session, ("APPLE", "GARMIN"))
        return {"apple_restored": restored["APPLE"], "garmin_restored": restored["GARMIN"]}
    apple = await apple_normalize.rebuild_values(sessions)
    garmin = await garmin_bounded.rebuild_values(sessions, device=device)
    return {
        "apple": apple.inserted + apple.updated + apple.unchanged,
        "garmin": garmin.inserted + garmin.updated + garmin.unchanged,
    }


async def _pass(sessions: Sessions) -> None:
    if not await heart_maintenance.fill_is_ready(sessions):
        await heart_maintenance.backfill_heart_hours(sessions)
    await heart_maintenance.refresh_heart_hours(sessions, limit=168)
    await step_maintenance.refresh_step_hours(sessions, limit=168)
    await coverage_maintenance.refresh_coverage_hours(sessions)


async def _projections(sessions: Sessions) -> None:
    """Run the maintenance passes until every cursor is ready, every queue is empty and one
    more pass changes nothing. A zero return alone is not readiness; passes that change no
    cursor or queue are a failure, not success."""
    async with sessions() as session:
        # Packets and cells exist where their triggers do (PostgreSQL).
        available = await step_maintenance.available(session)
    if not available:
        return
    types = await projected_types(sessions)
    previous, idle = None, 0
    for _ in range(MAX_ROUNDS):
        await _pass(sessions)
        marks = await projection_marks(sessions, PROBES, types)
        if marks == previous:
            if marks.ready():
                return
            idle += 1
            if idle >= IDLE_ROUNDS:
                break
        else:
            idle = 0
        previous = marks
    raise RebuildError("projection_not_ready", previous.unready() if previous else None)


async def _days(sessions: Sessions, proofs: PackageProofs) -> int:
    """Build every registered canonical day; other methods stay limitations for the compare."""
    built = 0
    for day, timezone, method in proofs.days:
        if method != canonical_daily.METHOD:
            continue
        for _ in range(IDLE_ROUNDS):
            async with sessions.begin() as session:
                result = await derived.rebuild_day(session, day, timezone)
            if result["state"] != "stale":
                built += 1
                break
        else:
            raise RebuildError("cache_not_ready", "derived_days")
    return built


async def _snapshot(
    sessions: Sessions, proofs: PackageProofs
) -> tuple[dict[str, int], package_replay_inputs.SnapshotContext | None]:
    """With derived snapshots, the package's proofs must say what its own rows say. Returns
    the keys recomputed per table and what the rows and the evidence force (the stale labels,
    and the retired keys among them)."""
    if proofs.snapshots is None:
        return {}, None
    adapters = package_replay_inputs.snapshot_adapters(cache_readers())
    context = package_replay_inputs.SnapshotContext(dict(proofs.ledger.ready_from))
    try:
        async with sessions() as session:
            rows = await snapshot_ledger(
                session, proofs.snapshots, adapters, context, proofs.coverage
            )
    finally:
        if proofs.coverage is not None:
            proofs.coverage.close()
    return dict(check_snapshot(proofs.ledger, rows)), context


async def _reconcile_hours(sessions: Sessions, proofs: PackageProofs) -> HourReconciliation:
    """Heart and step hours whose cache history differs between source and candidate.

    An hour only the package lists (a packet left empty after its only point moved) is built
    on this candidate from the restored raw rows, then compared like every other. An hour only
    the candidate holds (the source had no packet or marker yet: an archive upgraded with data
    and exported before its first fill, or an empty hour) is taken out of the comparison only
    if its packet gives what the raw rows give, checked by its hash; anything else is
    ``unlisted_cache``. A non-empty one is counted as prefilled: the source's cache state for
    it is unverified."""
    async with sessions() as session:
        if not await step_maintenance.available(session):
            return HourReconciliation({}, {})
    differences = await hour_differences(sessions, proofs.ledger)
    built = {table: len(only) for table, (only, _) in differences.items() if only}
    for table, (source_only, _) in differences.items():
        await materialise_hours(sessions, table, source_only)
    if built:
        await _projections(sessions)
    unlisted: dict[str, dict[str, tuple[int, bool]]] = {}
    readers = cache_readers()
    async with sessions() as session:
        for table, (_, target_only) in differences.items():
            for hour in target_only:
                proof, empty = await package_replay_inputs.raw_hour(session, table, hour, readers)
                key = {"bucket": utc_timestamp(hour)}
                unlisted.setdefault(table, {})[key["bucket"]] = (key_proof_hash(key, proof), empty)
    return HourReconciliation(built, unlisted)


async def _unlisted_coverage(session: AsyncSession, items: list[Fill]) -> int:
    """Effective coverage hours the package does not list (exported before the first fill):
    each must be ready and equal the readers' raw fallback, else ``rebuild_keys``."""
    if items and not await coverage_maintenance.available(session):
        # No raw coverage fallback on this engine (cells exist on PostgreSQL only): an
        # unlisted key cannot be checked, so it is refused.
        raise RebuildError("rebuild_keys", "coverage_hours")
    readers = cache_readers()
    for item in items:
        hour = datetime.fromisoformat(str(item.key["bucket"]))
        data_type = str(item.key["data_type"])
        proof = await package_replay_inputs.raw_coverage_hour(session, data_type, hour, readers)
        if item.readiness != "ready" or key_proof_hash(dict(item.key), proof) != item.hashed:
            raise RebuildError("rebuild_keys", "coverage_hours")
    return len(items)


@dataclass(frozen=True, slots=True)
class Compared:
    tables: Mapping[str, TableOutcome]
    filled: dict[str, int]
    settled: dict[str, set[str]]
    # Retained manual uploads (bytes that do not read, workouts that do not parse).
    uploads: tuple[int, int]
    prefilled: dict[str, int]
    raw_checked: dict[str, int]


async def _caches_complete(session: AsyncSession, effective: EffectiveKeys) -> None:
    """Every hour the restored raw records fill is on the candidate: a heart packet for each
    hour holding a heart record, a step packet for each hour a packable step touches, and an
    effective coverage hour for each hour whose raw cells hold a record (exactly that set).
    Derived from the raw records, not from the package's lines or the candidate's caches, so
    an hour the package does not list (exported before the first fill) and the candidate
    lost or retired is not passed over. PostgreSQL only, where the caches exist."""
    if not await step_maintenance.available(session):
        return
    if await heart_fill.packet_missing(session):
        raise RebuildError("incomplete_cache", "google_heart_hours")
    if await step_maintenance.packet_missing(session):
        raise RebuildError("incomplete_cache", "google_step_hours")
    found = EffectiveKeys()
    for data_type in await coverage_maintenance.projected_types(session):
        buckets = await session.stream_scalars(
            coverage_maintenance.effective_hours(data_type).execution_options(yield_per=1000)
        )
        try:
            async for bucket in buckets:
                found.add(data_type, utc_timestamp(bucket))
        finally:
            await buckets.close()
    if (found.count, found.total) != (effective.count, effective.total):
        raise RebuildError("incomplete_cache", "coverage_hours")


async def _readers_match_raw(
    session: AsyncSession,
    ready: ReadyKeys,
    by_design: Iterable[datetime],
    extras: tuple[str, ...],
) -> dict[str, int]:
    """The reader rule (``package_reader_rule``): every ready hour and canonical day the
    candidate would serve, listed or not, and every step hour read raw by design, as its
    readers' raw read paths give them; a difference is ``cache_content``. Hours where the
    caches exist (PostgreSQL), days on every engine. Returns what was compared."""
    hours = await step_maintenance.available(session)
    try:
        return await package_reader_rule.readers_match_raw(
            session, ready, by_design, hours=hours, extras=extras
        )
    except package_reader_rule.ReaderMismatch as error:
        raise RebuildError("cache_content", str(error)) from None


async def _routes_complete(session: AsyncSession) -> garmin_tracks.ExpectedRoutes:
    """The candidate holds exactly the current route packs and workout links its retained
    files call for: a fill that failed or was lost is missing, not merely unchecked. Returns
    the expectation, with the uploads whose bytes do not read and those that do not parse
    (what they would derive is unknown: counted, not refused)."""
    expected = await garmin_tracks.expected_routes(session)
    packs, links = await garmin_tracks.held_routes(session)
    if packs != expected.packs:
        raise RebuildError("route_set", "garmin_tracks")
    if links != expected.links:
        raise RebuildError("route_set", "garmin_track_sessions")
    return expected


async def _compare(
    sessions: Sessions,
    proofs: PackageProofs,
    hours: HourReconciliation,
    extras: tuple[str, ...] = (),
) -> Compared:
    """The candidate's proofs, recomputed by the exporter's code, against the package's.

    A FIT route pack or workout link the package does not list is a fill: derived again from
    its retained file and checked independently, then counted and taken out of the target's
    proofs. Every key the package lists keeps its value check."""
    async with sessions() as session:
        if proofs.omit_location and (omitted := await omitted_rows(session)) is not None:
            # After every writer (J included), before the export's omission filters apply.
            raise RebuildError("omitted_rows", omitted)
    adapters = package_replay_inputs.replay_adapters(cache_readers())
    export_options = ExportOptions(omit_gps_files_and_tracks=proofs.omit_location)
    observer = FillObserver(
        hours={t: frozenset(keys) for t, keys in hours.unlisted.items()},
        covered=proofs.coverage.listed if proofs.coverage is not None else None,
    )
    settled: dict[str, set[str]] = {}
    unlisted_by_design: set[tuple[str, str]] = set()

    async def stale(table: str, key: Mapping) -> None:
        async with sessions() as checking:
            await _raw_by_design(checking, table, key)
        # An unpacked row reaches the hour, so the source read it raw too: its line must say
        # stale. A ready line here contradicts the restored records, whatever the package mode.
        # (An hour the package does not list at all is checked as unlisted.)
        name = json.dumps(key, sort_keys=True)
        if key["bucket"] in hours.unlisted.get(table, {}):
            # Not settled: a fill, counted apart; settled keys are listed ones only, so the
            # refresh and label counts stay about the package's own lines.
            unlisted_by_design.add((table, name))
            return
        if not proofs.ledger.listed_stale(table, key["bucket"]):
            raise RebuildError("proof_label", table)
        settled.setdefault(table, set()).add(name)

    async with sessions() as session:
        # Closed inside the session even when a check refuses mid-stream, so the proof's
        # snapshot transaction never outlives its session.
        proof = derived_proofs(session, export_options, adapters, observe=observer)
        async with aclosing(proof) as rows:
            target = await ledger_from_rows(rows, stale)
        for item in observer.found:
            # The candidate's packet for an unlisted hour must be ready (or read raw by design)
            # and give exactly the raw fallback: a damaged packet reads as stale and would hash
            # like the fallback itself.
            expected, _empty = hours.unlisted[item.table][item.key["bucket"]]
            name = json.dumps(dict(item.key), sort_keys=True)
            ready = item.readiness == "ready" or (item.table, name) in unlisted_by_design
            if not ready or item.hashed != expected:
                raise RebuildError("unlisted_cache", item.table)
        prefilled_coverage = await _unlisted_coverage(session, observer.unlisted)
        fills = observer.fills(proofs.ledger)
        for item in fills:
            if not await _fill_verified(session, adapters, item):
                raise RebuildError("unverified_fill", item.table)
        await _listed_packs_verified(session, adapters, observer.keys, fills)
    excluded = [*fills, *observer.found, *observer.unlisted]
    counts = {table: len(keys) for table, keys in settled.items()}
    retired = {}
    if proofs.coverage is not None:
        retired["coverage_hours"] = proofs.coverage.retired()
    tables = compare_proofs(proofs.ledger, without_fills(target, excluded), counts, retired)
    # After the comparison, so a listed key the candidate lacks stays a value difference.
    async with sessions() as session:
        await _caches_complete(session, observer.effective)
        by_design = [
            *settled.get(STEP_TABLE, ()),
            *(n for t, n in unlisted_by_design if t == STEP_TABLE),
        ]
        raw_checked = await _readers_match_raw(
            session, observer.ready, package_reader_rule.hours_from_keys(by_design), extras
        )
        routes = None if proofs.omit_location else await _routes_complete(session)
    filled = dict(Counter(item.table for item in fills))
    prefilled = hours.counts(empty=False)
    if prefilled_coverage:
        prefilled["coverage_hours"] = prefilled_coverage
    uploads = (0, 0) if routes is None else (routes.unreadable, routes.unparsed)
    return Compared(tables, filled, settled, uploads, prefilled, raw_checked)


async def _listed_packs_verified(
    session: AsyncSession, adapters: ReplayAdapters, keys: list[Fill], fills: list[Fill]
) -> None:
    """A listed route pack is stored state too: derived again from its retained file and
    compared as a fill is, so a pack holding another recording's samples is refused
    (``cache_content``). Workout links are two columns: their exact set suffices."""
    filled = {id(item) for item in fills}
    for item in keys:
        if item.table == "garmin_tracks" and id(item) not in filled:
            if not await _fill_verified(session, adapters, item):
                raise RebuildError("cache_content", item.table)


async def _fill_verified(session: AsyncSession, adapters: ReplayAdapters, item: Fill) -> bool:
    """A fill is what its retained file derives: exactly (blobs, link membership) and under the
    package's typed semantic hash (JSON false is not the number 0, unlike Python equality)."""
    key = dict(item.key)
    if not await garmin_tracks.derived_from_retained(session, item.table, key):
        return False
    expected = await garmin_tracks.retained_row(session, item.table, key)
    if expected is None:
        return False
    return await row_proof_hash(session, adapters, item.table, expected) == item.hashed


async def _raw_by_design(session: AsyncSession, table: str, key: Mapping) -> None:
    """A stale step hour must be one the reader refuses for good (an unpacked row reaches it
    while every packet is filled, current and intact) and its packet must hold the raw entries;
    otherwise it is ``cache_not_ready`` or ``cache_content``."""
    start = datetime.fromisoformat(key["bucket"])
    stop = package_replay_inputs.hour_stop(start)
    if not await step_packets.serves_raw_by_design(session, start, stop):
        raise RebuildError("cache_not_ready", table)
    # A shorter window still reads the packet: it must hold the raw entries.
    if not await package_replay_inputs.step_packet_matches_raw(session, start, cache_readers()):
        raise RebuildError("cache_content", table)


async def rebuild_core(
    sessions: Sessions,
    proofs: PackageProofs,
    quarantine: Callable[[], Iterator[QuarantineMark]],
    options: RebuildOptions,
    *,
    alive: Callable[[], bool] | None = None,
) -> RebuildReport:
    """Rebuild every core derived table from restored evidence and compare its proofs.

    ``alive``: the target reservation's holder check, run before every transaction the
    rebuild begins; a lost reservation stops it as ``lock_lost`` (H2's journal recovers)."""
    try:
        with held_while(sessions, alive):
            return await _rebuild_core(sessions, proofs, quarantine, options)
    finally:
        proofs.close()


async def _rebuild_core(
    sessions: Sessions,
    proofs: PackageProofs,
    quarantine: Callable[[], Iterator[QuarantineMark]],
    options: RebuildOptions,
) -> RebuildReport:
    if proofs.replay_rows and options.plugin_replay is None:
        raise RebuildError("plugin_replay_required")
    await _require_empty(sessions, proofs)
    # The configuration is resolved once and used by every step (part K records it).
    extras = options.extras()
    raw = await rebuild_raw_measurements(sessions, derived=proofs.derived, extra_data_types=extras)
    providers = await _providers(sessions, proofs, options.device)
    replayed = None
    if options.plugin_replay is not None:
        replayed = await options.plugin_replay(sessions)
    marked = await apply_quarantine(sessions, quarantine())
    tracks = 0 if proofs.omit_location else await garmin_tracks.rebuild_tracks(sessions)
    await _projections(sessions)
    days = await _days(sessions, proofs)
    hours = await _reconcile_hours(sessions, proofs)
    # The candidate first: a value it cannot reproduce is that (``semantic_digest``), never
    # a contradiction of the package's own rows, which is checked only once it matched.
    compared = await _compare(sessions, proofs, hours, extras)
    tables, filled, settled = compared.tables, compared.filled, compared.settled
    async with sessions() as session:
        unmatched = 0 if proofs.omit_location else await unmatched_links(session)
    snapshot, context = await _snapshot(sessions, proofs)
    transitions = None if context is None else context.transitions()
    tables = confirm_refreshes(tables, transitions, settled)
    tables = account_labels(
        tables, proofs.ledger, None if context is None else context.forced, settled
    )
    return RebuildReport(
        raw,
        MappingProxyType(providers),
        marked,
        tracks,
        days,
        MappingProxyType(dict(tables)),
        MappingProxyType(snapshot),
        MappingProxyType(filled),
        MappingProxyType(hours.built),
        MappingProxyType(hours.counts(empty=True)),
        unmatched,
        compared.uploads[1],
        MappingProxyType(compared.prefilled),
        compared.uploads[0],
        MappingProxyType(compared.raw_checked),
        replayed,
    )


# --- On the private candidate -----------------------------------------------------------------


def writable() -> list[str]:
    derived_tables = sorted(
        name for name, spec in TABLE_CATALOG.items() if spec.category == TableClass.DERIVED
    )
    return [*derived_tables, *PROJECTION_STATE]


# Tables no module on the rebuild's path reads (accepted in review): owner notes and plans,
# profile, response, upload and payload bodies, delivery traces, rejections, retrieval and
# reconciliation bookkeeping, receipts and plugin runtime state. A wrong entry fails closed.
UNREAD = frozenset(
    {
        "appearance_settings",
        "apple_payloads",
        "archive_redactions",
        "context_journal_entries",
        "context_journal_labels",
        "garmin_api_responses",
        "package_imports",
        "plan_state",
        "plan_versions",
        "plugin_activation_slot",
        "plugin_applied_revisions",
        "plugin_audit",
        "plugin_catalog_snapshots",
        "plugin_event_cursors",
        "plugin_event_deliveries",
        "plugin_event_outbox",
        "plugin_job_runs",
        "plugin_metric_results",
        "plugin_operations",
        "plugin_payload_chunks",
        "plugin_payloads",
        "plugin_read_source_grants",
        "plugin_restart_sessions",
        "plugin_runtime_capacity",
        "plugin_send_deliveries",
        "plugin_send_grants",
        "plugin_webhook_deliveries",
        "raw_api_responses",
        "raw_health_data_rejections",
        "raw_rejection_acks",
        "reconciliation_results",
        "reconciliation_runs",
        "retrieval_checkpoints",
        "retrieval_event_rejections",
        "retrieval_events",
        "retrieval_receipts",
        "user_profile",
        "webhook_batch_items",
        "webhook_events",
        "webhook_notifications",
        "webhook_status_events",
    }
)


def readable() -> list[str]:
    """SELECT for the rebuild role: what it reads, never credentials."""
    return sorted(
        name
        for name, spec in TABLE_CATALOG.items()
        if spec.category != TableClass.SECRET and name not in UNREAD
    )


_OWNED_SEQUENCES = """
SELECT s.relname FROM pg_catalog.pg_class s
JOIN pg_catalog.pg_depend d ON d.objid = s.oid AND d.classid = 'pg_catalog.pg_class'::regclass
JOIN pg_catalog.pg_class t ON t.oid = d.refobjid
WHERE s.relkind = 'S' AND d.deptype IN ('a', 'i')
  AND t.relnamespace = 'public'::regnamespace AND s.relnamespace = 'public'::regnamespace
  AND t.relname = ANY(%s)
ORDER BY s.relname
"""


def isolate(connection: psycopg.Connection, role: str) -> None:
    """Owner: the rebuild role may read the tables it needs (``readable``, never credentials)
    and write only derived tables and the projection queues; every archive table stays
    read-only to it."""
    tables = writable()
    role_name = sql.Identifier(role)
    with connection.transaction():
        connection.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role_name))
        for name in readable():
            connection.execute(
                sql.SQL("GRANT SELECT ON {} TO {}").format(
                    sql.Identifier("public", name), role_name
                )
            )
        for name in tables:
            connection.execute(
                sql.SQL("GRANT INSERT, UPDATE, DELETE ON {} TO {}").format(
                    sql.Identifier("public", name), role_name
                )
            )
        for (sequence,) in connection.execute(_OWNED_SEQUENCES, (tables,)).fetchall():
            connection.execute(
                sql.SQL("GRANT USAGE, SELECT, UPDATE ON SEQUENCE {} TO {}").format(
                    sql.Identifier("public", sequence), role_name
                )
            )


_IMAGES = "healthos_package_rebuild"


def _sole_tables(loaded: LoadedCandidate, proofs: PackageProofs) -> frozenset[str]:
    """Normalized tables holding restored sole measurements (``--no-derived`` only)."""
    if proofs.derived:
        return frozenset()
    return frozenset(name for name in NORMALIZED if name in loaded.head)


def keep_images(connection: psycopg.Connection, names: frozenset[str]) -> None:
    """Owner: a private image digest of every restored row, keyed by ID, before the rebuild."""
    with connection.transaction():
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(_IMAGES)))
        for name in sorted(names):
            connection.execute(
                sql.SQL(
                    "CREATE TABLE {} AS SELECT t.id, sha256(convert_to(t::text, 'UTF8')) AS image "
                    "FROM ONLY {} t"
                ).format(sql.Identifier(_IMAGES, name), sql.Identifier("public", name))
            )


def images_unchanged(
    connection: psycopg.Connection, names: frozenset[str], head: Mapping[str, TableReadback]
) -> bool:
    """Every restored row is still present with the same image; nothing was removed."""
    for name in sorted(names):
        row = connection.execute(
            sql.SQL(
                "SELECT count(*), count(*) FILTER (WHERE t.id IS NULL "
                "OR sha256(convert_to(t::text, 'UTF8')) <> s.image) "
                "FROM {} s LEFT JOIN ONLY {} t ON t.id = s.id"
            ).format(sql.Identifier(_IMAGES, name), sql.Identifier("public", name))
        ).fetchone()
        if row is None or row[0] != head[name].rows or row[1]:
            return False
    return True


def drop_images(connection: psycopg.Connection) -> None:
    with connection.transaction():
        connection.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(_IMAGES))
        )


def release(connection: psycopg.Connection, role: str) -> None:
    with connection.transaction():
        connection.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))


def rebuild_session_options(role: str) -> str:
    """Every rebuild session runs as the invocation's NOLOGIN role (see ``isolate``)."""
    return " ".join(
        f"-c {name}={value}"
        for name, value in (
            # The owner session's settings (scripts/package_candidate.owner_connection).
            ("search_path", "public"),
            ("TimeZone", "UTC"),
            ("jit", "off"),
            ("role", role),
            # Rebuild writes fire the daily invalidation triggers (READ COMMITTED only, 0063).
            ("default_transaction_isolation", r"read\ committed"),
            *PRIVATE_LOGGING,
        )
    )


async def _rebuild_on(loaded: LoadedCandidate, proofs: PackageProofs, options: RebuildOptions):
    made = loaded.candidate
    role = made.role
    if not role.replace("_", "").isalnum() or not role.isascii():
        raise RebuildError("rebuild")
    settings = rebuild_session_options(role)
    for logger in _PRIVATE_LOGGERS:
        logging.getLogger(logger).setLevel(logging.WARNING)
    engine = create_async_engine(
        made.url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False),
        connect_args={"options": settings, "connect_timeout": 10},
        hide_parameters=True,
        logging_name=_ENGINE_NAME,
        pool_logging_name=_ENGINE_NAME,
        poolclass=NullPool,
    )

    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        # The holder check runs before every transaction, the identity read's included.
        with held_while(sessions, loaded.reservation.holds):
            async with sessions() as session:
                if await candidate_identity(session) != made.identity:
                    raise RebuildError("rebuild")
            lines = partial(_lines, loaded.package)
            if options.plugin_replay is None:
                options = replace(options, plugin_replay=replay_from(lines))
            return await rebuild_core(sessions, proofs, lambda: quarantine_marks(lines), options)
    finally:
        await engine.dispose()


def rebuild_candidate(loaded: LoadedCandidate, options: RebuildOptions) -> RebuildReport:
    """Rebuild and compare on the private candidate; the archive image must be unchanged.

    Raises a fresh ``RebuildError`` with a fixed code: driver and server text, which can quote
    row values, never travels with it.
    """
    failure: tuple[str, str | None] | None = None
    report: RebuildReport | None = None
    proofs: PackageProofs | None = None
    try:
        proofs = read_proofs(loaded.package)
        sole = _sole_tables(loaded, proofs)
        if not loaded.reservation.holds():
            raise RebuildError("lock_lost")
        try:
            with owner_connection(loaded.candidate) as owner:
                keep_images(owner, sole)
                # Immediately before the grants: no role is granted for a lost reservation.
                if not loaded.reservation.holds():
                    raise RebuildError("lock_lost")
                isolate(owner, loaded.candidate.role)
            try:
                report = asyncio.run(_rebuild_on(loaded, proofs, options))
            finally:
                with owner_connection(loaded.candidate) as owner:
                    release(owner, loaded.candidate.role)
            with owner_connection(loaded.candidate) as owner:
                kept = images_unchanged(owner, sole, loaded.head)
        finally:
            with owner_connection(loaded.candidate) as owner:
                drop_images(owner)
        with owner_connection(loaded.candidate) as owner:
            # Every other restored table reads back exactly as H2 handed it over.
            after = head_parity(
                owner,
                loaded.package,
                loaded.source,
                alive=loaded.reservation.holds,
                beside_rebuilt=sole,
            )
        expected = {name: value for name, value in loaded.head.items() if name not in sole}
        if not loaded.reservation.holds():
            failure = ("lock_lost", None)
        elif not kept or dict(after) != expected:
            failure = ("archive_changed", None)
    except RebuildError as error:
        failure = (error.code, error.table)
    except TargetRefusal as error:
        # H2's readback stops on a lost reservation (``lock_lost``); keep its name.
        failure = ("lock_lost" if error.code == "lock_lost" else "rebuild", None)
    except LoadError as error:
        # A restored table that no longer reads back as H2 handed it over.
        failure = ("archive_changed" if error.code == "readback" else "rebuild", None)
    except Exception:
        failure = ("rebuild", None)
    finally:
        # Every exit, from the proofs' parse on: no temporary file outlives the call.
        if proofs is not None:
            proofs.close()
    if failure is not None or report is None:
        code, table = failure or ("rebuild", None)
        raise RebuildError(code, table)
    return report


__all__ = [
    "UNREAD",
    "cache_readers",
    "readable",
    "writable",
    "PackageProofs",
    "RebuildOptions",
    "plugin_input_lines",
    "RebuildReport",
    "rebuild_candidate",
    "rebuild_core",
    "proofs_from",
    "quarantine_marks",
    "read_proofs",
    "replay_from",
]
