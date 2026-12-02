"""Select Apple step representations before applying device and channel precedence."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import cast
from zoneinfo import ZoneInfo

from sqlalchemy import Row, Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.apple.records import EXPORT, HAE, QUANTITY
from app.core.providers import APPLE, HEALTH_KIT
from app.core.timeutil import as_utc
from app.models.apple import AppleRawRecord
from app.models.health import Steps
from app.services.readers import (
    ArchiveBounds,
    ArchiveTrace,
    DashboardWindow,
    InputEvidence,
    StepWindow,
    checked_dates,
    raw_reference,
)

from .apple_coverage import CountedInterval, Interval, largest_disjoint_total, merged_stream
from .apple_normalize_values import channel_of
from .apple_raw_reading import latest_hae_metric
from .apple_sleep import apple_input_id, single_raw_version
from .apple_step_buckets import DAILY_LABEL, day_bounds, source_offset, source_zone

type Device = tuple[str | None, str | None]
type DeviceGroup = tuple[str | None, Device]
type Hour = tuple[str | None, date, int, int]
type HourTerms = dict[Hour, list[_StepTerm]]
type DayTotals = dict[tuple[date, str | None], dict[Device, float]]
type _StepColumns = tuple[
    str | None,
    str | None,
    datetime,
    datetime,
    Decimal,
    str | None,
    bool,
    str | None,
    str | None,
    str | None,
    datetime | None,
    datetime | None,
]

_MIN = datetime.min.replace(tzinfo=UTC)
_MAX = datetime.max.replace(tzinfo=UTC)
# Two civil offsets may differ by up to 48 hours. Older projections also
# retain their old interval, so both their date and time ranges are considered.
_MARGIN = timedelta(days=2)

_RAW = AppleRawRecord
_ROW = Steps
_JOIN = _RAW.id == latest_hae_metric(_ROW.google_data_point_id)
_AGGREGATION = func.coalesce(func.lower(func.trim(_RAW.body["aggregation"].as_string())), "")
_DAILY = or_(_AGGREGATION.contains("day"), _AGGREGATION == DAILY_LABEL)
_ELIGIBLE = (
    _ROW.provider == APPLE,
    _ROW.is_quarantined.is_(False),
    _ROW.end_time >= _ROW.start_time,
)


@dataclass
class _Coverage:
    """Daily totals cover one entire source-local day for their channel and device."""

    fixed: list[Interval] = field(default_factory=list[Interval])
    dates: set[date] = field(default_factory=set[date])
    by_offset: dict[tzinfo, list[Interval]] = field(default_factory=dict[tzinfo, list[Interval]])

    def _merged(self, clock: tzinfo) -> list[Interval]:
        merged: list[Interval] = []
        for left, right in sorted([*self.fixed, *(day_bounds(day, clock) for day in self.dates)]):
            if merged and left <= merged[-1][1]:
                merged[-1] = merged[-1][0], max(right, merged[-1][1])
            else:
                merged.append((left, right))
        return merged

    def uncovered(self, start: datetime, stop: datetime, clock: tzinfo) -> Iterator[Interval]:
        if clock not in self.by_offset:
            self.by_offset[clock] = self._merged(clock)
        intervals = self.by_offset[clock]
        first = bisect_right(intervals, start, key=lambda span: span[1])
        if start == stop:
            if first == len(intervals) or start < intervals[first][0]:
                yield start, stop
            return
        for index in range(first, len(intervals)):
            left, right = intervals[index]
            if left >= stop:
                break
            if start < left:
                yield start, left
            start = right
        if start < stop:
            yield start, stop


@dataclass(frozen=True)
class _Step:
    channel: str | None
    device: Device
    start: datetime
    end: datetime
    count: float
    clock: tzinfo
    daily: bool
    zone: ZoneInfo | None
    has_interval: bool

    @classmethod
    def from_row(cls, row: Row[*_StepColumns] | _StepColumns) -> _Step:
        (
            key,
            device,
            left,
            right,
            count,
            offset,
            daily,
            iana,
            alternate_iana,
            raw_device,
            raw_start,
            raw_end,
        ) = row
        channel = channel_of(key)
        start = as_utc(raw_start if daily and raw_start is not None else left)
        return cls(
            channel,
            (device, raw_device),
            start,
            as_utc(right),
            float(count),
            source_offset(offset) if channel == HAE and (daily or offset) else UTC,
            daily,
            source_zone(iana) or source_zone(alternate_iana) if daily else None,
            not daily and (channel == EXPORT or (channel == HAE and raw_end is not None)),
        )


@dataclass(frozen=True)
class _StepTerm:
    device: Device
    span: Interval
    count: float
    timed: bool
    daily: bool


def _query() -> Select[*_StepColumns]:
    point = _RAW.body["point"]
    return (
        select(
            _ROW.source_record_id,
            _ROW.device,
            _ROW.start_time,
            _ROW.end_time,
            _ROW.count,
            _ROW.source_timezone,
            _DAILY,
            point["timeZone"].as_string(),
            point["timezone"].as_string(),
            point["device"].as_string(),
            _RAW.start_time,
            _RAW.end_time,
        )
        .outerjoin(_RAW, _JOIN)
        .where(*_ELIGIBLE)
    )


def _traced_query(base: Select[*_StepColumns]):
    origin = aliased(AppleRawRecord, name="step_origin")
    return (
        base.select_from(_ROW)
        .add_columns(_ROW.id, origin.id, origin.body_sha256, _RAW.id, _RAW.body_sha256)
        .outerjoin(origin, origin.id == single_raw_version(_ROW.google_data_point_id, QUANTITY))
    )


def _step_origins(row: Row) -> tuple[str | None, ...]:
    identifier, raw_id, sha, metadata_id, metadata_sha = row[-5:]
    start, end, count = row[2:5]
    witness = apple_input_id(
        "steps", identifier, raw_id, sha, (("count", count),), as_utc(start), as_utc(end)
    )
    # This join supplies HAE coverage and device metadata. With multiple raw
    # versions it cannot certify which version produced the normalized count.
    if metadata_id is None:
        return (witness,)
    # Keep a missing witness in the candidate, including when it travels via a mask.
    metadata = raw_reference("apple", metadata_id, metadata_sha) if metadata_id > 0 else None
    return (witness, metadata) if metadata != witness else (witness,)


@dataclass
class _StepEvidence:
    days: dict[date, set[str | None]] = field(default_factory=lambda: defaultdict(set))
    offset_masks: dict[DeviceGroup, dict[date, set[str | None]]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(set))
    )

    def add_masks(self, group: DeviceGroup, span: Interval, clock: tzinfo, zone: ZoneInfo) -> None:
        # IANA masks already contribute a daily term on every intersected
        # display day. An offset-only mask may belong to another civil date.
        start, stop = span
        for day, ids in self.offset_masks.get(group, {}).items():
            left, right = day_bounds(day, clock)
            if start == stop and left <= start < right:
                self.days[start.astimezone(zone).date()].update(ids)
            elif (begin := max(left, start)) < (end := min(right, stop)):
                for local, _ in StepWindow(left, right, 0, begin, end).hourly_terms(zone):
                    self.days[local.date()].update(ids)


def _timed_terms(
    step: _Step,
    zone: ZoneInfo,
    span: Interval,
    included: Interval,
    hours: HourTerms,
    days: set[date] | None = None,
) -> None:
    start, stop = included
    if span[0] == span[1]:
        local = start.astimezone(zone)
        if days is not None:
            days.add(local.date())
        hours[step.channel, local.date(), local.hour, local.fold].append(
            _StepTerm(step.device, span, step.count, False, step.daily)
        )
        return
    # Bucket counts give no within-bucket timing. Allocate uniformly by elapsed seconds.
    allocation = StepWindow(*span, step.count, start, stop)
    for local, (_, seconds, duration) in allocation.hourly_terms(zone):
        if days is not None:
            days.add(local.date())
        left = as_utc(local)
        hours[step.channel, local.date(), local.hour, local.fold].append(
            _StepTerm(
                step.device,
                (left, left + timedelta(seconds=seconds)),
                step.count * (seconds / duration),
                step.has_interval,
                step.daily,
            )
        )


@dataclass
class _StepBuckets:
    hours: HourTerms = field(default_factory=lambda: defaultdict(list))
    undivided: DayTotals = field(default_factory=lambda: defaultdict(lambda: defaultdict(float)))


def _daily_step(
    step: _Step,
    window: DashboardWindow,
    zone: ZoneInfo,
    covered: _Coverage,
    buckets: _StepBuckets,
    days: set[date] | None = None,
) -> date | None:
    day = step.start.astimezone(step.zone or step.clock).date()
    if step.zone is None:
        covered.dates.add(day)
        if window.first <= day < window.following:
            buckets.undivided[day, step.channel][step.device] += step.count
            if days is not None:
                days.add(day)
        return day
    left, right = day_bounds(day, step.zone)
    covered.fixed.append((left, right))
    _timed_terms(
        step,
        zone,
        (left, right),
        (max(left, window.start), min(right, window.stop)),
        buckets.hours,
        days,
    )
    return None


async def step_days(
    session: AsyncSession,
    window: DashboardWindow,
    zone: ZoneInfo,
    *,
    trace: ArchiveTrace | None = None,
) -> tuple[dict[date, float], list[float | None]]:
    """Daily buckets replace that device's timed coverage, independent of arrival order."""
    start, stop = window.start, window.stop
    earliest, latest = start - min(_MARGIN, start - _MIN), stop + min(_MARGIN, _MAX - stop)
    query = _query()
    evidence = _StepEvidence() if trace is not None else None
    rows = await session.stream(
        (_traced_query(query) if evidence is not None else query)
        .where(
            or_(
                and_(_DAILY, _ROW.start_time >= earliest, _ROW.start_time < latest),
                and_(~_DAILY, _ROW.start_time < stop, _ROW.end_time >= start),
            )
        )
        .order_by(_DAILY.desc(), _ROW.google_data_point_id)
        .execution_options(yield_per=1000)
    )
    covered: dict[tuple[str | None, Device], _Coverage] = defaultdict(_Coverage)
    buckets = _StepBuckets()
    try:
        with checked_dates():
            async for row in rows:
                columns = row if evidence is None else cast(_StepColumns, row[:-5])
                step = _Step.from_row(columns)
                group = (step.channel, step.device)
                days: set[date] | None = set() if evidence is not None else None
                if step.daily:
                    offset_day = _daily_step(step, window, zone, covered[group], buckets, days)
                    if evidence is not None and (offset_day is not None or days):
                        origins = _step_origins(row)
                        if offset_day is not None:
                            evidence.offset_masks[group][offset_day].update(origins)
                        for day in days or ():
                            evidence.days[day].update(origins)
                    continue
                left, right = max(start, step.start), min(stop, step.end)
                if left >= right and not start <= step.start == step.end < stop:
                    continue
                coverage = covered.get(group)
                included = (
                    coverage.uncovered(left, right, step.clock) if coverage else [(left, right)]
                )
                for span in included:
                    _timed_terms(step, zone, (step.start, step.end), span, buckets.hours, days)
                if evidence is not None:
                    if coverage:
                        evidence.add_masks(group, (left, right), step.clock, zone)
                    if days:
                        origins = _step_origins(row)
                        for day in days:
                            evidence.days[day].update(origins)
    finally:
        await rows.close()
    totals, chart = _choose_days(
        buckets.hours, buckets.undivided, window.following - timedelta(days=1)
    )
    if trace is not None and evidence is not None:
        for day in totals:
            origins = evidence.days[day]
            trace.scalars[day, "steps", HEALTH_KIT] = InputEvidence(
                "apple/steps/device_channel_selection/1",
                () if None in origins else tuple(key for key in origins if key is not None),
                definition="daily_step_total",
            )
    return totals, chart


def _device_max(terms: list[_StepTerm]) -> float:
    counts: dict[Device, float] = defaultdict(float)
    for term in terms:
        counts[term.device] += term.count
    return max(counts.values())


def _hour_count(terms: list[_StepTerm]) -> float:
    if any(not term.timed for term in terms):
        return _device_max(terms)
    devices: dict[Device, list[CountedInterval]] = defaultdict(list)
    for term in terms:
        devices[term.device].append((*term.span, term.count))
    if len(devices) == 1:
        return sum(term.count for term in terms)
    return largest_disjoint_total(
        span for device in devices.values() for span in merged_stream(sorted(device))
    )


def _daily_bucket_winners(
    hours: HourTerms, counts: dict[Hour, float], undivided: DayTotals
) -> dict[date, tuple[float, str | None, dict[int, float]]]:
    bucket_days = {day for day, _ in undivided} | {
        day for (_, day, _, _), terms in hours.items() if any(term.daily for term in terms)
    }
    by_channel: dict[tuple[date, str | None], dict[int, float]] = defaultdict(
        lambda: defaultdict(float)
    )
    for (channel, day, hour, _), count in counts.items():
        if day in bucket_days:
            by_channel[day, channel][hour] += count
    winners: dict[date, tuple[float, str | None, dict[int, float]]] = {}
    for day, channel in by_channel.keys() | undivided.keys():
        chart = by_channel.get((day, channel), {})
        total = sum(chart.values())
        daily = undivided.get((day, channel))
        # An undivided total can compete for the day, but cannot enter any hour.
        if daily and (not chart or max(daily.values()) > total):
            total, chart = max(daily.values()), {}
        current = winners.get(day)
        if current is None or (total, channel == EXPORT, channel or "") > (
            current[0],
            current[1] == EXPORT,
            current[1] or "",
        ):
            winners[day] = total, channel, chart
    return winners


def _choose_days(
    hours: HourTerms, undivided: DayTotals, chart_date: date
) -> tuple[dict[date, float], list[float | None]]:
    counts = {hour: _hour_count(terms) for hour, terms in hours.items()}
    winners = _daily_bucket_winners(hours, counts, undivided)
    # Channels are alternatives within a local hour. Distinct UTC hours, including
    # the two sides of a clock fold, establish disjoint coverage.
    slots: dict[tuple[date, int, int], float] = {}
    for (_, day, hour, fold), count in counts.items():
        if day not in winners:
            slot = (day, hour, fold)
            slots[slot] = max(slots.get(slot, count), count)
    charts: dict[date, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for (day, hour, _), count in slots.items():
        charts[day][hour] += count
    totals = {day: sum(chart.values()) for day, chart in charts.items()}
    for day, (total, _, chart) in winners.items():
        totals[day] = total
        charts[day] = chart
    chart = charts.get(chart_date, {})
    return (
        {day: float(round(total)) for day, total in totals.items()},
        [round(chart[hour], 1) if hour in chart else None for hour in range(24)],
    )


async def _timed_bounds(
    session: AsyncSession, stop: datetime, zone: ZoneInfo
) -> tuple[date | None, date | None]:
    edge = case((_ROW.end_time >= stop, stop), else_=_ROW.end_time)
    left, right, point = (
        await session.execute(
            select(
                func.min(_ROW.start_time),
                func.max(case((_ROW.end_time > _ROW.start_time, edge))),
                func.max(case((_ROW.end_time == _ROW.start_time, _ROW.start_time))),
            )
            .outerjoin(_RAW, _JOIN)
            .where(*_ELIGIBLE, ~_DAILY, _ROW.start_time < stop)
        )
    ).one()
    last = max(
        (
            stamp
            for stamp in (
                as_utc(right) - timedelta(microseconds=1) if right else None,
                as_utc(point) if point else None,
            )
            if stamp is not None
        ),
        default=None,
    )
    return (
        as_utc(left).astimezone(zone).date() if left is not None else None,
        last.astimezone(zone).date() if last is not None else None,
    )


async def _visible_timed_edge(
    session: AsyncSession,
    stop: datetime,
    offsets: dict[tuple[str | None, Device], _Coverage],
    *,
    earliest: bool,
) -> datetime | None:
    # An offset-only daily winner owns a civil date, so a suppressed hourly
    # row in a different display zone can otherwise add a phantom history day.
    edge = case((_ROW.end_time >= stop, stop), else_=_ROW.end_time)
    order = _ROW.start_time if earliest else edge.desc()
    rows = await session.stream(
        _query().where(~_DAILY, _ROW.start_time < stop).order_by(order),
        execution_options={"yield_per": 1000},
    )
    best = None
    pick = min if earliest else max
    try:
        async for row in rows:
            step = _Step.from_row(row)
            upper = min(step.end, stop)
            bound = step.start if earliest else upper
            if best is not None and pick(best, bound) == best:
                break
            coverage = offsets.get((step.channel, step.device))
            included = (
                coverage.uncovered(step.start, upper, step.clock)
                if coverage
                else [(step.start, upper)]
            )
            for left, right in included:
                candidate = left if earliest or left == right else right - timedelta(microseconds=1)
                best = candidate if best is None else pick(best, candidate)
    finally:
        await rows.close()
    return best


async def _daily_bounds(
    session: AsyncSession, today: date, stop: datetime, zone: ZoneInfo
) -> tuple[ArchiveBounds, dict[tuple[str | None, Device], _Coverage]]:
    first = last = None
    offsets: dict[tuple[str | None, Device], _Coverage] = defaultdict(_Coverage)
    rows = await session.stream(
        _query()
        .where(_DAILY, _ROW.start_time < stop + min(_MARGIN, _MAX - stop))
        .execution_options(yield_per=1000)
    )
    try:
        async for row in rows:
            step = _Step.from_row(row)
            earliest = latest = step.start.astimezone(step.zone or step.clock).date()
            if step.zone is None:
                offsets[step.channel, step.device].dates.add(earliest)
            else:
                left, right = day_bounds(earliest, step.zone)
                if left >= stop:
                    continue
                earliest = left.astimezone(zone).date()
                latest = (min(right, stop) - timedelta(microseconds=1)).astimezone(zone).date()
            if earliest <= today:
                first = earliest if first is None else min(first, earliest)
                last = latest if last is None else max(last, latest)
    finally:
        await rows.close()
    return ArchiveBounds(first, last), offsets


async def step_bounds(
    session: AsyncSession, today: date, stop: datetime, zone: ZoneInfo
) -> ArchiveBounds:
    daily, offsets = await _daily_bounds(session, today, stop, zone)
    if offsets:
        start = await _visible_timed_edge(session, stop, offsets, earliest=True)
        end = await _visible_timed_edge(session, stop, offsets, earliest=False)
        first = start.astimezone(zone).date() if start is not None else None
        last = end.astimezone(zone).date() if end is not None else None
    else:
        first, last = await _timed_bounds(session, stop, zone)
    return ArchiveBounds(
        min((day for day in (first, daily.earliest) if day is not None), default=None),
        max((day for day in (last, daily.latest) if day is not None), default=None),
    )
