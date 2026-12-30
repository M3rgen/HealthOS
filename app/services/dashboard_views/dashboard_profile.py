"""Body measurements for the dashboard: the profile's newest values and the body series.

One set of readers decides which measurements count, for both reads. A reader lists one
source's measurement groups of one metric (one group per instant), newest first. The profile
takes each source's first group before its stop; the body series takes every group in its
window and each source's first group before the window. Across sources the newest instant
wins; at the same instant a manual entry wins over the sample data, the sample data over
Google, and Google over Apple, which only fills in when strictly newer. Among the sources
Google itself delivers at one instant, the source precedence decides (``BodyScope.policy``).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterable
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import NamedTuple

from sqlalchemy import ColumnElement, Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.core.normalization import first_number
from app.core.providers import APPLE, DEMO, HEALTH_KIT
from app.core.records import RecordType
from app.core.timeutil import as_utc
from app.models.health import Weight
from app.models.state import RawHealthData
from app.parsers.common import number, payload_for
from app.schemas.dashboard import BodyOrigin, BodyPoint, ProfileMeasurement
from app.services.identities import Policy, label
from app.services.providers import APPLE_ARCHIVE
from app.services.readers import (
    ArchiveReaders,
    DashboardSources,
    ReadCutShort,
    TiedReadings,
    latest_measurement_value,
    measurement_groups,
    newest_rows,
    page_sizes,
    weight_groups,
)
from app.services.shared import finite_number, finite_scale

METRICS = ("height", "weight", "body_fat", "muscle")
CONFLICT = ("conflicting_values",)
# Order at the same instant (higher wins), as the profile has always merged its sources.
APPLE_RANK, GOOGLE_RANK, SAMPLE_RANK, MANUAL_RANK = range(4)
# A streamed source's window read gets at most this many rows per group it may return. Rows
# that make no group of their own (invalid weights, a second row at an instant) use them up.
ROWS_PER_GROUP = 4
# Rows tried first for the newest readable group before a window.
FIRST_ROWS = 100


@dataclass(frozen=True, slots=True)
class BodyValue:
    """One source's measurement group of one metric at one instant.

    ``value`` is ``None`` for a conflict (with ``conflicting_values``) or for a group whose
    supplied values were all invalid, exactly as the profile has always reported them.
    An ``unreadable`` group has no usable value at all (an unparseable Google height or body
    fat, a nonfinite sample or Apple weight). It is never a profile value or a series point,
    but as its source's newest group it keeps the profile from showing that source's older ones.
    """

    metric: str
    measured_at: datetime
    value: float | None
    source: str
    origin: BodyOrigin
    rank: int
    uncertainties: tuple[str, ...] = ()
    unreadable: bool = False

    def wins_over(self, other: BodyValue | None) -> bool:
        return other is None or (self.measured_at, self.rank) > (other.measured_at, other.rank)

    def profile_item(self, *, origin: bool = False) -> ProfileMeasurement:
        item: ProfileMeasurement = {
            "metric": self.metric,
            "value": self.value,
            "measured_at": self.measured_at,
            "source": self.source,
        }
        if origin:
            item["origin"] = self.origin
        if self.uncertainties:
            item["uncertainties"] = list(self.uncertainties)
        return item

    def point(self) -> BodyPoint:
        return {
            "measured_at": self.measured_at,
            "value": self.value,
            "source": self.source,
            "origin": self.origin,
            "uncertainties": list(self.uncertainties),
        }


type Groups = AsyncGenerator[BodyValue]  # newest first, unreadable ones included
type GroupsRead = Callable[[AsyncSession, datetime, datetime | None, int | None], Groups]


class BodyWindow(NamedTuple):
    """One source's groups in a window, newest first. ``floor`` is the instant from which on
    the source's newest group is known at any time; ``None`` when that is the whole window."""

    groups: list[BodyValue]
    floor: datetime | None


class BodyBefore(NamedTuple):
    """One source before an instant: its newest group, and its newest readable one."""

    latest: BodyValue | None
    readable: BodyValue | None


@dataclass(frozen=True, slots=True)
class BodyReader:
    metric: str
    # The newest group before ``stop``, unreadable or not: all the profile asks for.
    latest: Callable[[AsyncSession, datetime], Awaitable[BodyValue | None]]
    before: Callable[[AsyncSession, datetime], Awaitable[BodyBefore]]
    # Groups in ``[start, stop)``, at most ``limit`` of them.
    window: Callable[[AsyncSession, datetime, datetime, int], Awaitable[BodyWindow]]


def _window(groups: list[BodyValue], limit: int) -> BodyWindow:
    return BodyWindow(groups, groups[-1].measured_at if len(groups) >= limit else None)


type RowFloor = Callable[[AsyncSession, datetime | None, datetime, int], Awaitable[datetime | None]]


def _row_floor(at: InstrumentedAttribute, source: ColumnElement[bool]) -> RowFloor:
    """The lower bound that leaves a source at most ``rows`` rows in ``[start, stop)``.

    SQL cannot limit a stream by groups, and a row limit could cut one in half. This finds
    the instant of the first row too many; reading only what is newer keeps every group whole
    and lets the database fetch and sort no more than ``rows``. ``None``: they all fit.
    """

    async def floor(
        session: AsyncSession, start: datetime | None, stop: datetime, rows: int
    ) -> datetime | None:
        statement = select(at).where(source, at < stop).order_by(at.desc()).offset(rows).limit(1)
        if start is not None:
            statement = statement.where(at >= start)
        excess = as_utc(await session.scalar(statement))
        return None if excess is None else excess + timedelta(microseconds=1)

    return floor


def _streamed(
    metric: str,
    groups: GroupsRead,
    row_floor: RowFloor,
) -> BodyReader:
    async def latest(session: AsyncSession, stop: datetime) -> BodyValue | None:
        for limit in page_sizes():
            try:
                async with aclosing(groups(session, stop, None, limit)) as stream:
                    async for group in stream:
                        return group
                    return None
            except ReadCutShort:
                continue  # from the start: one statement decides the whole answer
        return None

    async def before(session: AsyncSession, start: datetime) -> BodyBefore:
        newest = None
        near = await row_floor(session, None, start, FIRST_ROWS)
        # Only a source whose newest rows are all unusable is read further back, like the
        # profile's own read.
        for floor in (None,) if near is None else (near, None):
            async with aclosing(groups(session, start, floor, None)) as stream:
                async for group in stream:
                    newest = newest or group
                    if not group.unreadable:
                        return BodyBefore(newest, group)
        return BodyBefore(newest, None)

    async def window(
        session: AsyncSession, start: datetime, stop: datetime, limit: int
    ) -> BodyWindow:
        found: list[BodyValue] = []
        floor = await row_floor(session, start, stop, limit * ROWS_PER_GROUP)
        async with aclosing(groups(session, stop, floor or start, None)) as stream:
            async for group in stream:
                found.append(group)
                if len(found) >= limit:
                    return _window(found, limit)
        if floor is None:
            return BodyWindow(found, None)
        if found:
            # Not ``floor``: between it and the oldest group this source's value is unknown.
            return BodyWindow(found, found[-1].measured_at)
        # All those rows without a group: the newest one is found as the profile finds it.
        newest = await latest(session, stop)
        if newest is None or newest.measured_at < start:
            return BodyWindow([], None)
        return BodyWindow([newest], newest.measured_at)

    return BodyReader(metric, latest, before, window)


def _google_weight(sources: DashboardSources, policy: Policy) -> BodyReader:
    eligibility = sources.normalized(Weight, "weight")

    async def groups(
        session: AsyncSession, stop: datetime, start: datetime | None, limit: int | None
    ) -> Groups:
        found = weight_groups(session, stop, eligibility, policy=policy, start=start, limit=limit)
        async with aclosing(found) as stream:
            async for measured_at, kilograms in stream:
                yield BodyValue(
                    "weight",
                    measured_at,
                    kilograms,
                    "Google",
                    "device",
                    GOOGLE_RANK,
                    CONFLICT if kilograms is None else (),
                )

    return _streamed("weight", groups, _raw_floor("weight"))


def _raw_floor(data_type: str) -> RowFloor:
    return _row_floor(RawHealthData.source_start_time, RawHealthData.data_type == data_type)


class _GoogleScalar(NamedTuple):
    """A profile metric read from one Google data type: its value fields and unit scale."""

    data_type: str
    metric: str
    fields: tuple[str, ...]
    scale: float


_GOOGLE_SCALARS = (
    _GoogleScalar("height", "height", ("heightMillimeters",), 0.1),
    _GoogleScalar("body-fat", "body_fat", ("percentage",), 1),
)


class _ScalarGroup:
    """One instant's Google rows, in constant space per data source.

    Only finite nonnegative values can conflict or count before another source's. Without
    any, a supplied negative still makes a counted group (value ``None``); a group without
    any supplied value is unreadable.
    """

    def __init__(self, scalar: _GoogleScalar, measured_at: datetime) -> None:
        self.scalar, self.measured_at, self.tied = scalar, measured_at, TiedReadings()

    def add(self, record: dict, name: str) -> None:
        data_type, _, fields, scale = self.scalar
        supplied = first_number(payload_for(RecordType(data_type), record), fields, parse=number)
        # Check the source Decimal before conversion can underflow its sign away.
        # Nonfinite values keep finite_scale's existing missing-value behavior.
        negative = supplied is not None and supplied.is_finite() and supplied < 0
        value = None if supplied is None or negative else finite_scale(supplied, scale)
        self.tied.add(record, name, value, supplied=supplied is not None)

    def result(self, policy: Policy) -> BodyValue:
        counted = self.tied.counted(self.scalar.metric, policy)
        return BodyValue(
            self.scalar.metric,
            self.measured_at,
            None if counted.conflicting else counted.value,
            "Google",
            "device",
            GOOGLE_RANK,
            CONFLICT if counted.conflicting else (),
            # Unlike weight, an invalid group never lets the profile revive an older value.
            unreadable=not counted.supplied,
        )


def _google_scalar(sources: DashboardSources, scalar: _GoogleScalar, policy: Policy) -> BodyReader:
    async def groups(
        session: AsyncSession, stop: datetime, start: datetime | None, limit: int | None
    ) -> Groups:
        bounds = [RawHealthData.source_start_time < stop]
        if start is not None:
            bounds.append(RawHealthData.source_start_time >= start)
        at, name = RawHealthData.source_start_time, RawHealthData.google_data_point_id
        statement = select(at, name, RawHealthData.raw_json).where(
            RawHealthData.data_type == scalar.data_type,
            *bounds,
            sources.raw((scalar.data_type,), probe_quarantine=True),
        )
        rows = newest_rows(session, statement, at, name, limit=limit)
        group = None
        async with aclosing(rows):
            async for when, record_name, record in rows:
                measured_at = as_utc(when)
                if measured_at is None:  # never: the time bound excludes a missing time
                    continue
                if group is None or measured_at != group.measured_at:
                    if group is not None:
                        yield group.result(policy)
                    group = _ScalarGroup(scalar, measured_at)
                group.add(record, record_name)
            if group is not None:
                yield group.result(policy)

    return _streamed(scalar.metric, groups, _raw_floor(scalar.data_type))


def _projected_weight(provider: str, source: str, origin: BodyOrigin, rank: int) -> BodyReader:
    """Weight from a provider with its own archive or sample-data rows.

    Sample data uses the first row at each instant. Apple, like Google, ignores negatives
    and reports conflicting valid weights at the same instant instead of choosing one.
    """

    at, name = Weight.timestamp, Weight.google_data_point_id

    def rows_of(stop: datetime, start: datetime | None) -> Select[datetime, str, Decimal]:
        bounds = [Weight.timestamp < stop]
        if start is not None:
            bounds.append(Weight.timestamp >= start)
        return select(at, name, Weight.kilograms).where(
            Weight.provider == provider, *bounds, Weight.is_quarantined.is_(False)
        )

    def value_of(timestamp: datetime, _name: str, kilograms: Decimal) -> BodyValue:
        value = finite_number(kilograms)
        shown = label(source) or source
        return BodyValue(
            "weight", as_utc(timestamp), value, shown, origin, rank, unreadable=value is None
        )

    async def latest_sample(session: AsyncSession, stop: datetime) -> BodyValue | None:
        # Only the sample archive can decide a group from its first row.
        newest = rows_of(stop, None).order_by(at.desc(), name.desc()).limit(1)
        row = (await session.execute(newest)).first()
        return None if row is None else value_of(*row)

    async def groups(
        session: AsyncSession, stop: datetime, start: datetime | None, limit: int | None
    ) -> Groups:
        rows = newest_rows(session, rows_of(stop, start), at, name, limit=limit)
        group = None
        async with aclosing(rows):
            async for row in rows:
                if provider == APPLE and row.kilograms.is_finite() and row.kilograms < 0:
                    continue
                candidate = value_of(*row)
                if group is None or group.measured_at != candidate.measured_at:
                    if group is not None:
                        yield group
                    group = candidate
                elif provider == APPLE and not candidate.unreadable:
                    if group.unreadable:
                        group = candidate
                    elif group.value != candidate.value:
                        group = replace(group, value=None, uncertainties=CONFLICT)
            if group is not None:
                yield group

    floor = _row_floor(Weight.timestamp, Weight.provider == provider)
    reader = _streamed("weight", groups, floor)
    return reader if provider == APPLE else replace(reader, latest=latest_sample)


def _manual_value(metric: str, measured_at: datetime, value: Decimal | None) -> BodyValue:
    return BodyValue(
        metric,
        as_utc(measured_at),
        finite_number(value),
        "Manuel",
        "manual",
        MANUAL_RANK,
        CONFLICT if value is None else (),
    )


def _manual(metric: str) -> BodyReader:
    async def latest(session: AsyncSession, stop: datetime) -> BodyValue | None:
        found = await latest_measurement_value(session, metric, stop)
        return None if found is None else _manual_value(metric, *found)

    async def before(session: AsyncSession, start: datetime) -> BodyBefore:
        found = await latest(session, start)  # a manual entry is never unreadable
        return BodyBefore(found, found)

    async def window(
        session: AsyncSession, start: datetime, stop: datetime, limit: int
    ) -> BodyWindow:
        found = await measurement_groups(session, metric, start, stop, limit)
        return _window([_manual_value(metric, at, value) for at, value in found], limit)

    return BodyReader(metric, latest, before, window)


@dataclass(frozen=True, slots=True)
class BodyScope:
    """Which optional sources count: Apple when its archive is read, the sample data when
    the sample archive is (both are part of the selected archives). ``policy`` orders the
    sources Google delivers when several have a measurement at one instant."""

    apple: bool = False
    sample: bool = True
    policy: Policy = Policy()

    @classmethod
    def of(cls, archives: Collection[ArchiveReaders], policy: Policy) -> BodyScope:
        return cls(
            policy=policy,
            apple=APPLE_ARCHIVE in archives,
            sample=any(archive.name == "demo" for archive in archives),
        )


def body_readers(sources: DashboardSources, scope: BodyScope) -> tuple[BodyReader, ...]:
    """Every source of the four body metrics, in the profile's reading order."""
    readers = [_google_weight(sources, scope.policy)]
    readers.extend(_google_scalar(sources, scalar, scope.policy) for scalar in _GOOGLE_SCALARS)
    if scope.sample:
        readers.append(_projected_weight(DEMO, DEMO, "sample", SAMPLE_RANK))
    readers.extend(_manual(metric) for metric in METRICS)
    if scope.apple:
        readers.append(_projected_weight(APPLE, HEALTH_KIT, "device", APPLE_RANK))
    return tuple(readers)


def _newest(values: Iterable[BodyValue | None]) -> BodyValue | None:
    """The profile's choice between its sources' newest groups."""
    newest = None
    for value in values:
        if value is not None and not value.unreadable and value.wins_over(newest):
            newest = value
    return newest


async def dashboard_profile(
    session: AsyncSession,
    stop: datetime,
    sources: DashboardSources,
    scope: BodyScope | None = None,
    *,
    origin: bool = False,
) -> dict[str, ProfileMeasurement]:
    readers = body_readers(sources, scope or BodyScope())
    newest: dict[str, BodyValue] = {}
    for reader in readers:
        value = _newest((newest.get(reader.metric), await reader.latest(session, stop)))
        if value is not None:
            newest[reader.metric] = value
    return {metric: value.profile_item(origin=origin) for metric, value in newest.items()}


class UnreadableGroup(NamedTuple):
    """An instant whose only records are unreadable, and what the profile shows from then on."""

    record: BodyValue
    profile: BodyValue | None


@dataclass(frozen=True, slots=True)
class BodySeries:
    """What the profile shows at any time in the window is the newest of ``before``, ``points``
    and ``unreadable`` up to then: the point itself, or the unreadable group's ``profile``."""

    points: list[BodyValue]  # oldest first
    before: BodyValue | None
    unreadable: list[UnreadableGroup]  # oldest first; the first may precede the window
    truncated: bool


async def body_series(
    session: AsyncSession,
    start: datetime,
    stop: datetime,
    readers: Iterable[BodyReader],
    limit: int,
) -> dict[str, BodySeries]:
    """Per metric every instant in ``[start, stop)`` and the newest readable group before it.

    Each reader returns at most ``limit + 1`` groups. A metric with more instants than
    ``limit``, points and unreadable ones together, keeps only its newest ``limit``, is
    ``truncated`` and has no ``before``. So is one with a source that has more rows in the
    window than its reader may fetch (``ROWS_PER_GROUP``): it starts at the oldest group of
    that read. What precedes the window, ``before`` and at most one unreadable group, does not
    count towards ``limit``.
    """
    windows: dict[str, list[BodyWindow]] = {metric: [] for metric in METRICS}
    befores: dict[str, list[BodyBefore]] = {metric: [] for metric in METRICS}
    for reader in readers:
        window = await reader.window(session, start, stop, limit + 1)
        # A source cut inside the window needs no older state: its floor comes first.
        cut = window.floor is not None
        before = BodyBefore(None, None) if cut else await reader.before(session, start)
        windows[reader.metric].append(window)
        befores[reader.metric].append(before)
    return {metric: _merge(windows[metric], befores[metric], limit) for metric in METRICS}


def _merge(windows: list[BodyWindow], befores: list[BodyBefore], limit: int) -> BodySeries:
    instants: dict[datetime, dict[int, BodyValue]] = {}
    for source, window in enumerate(windows):
        for group in window.groups:
            instants.setdefault(group.measured_at, {})[source] = group
    # Before a cut source's floor nothing is known of it, so the metric starts there.
    floor = max((window.floor for window in windows if window.floor is not None), default=None)
    listed = sorted(at for at in instants if floor is None or at >= floor)
    whole = floor is None and len(listed) <= limit
    kept = set(listed[-limit:])

    points: list[BodyValue] = []
    unreadable: list[UnreadableGroup] = []
    # Each source's newest group so far: what the profile chooses between at that time.
    newest = [before.latest for before in befores]
    if whole and (hidden := _unreadable(newest)):
        unreadable.append(hidden)
    for at in sorted(instants):
        for source, group in instants[at].items():
            newest[source] = group
        if at not in kept:
            continue
        if point := _newest(instants[at].values()):
            points.append(point)
        elif hidden := _unreadable(newest):
            unreadable.append(hidden)
    before = _newest(before.readable for before in befores) if whole else None
    return BodySeries(points, before, unreadable, not whole)


def _unreadable(newest: Iterable[BodyValue | None]) -> UnreadableGroup | None:
    """The last of the sources' newest groups, if nothing readable was measured with it."""
    known = [value for value in newest if value is not None]
    last = max(known, key=lambda value: (value.measured_at, value.rank), default=None)
    if last is None or _newest(v for v in known if v.measured_at == last.measured_at):
        return None
    return UnreadableGroup(last, _newest(known))
