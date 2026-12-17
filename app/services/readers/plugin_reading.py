"""Ordered plugin read capabilities and evidence-preserving merge operations for host readers."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum
from functools import partial
from math import isfinite
from typing import TYPE_CHECKING, Literal, Protocol, cast

from app.core.plugin_dispatch_errors import (
    CallbackFailed,
    OutcomeUnknown,
    WorkerCapacity,
    WorkerUnavailable,
)
from app.core.plugin_dispatch_port import (
    Dispatch,
    InProcessDispatch,
    ReaderResult,
    ReaderSlot,
    WorkoutPolicySlot,
)
from app.core.plugin_sdk import ArchiveReaders, CallContext, DuplicatePolicy, HealthReadError
from app.core.plugin_sdk_values import daily_value_definition, limit_daily_reads
from app.core.plugin_types import (
    ArchiveBounds,
    CandidateKey,
    DailyRead,
    DailyReaderMetric,
    DeviceCandidate,
    DeviceMerge,
    HeartRead,
    LegacySourceBinding,
    ReadWindow,
    SourceAvailability,
    SourceCandidate,
    SourceSelection,
    WorkoutRecord,
)
from app.core.plugin_wire import ReplyCode, WorkerCode
from app.core.providers import APPLE, GOOGLE, HEALTH_KIT
from app.schemas.reader_coverage import ReaderFailure, UnavailableReader
from app.services.archive import PluginArchiveError
from app.services.identities import (
    Observation,
    Policy,
    resolve,
    resolve_samples,
    resolve_sessions,
)

if TYPE_CHECKING:
    from app.services import identities

    from .health_evidence import VerifiedDailyReader


def utc_interval(start: datetime, stop: datetime) -> tuple[datetime, datetime]:
    if start.utcoffset() is None or stop.utcoffset() is None:
        raise ValueError("invalid_reader_window")
    start, stop = start.astimezone(UTC), stop.astimezone(UTC)
    if start >= stop:
        raise ValueError("invalid_reader_window")
    return start, stop


class ReadSkipped(Enum):
    CALL = "skipped"


@dataclass(frozen=True)
class BoundReader:
    """The loader supplies one capability context and approved identity per registration."""

    binding: LegacySourceBinding
    call: CallContext
    readers: ArchiveReaders
    devices: Callable[[CallContext, ReadWindow], Awaitable[Sequence[DeviceCandidate]]] | None = None
    availability: Callable[[CallContext, ReadWindow], Awaitable[SourceAvailability]] | None = None
    duplicate_policy: DuplicatePolicy | None = None
    source_match: DuplicatePolicy | None = None
    merge_devices: Callable[[Sequence[DeviceCandidate]], Sequence[DeviceMerge]] | None = None
    admission: ReaderAdmission | None = None
    daily_metrics: tuple[DailyReaderMetric, ...] | None = None
    verified_daily: VerifiedDailyReader | None = None

    @property
    def available(self) -> bool:
        return self.admission is None or self.admission.available

    @property
    def failure(self) -> ReaderFailure | None:
        return None if self.admission is None else self.admission.failure

    @property
    def remote(self) -> bool:
        return self.admission is not None and self.admission.remote

    @property
    def dispatch(self) -> Dispatch:
        return _LOCAL if self.admission is None else self.admission.dispatch

    async def _invoke[T](
        self, operation: ReaderOperation[T], *, policy: bool = False
    ) -> T | ReadSkipped:
        if self.admission is not None:
            return await self.admission.invoke(operation, policy=policy)
        return await operation(deadline=asyncio.get_running_loop().time() + 1.0)

    def callback(self, slot: ReaderSlot | Literal["merge_devices"]) -> object | None:
        owner = self if slot in ("devices", "availability", "merge_devices") else self.readers
        return getattr(owner, slot)

    def read_operation(
        self, slot: ReaderSlot, window: ReadWindow
    ) -> ReaderOperation[ReaderResult] | None:
        if slot == "daily" and not self.covers_daily(window):
            return None
        proxy = self.callback(slot)
        if proxy is None:
            return None
        return partial(self.dispatch.read, proxy, slot, self.call, window)

    def covers_daily(self, window: ReadWindow) -> bool:
        metrics = self.daily_metrics
        return self.readers.daily is not None and (
            metrics is None or not window.metrics or not set(metrics).isdisjoint(window.metrics)
        )

    async def read(self, slot: ReaderSlot, window: ReadWindow) -> ReaderResult | ReadSkipped:
        operation = self.read_operation(slot, window)
        return ReadSkipped.CALL if operation is None else await self._invoke(operation)

    async def workout_policies(
        self,
        candidates: list[SourceCandidate],
        *,
        validate: Callable[[SourceSelection], None] | None = None,
    ) -> list[SourceSelection]:
        selections = []
        slots: tuple[WorkoutPolicySlot, ...] = ("duplicate_policy", "source_match")
        for slot in slots:
            proxy = getattr(self, slot)
            if proxy is not None:
                result = await self._invoke(
                    partial(self.dispatch.workout_policy, proxy, slot, deepcopy(candidates)),
                    policy=True,
                )
                if result is not ReadSkipped.CALL:
                    if validate is not None:
                        require_workout_owner(self, result)
                        validate(result)
                    selections.append(result)
        return selections

    async def device_policy(
        self, candidates: tuple[DeviceCandidate, ...]
    ) -> Sequence[DeviceMerge] | ReadSkipped:
        if self.merge_devices is None:
            return ReadSkipped.CALL
        return await self._invoke(
            partial(self.dispatch.device_policy, self.merge_devices, deepcopy(candidates)),
            policy=True,
        )

    def owns(self, source: str, provider: str) -> bool:
        return (source, provider) == (self.binding.source_code, self.binding.provider)

    def require_owner(self, source: str, provider: str) -> None:
        if not self.owns(source, provider):
            raise ValueError("reader_identity_mismatch")


class ReaderAdmission(Protocol):
    @property
    def dispatch(self) -> Dispatch: ...

    @property
    def remote(self) -> bool: ...

    @property
    def available(self) -> bool: ...

    @property
    def failure(self) -> ReaderFailure | None: ...

    async def recheck(self, deadline: float) -> None: ...

    async def invoke[T](
        self, operation: ReaderOperation[T], *, policy: bool
    ) -> T | ReadSkipped: ...


class ReaderOperation[T](Protocol):
    def __call__(self, *, deadline: float) -> Awaitable[T]: ...


_LOCAL = InProcessDispatch()


async def gather_reads[T](operations: Iterable[Awaitable[T]]) -> list[T]:
    tasks = [asyncio.ensure_future(operation) for operation in operations]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


type BoundDailyRead = tuple[BoundReader, DailyRead]
type ReadQuery = tuple[ReaderSlot, ReadWindow]
type Prefetched = dict[ReadQuery, dict[int, ReaderResult]]
type PlannedRead = tuple[ReadQuery, BoundReader, ReaderOperation[ReaderResult]]
type DailyCompletions = dict[tuple[ReadWindow, int], Sequence[DailyRead]]


async def prefetch_owner(
    plan: Sequence[PlannedRead], *, daily_completions: DailyCompletions | None = None
) -> Prefetched | ReadSkipped:
    async def run(*, deadline: float) -> Prefetched:
        values: Prefetched = defaultdict(dict)
        loop = asyncio.get_running_loop()
        for index, (query, reader, operation) in enumerate(plan):
            if not reader.available:
                break
            if loop.time() >= deadline:
                raise WorkerUnavailable(WorkerCode.TIMEOUT)
            if index and reader.admission is not None:
                await reader.admission.recheck(deadline)
            result = await operation(deadline=deadline)
            values[query][id(reader)] = result
            if daily_completions is not None and query[0] == "daily":
                # Defer inspecting this slot until admission and its remaining calls have ended.
                daily_completions[query[1], id(reader)] = cast(Sequence[DailyRead], result)
        return values

    return await plan[0][1]._invoke(run)


class PluginReaders:
    """Consume a loader-ordered snapshot. Each method invokes only its own callbacks."""

    def __init__(
        self,
        readers: Sequence[BoundReader],
        prefetched: Prefetched | None = None,
        *,
        daily_completions: DailyCompletions | None = None,
    ) -> None:
        self.readers = tuple(readers)
        self._prefetched = prefetched or {}
        self._daily_completions = daily_completions

    @property
    def remote(self) -> bool:
        return any(reader.remote for reader in self.readers)

    async def prefetch(
        self, *queries: ReadQuery, capture_daily_completion: bool = False
    ) -> PluginReaders:
        """Run each owner's slots in one admission, in parallel across owners."""
        if not self.remote:
            return self
        plans: dict[str, list[PlannedRead]] = defaultdict(list)
        staged: Prefetched = {}
        completed: DailyCompletions | None = {} if capture_daily_completion else None
        for query in dict.fromkeys(queries):
            slot, window = query
            staged[query] = {}
            for reader in self.for_window(window):
                if reader.remote and (operation := reader.read_operation(slot, window)) is not None:
                    plans[reader.binding.plugin_id].append((query, reader, operation))
        for values in await gather_reads(
            prefetch_owner(plan, daily_completions=completed) for plan in plans.values()
        ):
            if values is not ReadSkipped.CALL:
                for query, results in values.items():
                    staged[query].update(results)
        return PluginReaders(self.readers, staged, daily_completions=completed)

    def prefetched_daily_cells(
        self, window: ReadWindow, reader: BoundReader
    ) -> frozenset[tuple[date, str]] | None:
        """None means no completion; an empty set means a completed callback without values."""
        completed = self._daily_completions
        reads = completed.get((window, id(reader))) if completed is not None else None
        if reads is None:
            return None
        return frozenset(
            (day, metric)
            for read in reads
            for day, cells in read.days.items()
            for metric, cell in cells.items()
            if cell.value is not None
        )

    def unavailable_readers(
        self, *slots: ReaderSlot | Literal["merge_devices"]
    ) -> list[UnavailableReader]:
        missing: dict[str, ReaderFailure] = {
            reader.binding.plugin_id: reason
            for reader in self.readers
            if (reason := reader.failure) is not None
            and any(reader.callback(slot) is not None for slot in slots)
        }
        return [
            UnavailableReader(plugin_id=owner, reason=reason)
            for owner, reason in sorted(missing.items())
        ]

    def for_window(self, window: ReadWindow) -> tuple[BoundReader, ...]:
        utc_interval(window.start, window.stop)
        return tuple(
            r for r in self.readers if not window.sources or r.binding.source_code in window.sources
        )

    async def collect[T](
        self,
        window: ReadWindow,
        operation: Callable[[BoundReader], Awaitable[T | ReadSkipped]],
        *,
        remote_only: bool = False,
    ) -> list[tuple[BoundReader, T]]:
        async def batch(readers: Iterable[tuple[int, BoundReader]]) -> dict[int, T]:
            results = {}
            for index, reader in readers:
                if reader.available:
                    result = await operation(reader)
                    if result is not ReadSkipped.CALL:
                        results[index] = result
            return results

        readers = [
            (index, reader)
            for index, reader in enumerate(self.for_window(window))
            if not remote_only or reader.remote
        ]
        remote: dict[str, list[tuple[int, BoundReader]]] = defaultdict(list)
        local = []
        for index, reader in readers:
            if reader.remote:
                remote[reader.binding.plugin_id].append((index, reader))
            else:
                local.append((index, reader))
        if remote:
            batches = await gather_reads(batch(group) for group in (*remote.values(), local))
            results = {key: value for group in batches for key, value in group.items()}
        else:
            results = await batch(local)
        return [
            (reader, results[index])
            for index, reader in readers
            if index in results and reader.available
        ]

    async def read[T](
        self,
        window: ReadWindow,
        slot: ReaderSlot,
        result_type: type[T],
        *,
        load: Callable[[BoundReader], Awaitable[ReaderResult | ReadSkipped]] | None = None,
    ) -> list[tuple[BoundReader, T]]:
        staged = self._prefetched.get((slot, window))

        async def invoke(reader: BoundReader) -> T | ReadSkipped:
            value = (
                staged.get(id(reader), ReadSkipped.CALL)
                if reader.remote and staged is not None
                else await (load(reader) if load is not None else reader.read(slot, window))
            )
            if value is ReadSkipped.CALL:
                return value
            if slot == "daily" and (metrics := reader.daily_metrics) is not None:
                value = limit_daily_reads(cast(Sequence[DailyRead], value), metrics)
            validate_reader(reader, slot, value)
            return cast(T, value)

        return await self.collect(window, invoke)

    async def qualification_daily(
        self, window: ReadWindow, *, deadline: float
    ) -> list[tuple[BoundReader, Sequence[DailyRead]]]:
        request_deadline = deadline
        request_task = asyncio.current_task()

        async def load(reader: BoundReader) -> ReaderResult | ReadSkipped:
            operation = reader.read_operation("daily", window)
            if operation is None or asyncio.get_running_loop().time() >= request_deadline:
                return ReadSkipped.CALL

            # Each admission checks the release again. Workers enforce and reap their own timers.
            async def run(*, deadline: float) -> ReaderResult | ReadSkipped:
                return await _optional_daily(
                    operation, min(deadline, request_deadline), remote=reader.remote
                )

            try:
                return await reader._invoke(run)
            except asyncio.CancelledError:
                # Draining a plugin can cancel its reader task without cancelling the request.
                if request_task is None or request_task.cancelling():
                    raise
                return ReadSkipped.CALL

        return await self.read(window, "daily", Sequence[DailyRead], load=load)

    async def daily(
        self, window: ReadWindow, *, require_all: bool = False, caller: str | None = None
    ) -> list[DailyRead]:
        observations = await self.daily_observations(window, require_all=require_all, caller=caller)
        return [row for _, row in observations]

    async def daily_observations(
        self,
        window: ReadWindow,
        *,
        require_all: bool = False,
        caller: str | None = None,
        completed: set[int] | None = None,
    ) -> list[BoundDailyRead]:
        required = ()
        if require_all:
            required = tuple(
                reader for reader in self.for_window(window) if reader.covers_daily(window)
            )
            if any(reader.binding.plugin_id == caller for reader in required):
                raise HealthReadError("recursive_call")
            if not required:
                return []
        readers = await self.prefetch(("daily", window)) if require_all else self
        observed = await readers.read(window, "daily", Sequence[DailyRead])
        if require_all and len(observed) != len(required):
            raise HealthReadError("read_context_unavailable")
        if completed is not None:
            completed.update(id(reader) for reader, _ in observed)
        return [(reader, row) for reader, rows in observed for row in rows]

    async def heart(self, window: ReadWindow) -> list[HeartRead]:
        return [data for _, data in await self.read(window, "heart_rate", HeartRead)]

    async def workouts(self, window: ReadWindow) -> list[WorkoutRecord]:
        return [
            row
            for _, rows in await self.read(window, "workouts", Sequence[WorkoutRecord])
            for row in rows
        ]

    async def devices(self, window: ReadWindow) -> list[DeviceCandidate]:
        return [
            item
            for _, items in await self.read(window, "devices", Sequence[DeviceCandidate])
            for item in items
        ]

    async def workout_selection(
        self, window: ReadWindow, host_rows: Sequence[WorkoutRecord], policy: Policy
    ) -> SourceSelection:
        rows, candidates, selections = await self.workout_inputs(window, host_rows)
        ordered = workout_candidates(rows) if candidates is None else candidates
        return resolve_workout_choices(ordered, policy, selections)

    async def workout_inputs(
        self,
        window: ReadWindow,
        host_rows: Sequence[WorkoutRecord],
        *,
        reads: Sequence[tuple[BoundReader, Sequence[WorkoutRecord]]] | None = None,
        manual_rows: Sequence[WorkoutRecord] = (),
        relay_match: DuplicatePolicy | None = None,
    ) -> tuple[list[WorkoutRecord], list[SourceCandidate] | None, Iterable[SourceSelection]]:
        if reads is None:
            reads = await self.read(window, "workouts", Sequence[WorkoutRecord])
        extra = [(reader, row) for reader, rows in reads for row in rows]
        rows = [*host_rows, *(row for _, row in extra), *manual_rows]
        if not extra and not any(
            r.available and (r.duplicate_policy or r.source_match) for r in self.for_window(window)
        ):
            return rows, None, ()

        candidates = workout_candidates(rows)
        policies = await self.collect(
            window, lambda reader: reader.workout_policies(candidates), remote_only=True
        )
        rows = [*host_rows, *(row for reader, row in extra if reader.available), *manual_rows]
        retained = (
            workout_candidates(rows) if any(not r.available for r, _ in extra) else candidates
        )
        selections = await ordered_workout_selections(
            self.for_window(window),
            candidates,
            retained,
            relay_selections(rows, retained, relay_match),
            policies,
        )
        return rows, retained, selections

    async def bounds(self, window: ReadWindow) -> ArchiveBounds:
        ranges = [value for _, value in await self.read(window, "archive_bounds", ArchiveBounds)]
        return ArchiveBounds(
            min((r.earliest for r in ranges if r.earliest is not None), default=None),
            max((r.latest for r in ranges if r.latest is not None), default=None),
        )

    async def status(self, window: ReadWindow) -> list[SourceAvailability]:
        results = []
        statuses = {
            id(r): status
            for r, status in await self.read(window, "availability", SourceAvailability)
        }
        for reader in self.for_window(window):
            if not reader.available:
                results.append(
                    SourceAvailability(
                        reader.binding.source_code,
                        reader.binding.provider,
                        False,
                        ArchiveBounds(None, None),
                        "unavailable",
                    )
                )
                continue
            item = statuses.get(id(reader))
            if item is None:
                continue
            results.append(item)
        return results


async def _optional_daily(
    operation: ReaderOperation[ReaderResult], deadline: float, *, remote: bool
) -> ReaderResult | ReadSkipped:
    timer = asyncio.timeout_at(None if remote else deadline)
    if asyncio.get_running_loop().time() >= deadline:
        return ReadSkipped.CALL
    try:
        async with timer:
            result = await operation(deadline=deadline)
        if asyncio.get_running_loop().time() < deadline:
            return result
    except PluginArchiveError as error:
        if error.args not in (
            (ReplyCode.ARCHIVE_QUERY_WINDOW.value,),
            (ReplyCode.ARCHIVE_READER_UNAVAILABLE.value,),
            (ReplyCode.ARCHIVE_PROJECTION_UNAVAILABLE.value,),
        ):
            raise
    except CallbackFailed as error:
        if error.code is not ReplyCode.CALLBACK_TIMEOUT:
            raise
    except WorkerCapacity as error:
        if error.code is not ReplyCode.RUNTIME_CAPACITY:
            raise
    except WorkerUnavailable as error:
        if isinstance(error, OutcomeUnknown):
            raise
    except TimeoutError:
        if not timer.expired():
            raise
    return ReadSkipped.CALL


def validate_reader(reader: BoundReader, slot: ReaderSlot, value: ReaderResult) -> None:
    match slot:
        case "daily":
            for data in cast(Sequence[DailyRead], value):
                for metrics in data.days.values():
                    for metric, cell in metrics.items():
                        reader.require_owner(cell.source, cell.provider)
                        if cell.definition is not None:
                            daily_value_definition(metric, cell.definition)
        case "heart_rate":
            heart = cast(HeartRead, value)
            sources = {source for _, _, source in heart.samples}
            sources.update(
                s for s in (heart.activity_source, heart.summary_source) if s is not None
            )
            if sources - {reader.binding.source_code}:
                raise ValueError("reader_identity_mismatch")
        case "workouts":
            for row in cast(Sequence[WorkoutRecord], value):
                reader.require_owner(row["source_code"], row["provider"])
        case "devices":
            for item in cast(Sequence[DeviceCandidate], value):
                reader.require_owner(item.identity.source, item.identity.provider)
        case "availability":
            status = cast(SourceAvailability, value)
            reader.require_owner(status.source, status.provider)
            if status.reason not in {None, "empty", "disabled", "unavailable"} or (
                status.available != (status.reason is None)
            ):
                raise ValueError("invalid_reader_availability")


def daily_choices(
    reads: Sequence[DailyRead], policy: Policy
) -> dict[tuple[date, str], identities.source_precedence.Resolution]:
    candidates: dict[tuple[date, str], list[Observation]] = defaultdict(list)
    for data in reads:
        for day, metrics in data.days.items():
            for metric, value in metrics.items():
                candidates[day, metric].append(
                    Observation(value.source, value.value, value.provider)
                )
    return {key: resolve(key[1], choices, policy) for key, choices in candidates.items()}


def heart_choices(reads: Sequence[HeartRead], policy: Policy) -> HeartRead:
    return heart_selection(reads, policy)[0]


def heart_selection(reads: Sequence[HeartRead], policy: Policy) -> tuple[HeartRead, dict[str, int]]:
    """Ordered readers fill missing source minutes and keep all samples from each owner."""
    minute_owners: dict[tuple[str, datetime], int] = {}
    series: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    windows = sorted({utc_interval(*bounds) for data in reads for bounds in data.activity_windows})
    fold_minutes = len(reads) > 1 or any(data.resolve_minutes for data in reads)
    for index, data in enumerate(reads):
        for stamp, value, source in data.samples:
            if stamp.utcoffset() is None or not isfinite(value):
                raise ValueError("invalid_reader_sample")
            moment = stamp.astimezone(UTC)
            minute = moment.replace(second=0, microsecond=0)
            if not fold_minutes or minute_owners.setdefault((source, minute), index) == index:
                series[source].append((moment, value))
    selected, counts = resolve_samples(series, windows, policy)
    summary = next(iter(counts)) if len(counts) == 1 else None
    activity = {r.activity_source for r in reads if r.activity_source is not None}
    return HeartRead(
        selected,
        summary,
        fold_minutes or len(series) > 1,
        windows,
        next(iter(activity)) if len(activity) == 1 else None,
    ), counts


def candidate_key(item: SourceCandidate) -> CandidateKey:
    return CandidateKey(item.source, item.provider, item.identity)


def ordered_candidates(items: Sequence[SourceCandidate]) -> list[SourceCandidate]:
    return sorted(
        items,
        key=lambda x: (
            x.start_time or datetime.min.replace(tzinfo=UTC),
            x.identity,
            x.source,
            x.provider,
        ),
    )


def checked_holders(
    selection: SourceSelection, keys: set[CandidateKey]
) -> dict[CandidateKey, CandidateKey]:
    selected, secondary = set(selection.selected), set(selection.secondary)
    parents = dict(selection.holders)
    if (
        len(selected) != len(selection.selected)
        or len(secondary) != len(selection.secondary)
        or selected & secondary
        or selected | secondary != keys
        or len(parents) != len(selection.holders)
        or parents.keys() != secondary
        or not set(parents.values()) <= keys
    ):
        raise ValueError("invalid_source_selection")
    return parents


def flatten_holders(
    parents: Mapping[CandidateKey, CandidateKey],
) -> dict[CandidateKey, CandidateKey]:
    result = {}
    for child in parents:
        path: set[CandidateKey] = set()
        node = child
        while node in parents and node not in result:
            if node in path:
                raise ValueError("cyclic_source_selection")
            path.add(node)
            node = parents[node]
        root = result.get(node, node)
        result.update((item, root) for item in path)
    return result


def _keep_apple_relay_holders(
    copies: Mapping[CandidateKey, CandidateKey],
    placements: dict[CandidateKey, CandidateKey],
    candidates: Mapping[CandidateKey, SourceCandidate],
) -> None:
    for child, relay in copies.items():
        higher = placements.get(relay)
        if higher is None:
            continue
        apple, holder = candidates[child], candidates[higher]
        if (
            apple.start_time is not None
            and apple.end_time is not None
            and holder.start_time is not None
            and holder.end_time is not None
            and apple.start_time < holder.end_time
            and holder.start_time < apple.end_time
        ):
            continue
        # Preserve the proven Apple-to-relay match when source precedence would
        # otherwise attach the copy to an unrelated workout.
        del placements[relay]


def workout_choices(
    rows: Sequence[WorkoutRecord], policy: Policy, matchers: Sequence[DuplicatePolicy] = ()
) -> SourceSelection:
    candidates = workout_candidates(rows)
    return resolve_workout_choices(
        candidates, policy, (match(deepcopy(candidates)) for match in matchers)
    )


def workout_candidates(rows: Sequence[WorkoutRecord]) -> list[SourceCandidate]:
    candidates = ordered_candidates(
        [
            SourceCandidate(
                row["id"],
                row["provider"],
                row["source_code"],
                {"exercise_type": row["exercise_type"]},
                *utc_interval(row["start_time"], row["end_time"]),
            )
            for row in rows
        ]
    )
    if len({candidate_key(c) for c in candidates}) != len(candidates):
        raise ValueError("duplicate_workout_identity")
    return candidates


def scoped_workout_selection(
    reader: BoundReader,
    selection: SourceSelection,
    keys: set[CandidateKey],
    retained: Mapping[CandidateKey, None],
) -> SourceSelection:
    require_workout_owner(reader, selection)
    if retained.keys() == keys:
        return selection
    holders = {
        child: parent
        for child, parent in checked_holders(selection, keys).items()
        if child in retained and parent in retained
    }
    return SourceSelection(
        tuple(key for key in retained if key not in holders),
        tuple(holders),
        tuple(holders.items()),
    )


def require_workout_owner(reader: BoundReader, selection: SourceSelection) -> None:
    for child, parent in selection.holders:
        if not (
            reader.owns(child.source, child.provider) or reader.owns(parent.source, parent.provider)
        ):
            raise ValueError("unrelated_workout_selection")


def relay_selections(
    rows: Sequence[WorkoutRecord], candidates: list[SourceCandidate], match: DuplicatePolicy | None
) -> list[SourceSelection]:
    if match is not None and any(row["provider"] == APPLE for row in rows):
        return [match(deepcopy(candidates))]
    return []


async def ordered_workout_selections(
    readers: Sequence[BoundReader],
    candidates: Sequence[SourceCandidate],
    retained: list[SourceCandidate],
    host: list[SourceSelection],
    workers: Sequence[tuple[BoundReader, list[SourceSelection]]],
) -> list[SourceSelection]:
    original_keys = {candidate_key(c) for c in candidates}
    retained_keys = dict.fromkeys(map(candidate_key, retained))
    keys = set(retained_keys)
    edges: dict[CandidateKey, CandidateKey] = {}
    proposals = {id(reader): selections for reader, selections in workers}

    def validate(selection: SourceSelection) -> None:
        add_workout_holders(edges, keys, selection)

    selections = list(host)
    for selection in host:
        validate(selection)
    for reader in readers:
        if reader.remote:
            for proposal in proposals.get(id(reader), ()):
                selection = scoped_workout_selection(reader, proposal, original_keys, retained_keys)
                validate(selection)
                selections.append(selection)
        else:
            selections.extend(await reader.workout_policies(retained, validate=validate))
    return selections


def add_workout_holders(
    edges: dict[CandidateKey, CandidateKey], keys: set[CandidateKey], selection: SourceSelection
) -> None:
    for child, parent in checked_holders(selection, keys).items():
        if edges.setdefault(child, parent) != parent:
            raise ValueError("multiple_workout_holders")


def resolve_workout_choices(
    candidates: Sequence[SourceCandidate], policy: Policy, selections: Iterable[SourceSelection]
) -> SourceSelection:
    keys = [candidate_key(c) for c in candidates]
    edges: dict[CandidateKey, CandidateKey] = {}
    known = set(keys)
    for selection in selections:
        add_workout_holders(edges, known, selection)
    # Give the existing interval resolver unique sortable tokens so equal provider-local IDs
    # can never collapse, and tied starts preserve the deterministic candidate order.
    remaining: dict[str, CandidateKey] = {}
    observations = []
    for index, item in enumerate(candidates):
        key = keys[index]
        if key in edges:
            continue
        token = f"{index:016x}"
        remaining[token] = key
        observations.append(
            Observation(key.source, None, key.provider, token, item.start_time, item.end_time)
        )
    relay_copies = {
        child: relay
        for child, relay in edges.items()
        if child.provider == APPLE
        and relay.provider == GOOGLE
        and child.source == relay.source == HEALTH_KIT
    }
    precedence = {}
    for token, place in resolve_sessions(observations, policy).items():
        if place.group is not None:
            precedence[remaining[token]] = remaining[place.group]
    if relay_copies:
        _keep_apple_relay_holders(
            relay_copies, precedence, dict(zip(keys, candidates, strict=True))
        )
    edges.update(precedence)
    roots = flatten_holders(edges)
    return SourceSelection(
        tuple(k for k in keys if k not in roots),
        tuple(k for k in keys if k in roots),
        tuple((k, roots[k]) for k in keys if k in roots),
    )
