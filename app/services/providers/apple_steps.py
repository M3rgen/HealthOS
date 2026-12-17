"""Select Apple step representations before applying device and channel precedence."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal
from fractions import Fraction
from heapq import heappop, heappush
from itertools import count as counter
from json import loads
from typing import cast
from zoneinfo import ZoneInfo

from sqlalchemy import Row, Select, Text, and_, case, func, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.apple.records import EXPORT, HAE, QUANTITY
from app.core.daily_operands import json_operand
from app.core.daily_validity import eligible_daily
from app.core.providers import APPLE, HEALTH_KIT
from app.core.timeutil import as_utc
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.health import Steps
from app.services import readers as boundary
from app.services.readers import (
    ArchiveBounds,
    ArchiveTrace,
    DailyInputBudget,
    DashboardWindow,
    InputEvidence,
    StepWindow,
    checked_dates,
    daily_input_row,
    raw_reference,
)

from .apple_coverage import CountedInterval, Interval, largest_disjoint_total, merged_stream
from .apple_normalize_rows import STEPS, export_step_quantity, hae_quantity_choice
from .apple_normalize_values import channel_of
from .apple_raw_reading import latest_hae_metric, latest_quantity
from .apple_sleep import apple_input_id, apple_origin, single_raw_version
from .apple_step_buckets import DAILY_LABEL, day_bounds, source_offset, source_zone

type Device = tuple[str | None, str | None]
type DeviceGroup = tuple[str | None, Device]
type Hour = tuple[str | None, date, int, int]
type HourTerms = dict[Hour, list[_StepTerm]]
type DayTotals = dict[tuple[date, str | None], dict[Device, Fraction]]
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
    int | None,
    str | None,
    str | None,
    str | None,
]

_MIN = datetime.min.replace(tzinfo=UTC)
_MAX = datetime.max.replace(tzinfo=UTC)
# Two civil offsets may differ by up to 48 hours. Older projections also
# retain their old interval, so both their date and time ranges are considered.
_MARGIN = timedelta(days=2)

_RAW = AppleRawRecord
_EXPORT_RAW = aliased(AppleRawRecord, name="step_export_quantity")
_ROW = Steps
_JOIN = _RAW.id == latest_hae_metric(_ROW.google_data_point_id)
_EXPORT_JOIN = (_ROW.count == 0) & (_EXPORT_RAW.id == latest_quantity(_ROW.google_data_point_id))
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
    count: Fraction
    clock: tzinfo
    daily: bool
    zone: ZoneInfo | None
    has_interval: bool

    @classmethod
    def from_row(cls, row: Row[*_StepColumns] | _StepColumns) -> _Step | None:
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
            raw_id,
            avg,
            qty,
            export_value,
        ) = row
        if not eligible_daily("steps", count):
            return None
        if count == 0 and raw_id is not None and not _bound_step_zero(avg, qty, export_value):
            return None
        channel = channel_of(key)
        start = as_utc(raw_start if daily and raw_start is not None else left)
        return cls(
            channel,
            (device, raw_device),
            start,
            as_utc(right),
            Fraction(count),
            source_offset(offset) if channel == HAE and (daily or offset) else UTC,
            daily,
            source_zone(iana) or source_zone(alternate_iana) if daily else None,
            not daily and (channel == EXPORT or (channel == HAE and raw_end is not None)),
        )


def _bound_step_zero(avg: str | None, qty: str | None, export_value: str | None) -> bool:
    if export_value is not None:
        try:
            value, admitted = export_step_quantity(
                loads(export_value, parse_int=str, parse_float=str)
            )
        except (ValueError, RecursionError):
            return False
        return admitted and value == 0
    field, count = hae_quantity_choice(STEPS, json_operand(avg), json_operand(qty))
    return field is not None and count == 0


@dataclass(frozen=True)
class _StepTerm:
    device: Device
    span: Interval
    count: Fraction
    timed: bool
    daily: bool
    origin: boundary.Origin | None = None


def _query(*, include_ineligible: bool = False) -> Select[*_StepColumns]:
    point = _RAW.body["point"]
    point_text = _RAW.body.op("->")("point")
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
            func.coalesce(_RAW.id, _EXPORT_RAW.id),
            case((_ROW.count == 0, sql_cast(point_text.op("->")("Avg"), Text))),
            case((_ROW.count == 0, sql_cast(point_text.op("->")("qty"), Text))),
            sql_cast(_EXPORT_RAW.body.op("->")("value"), Text),
        )
        .join_from(_ROW, _RAW, _JOIN, isouter=True)
        .join_from(_ROW, _EXPORT_RAW, _EXPORT_JOIN, isouter=True)
        .where(*(_ELIGIBLE[:1] if include_ineligible else _ELIGIBLE))
    )


def _traced_query(base: Select[*_StepColumns]):
    origin = aliased(AppleRawRecord, name="step_origin")
    return (
        base.select_from(_ROW)
        # The point (unique, never null) names each origin's logical record; the nullable
        # source_record_id cannot (it may be missing, or shared by two projections).
        .add_columns(
            _ROW.google_data_point_id,
            _ROW.id,
            origin.id,
            origin.body_sha256,
            _RAW.id,
            _RAW.body_sha256,
        )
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


def _native_step_origins(
    row: Row, witnesses: tuple[str | None, ...]
) -> tuple[boundary.Origin, ...]:
    point, identifier, raw_id, sha, metadata_id, metadata_sha = row[-6:]
    primary = witnesses[0]
    if primary is None:
        return ()
    origins = (apple_origin(primary, _ROW.__tablename__, (raw_id, sha), identifier, point),)
    if len(witnesses) > 1 and witnesses[1] is not None:
        origins += (
            boundary.Origin(
                _RAW.__tablename__, str(metadata_id), metadata_sha, point, witnesses[1]
            ),
        )
    return origins


def _first_proof(origins: Iterable[boundary.Origin | None]) -> boundary.Origin | None:
    return min(
        (origin for origin in origins if origin is not None),
        key=boundary.daily_admission.logical_key,
        default=None,
    )


@dataclass
class _StepEvidence:
    days: dict[date, set[str | None]] = field(default_factory=lambda: defaultdict(set))
    offset_masks: dict[DeviceGroup, dict[date, set[str | None]]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(set))
    )
    native: dict[str, boundary.Origin] = field(default_factory=dict)
    offset_primary: dict[tuple[date, str | None, Device], boundary.Origin] = field(
        default_factory=dict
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
    included: Iterable[Interval],
) -> Iterator[_TimedTerm]:
    for start, stop in included:
        if span[0] == span[1]:
            local = start.astimezone(zone)
            yield (
                as_utc(local),
                (step.channel, local.date(), local.hour, local.fold),
                _StepTerm(step.device, span, step.count, False, step.daily),
            )
            continue
        # Bucket counts give no within-bucket timing. Allocate uniformly by elapsed seconds.
        allocation = StepWindow(*span, step.count, start, stop)
        for local, (_, included_us, duration_us) in allocation.hourly_terms(zone):
            left = as_utc(local)
            yield (
                left,
                (step.channel, local.date(), local.hour, local.fold),
                _StepTerm(
                    step.device,
                    (left, left + timedelta(microseconds=included_us)),
                    step.count * included_us / duration_us,
                    step.has_interval,
                    step.daily,
                ),
            )


type _TimedTerm = tuple[datetime, Hour, _StepTerm]
type _Tail = tuple[datetime, int, Hour, _StepTerm, Iterator[_TimedTerm], tuple[str | None, ...]]


@dataclass
class _StepSweep:
    zone: ZoneInfo
    chart_date: date
    evidence: _StepEvidence | None
    undivided_days: set[date] | None
    builder: boundary.AdmissionBuilder | None = None
    paid: boundary.PaidReplay | None = None
    hours: dict[date, HourTerms] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(list))
    )
    undivided: dict[date, DayTotals] = field(default_factory=lambda: defaultdict(dict))
    tails: list[_Tail] = field(default_factory=list)
    serial: Iterator[int] = field(default_factory=counter)
    totals: dict[date, float] = field(default_factory=dict)
    chart: list[float | None] = field(default_factory=lambda: [None] * 24)

    def add(self, terms: Iterator[_TimedTerm], origins: tuple[str | None, ...]) -> None:
        if (head := next(terms, None)) is not None:
            stamp, hour, term = head
            heappush(self.tails, (stamp, next(self.serial), hour, term, terms, origins))

    def drain(self, before: datetime | None = None) -> None:
        while self.tails and (before is None or self.tails[0][0] < before):
            stamp, _, hour, term, tail, origins = heappop(self.tails)
            # UTC offsets are strictly within ±24 hours, including around date changes.
            for day in tuple(self.hours):
                if (stamp.date() - day).days > 1:
                    self._finish_day(day)
            day = hour[1]
            if self.evidence is not None:
                self.evidence.days[day].update(origins)
                if self.builder is not None and origins and origins[0] is not None:
                    term = replace(term, origin=self.evidence.native.get(origins[0]))
            self.hours[day][hour].append(term)
            self.add(tail, origins)

    def _finish_day(self, day: date) -> None:
        if self.paid is not None and not self.paid.admitted(day, "apple.steps"):
            # A replay publishes only dates this window paid for.
            self.hours.pop(day, None)
            self.undivided.pop(day, None)
            return
        totals, chart = _choose_days(
            self.hours.pop(day, {}),
            self.undivided.pop(day, {}),
            self.chart_date,
            undivided_days=self.undivided_days,
            capture=_StepCapture(self.builder, self.evidence, self.zone.key)
            if self.builder is not None and self.evidence is not None
            else None,
        )
        self.totals.update(totals)
        if day == self.chart_date:
            self.chart = chart

    def finish(self) -> tuple[dict[date, float], list[float | None]]:
        self.drain()
        for day in self.hours.keys() | self.undivided.keys():
            self._finish_day(day)
        return dict(sorted(self.totals.items())), self.chart


def _daily_step(
    step: _Step,
    window: DashboardWindow,
    covered: _Coverage,
    sweep: _StepSweep,
    origins: tuple[str | None, ...],
) -> None:
    day = step.start.astimezone(step.zone or step.clock).date()
    if step.zone is None:
        covered.dates.add(day)
        if sweep.evidence is not None:
            sweep.evidence.offset_masks[step.channel, step.device][day].update(origins)
        if window.first <= day < window.following:
            totals = sweep.undivided[day].setdefault((day, step.channel), defaultdict(Fraction))
            totals[step.device] += step.count
            if sweep.evidence is not None:
                sweep.evidence.days[day].update(origins)
                if sweep.builder is not None and origins and origins[0] is not None:
                    native = sweep.evidence.native[origins[0]]
                    key = day, step.channel, step.device
                    previous = sweep.evidence.offset_primary.get(key)
                    logical = boundary.daily_admission.logical_key
                    if previous is None or logical(native) < logical(previous):
                        sweep.evidence.offset_primary[key] = native
        return
    left, right = day_bounds(day, step.zone)
    covered.fixed.append((left, right))
    included = ((max(left, window.start), min(right, window.stop)),)
    sweep.add(_timed_terms(step, sweep.zone, (left, right), included), origins)


def _step_scope(window: DashboardWindow):
    start, stop = window.start, window.stop
    earliest, latest = start - min(_MARGIN, start - _MIN), stop + min(_MARGIN, _MAX - stop)
    return or_(
        and_(_DAILY, _ROW.start_time >= earliest, _ROW.start_time < latest),
        and_(~_DAILY, _ROW.start_time < stop, _ROW.end_time >= start),
    )


def apple_step_exclusion_query(window: DashboardWindow):
    """Use the step reader's source-local date and range for quarantined candidates."""
    point = _RAW.body["point"]
    return (
        select(
            _ROW.id,
            _ROW.provider,
            _ROW.start_time,
            _ROW.end_time,
            _DAILY,
            _ROW.source_timezone,
            point["timeZone"].as_string(),
            point["timezone"].as_string(),
            _RAW.start_time,
        )
        .join_from(_ROW, _RAW, _JOIN, isouter=True)
        .where(
            _ELIGIBLE[0],
            _ROW.is_quarantined.is_(True),
            _ELIGIBLE[2],
            _step_scope(window),
        )
    )


@dataclass(frozen=True)
class AppleStepExclusion:
    start: datetime
    end: datetime
    daily: bool
    offset: str | None
    timezone: str | None
    alternate_timezone: str | None
    raw_start: datetime | None

    def bounds(self) -> tuple[datetime, datetime] | date:
        if not self.daily:
            return as_utc(self.start), as_utc(self.end)
        utc = as_utc(self.raw_start or self.start)
        zone = source_zone(self.timezone) or source_zone(self.alternate_timezone)
        day = utc.astimezone(zone or source_offset(self.offset)).date()
        if zone is None:
            return day
        return day_bounds(day, zone)


async def step_days(
    session: AsyncSession,
    window: DashboardWindow,
    zone: ZoneInfo,
    *,
    trace: ArchiveTrace | None = None,
) -> tuple[dict[date, float], list[float | None]]:
    """Daily buckets replace that device's timed coverage, independent of arrival order."""
    start, stop = window.start, window.stop
    query = _query()
    evidence = _StepEvidence() if trace is not None else None
    paid = trace.paid if trace is not None else None
    if paid is not None:
        # A replay reads only the rows its window paid for.
        query = query.where(database(session).among(_ROW.id, paid.ids("apple.steps", "steps")))
    rows = await session.stream(
        (_traced_query(query) if evidence is not None else query)
        .where(_step_scope(window))
        .order_by(_DAILY.desc(), case((~_DAILY, _ROW.start_time)), _ROW.google_data_point_id)
        .execution_options(yield_per=1000)
    )
    covered: dict[tuple[str | None, Device], _Coverage] = defaultdict(_Coverage)
    sweep = _StepSweep(
        zone,
        window.following - timedelta(days=1),
        evidence,
        trace.undivided_steps if trace is not None else None,
        trace.builder if trace is not None else None,
        trace.paid if trace is not None else None,
    )
    try:
        with checked_dates():
            async for row in rows:
                columns = row if evidence is None else cast(_StepColumns, row[:-6])
                step = _Step.from_row(columns)
                if step is None:
                    continue
                group = (step.channel, step.device)
                origins = _step_origins(row) if evidence is not None else ()
                if sweep.builder is not None and evidence is not None:
                    for origin in _native_step_origins(row, origins):
                        evidence.native.setdefault(origin.witness, origin)
                if step.daily:
                    _daily_step(step, window, covered[group], sweep, origins)
                    continue
                left, right = max(start, step.start), min(stop, step.end)
                if left >= right and not start <= step.start == step.end < stop:
                    continue
                coverage = covered.get(group)
                included = (
                    coverage.uncovered(left, right, step.clock) if coverage else [(left, right)]
                )
                sweep.drain(left)
                sweep.add(_timed_terms(step, zone, (step.start, step.end), included), origins)
                if evidence is not None and coverage:
                    evidence.add_masks(group, (left, right), step.clock, zone)
    finally:
        await rows.close()
    with checked_dates():
        totals, chart = sweep.finish()
    if trace is not None and evidence is not None:
        for day in totals:
            origins = evidence.days[day]
            trace.scalars[day, "steps", HEALTH_KIT] = InputEvidence(
                "apple/steps/device_channel_selection/1",
                () if None in origins else tuple(sorted(key for key in origins if key is not None)),
                definition="daily_step_total",
            )
    return totals, chart


async def preflight_steps(
    session: AsyncSession, window: DashboardWindow, budget: DailyInputBudget
) -> None:
    origin = aliased(AppleRawRecord, name="step_input_origin")
    candidates = (
        _query(include_ineligible=True)
        .where(_step_scope(window))
        .join_from(
            _ROW,
            origin,
            origin.id == single_raw_version(_ROW.google_data_point_id, QUANTITY),
            isouter=True,
        )
    )
    normalized = daily_input_row(
        session,
        _ROW.__tablename__,
        _ROW.id,
        _ROW.start_time,
        _ROW.end_time,
        _ROW.count,
        _ROW.source_record_id,
        _ROW.device,
        _ROW.source_timezone,
    )
    for probe in (
        normalized,
        daily_input_row(session, _RAW.__tablename__, _RAW.id, _RAW.body),
        daily_input_row(session, _RAW.__tablename__, _EXPORT_RAW.id, _EXPORT_RAW.body),
        daily_input_row(session, _RAW.__tablename__, origin.id, origin.body),
    ):
        await budget.preflight(
            session,
            candidates.with_only_columns(*probe.selected_columns),
        )


def _device_max(terms: list[_StepTerm], traced: bool) -> tuple[Fraction, boundary.Origin | None]:
    counts: dict[Device, Fraction] = defaultdict(Fraction)
    for term in terms:
        counts[term.device] += term.count
    winner = max(counts, key=counts.__getitem__)
    proof = _first_proof(term.origin for term in terms if term.device == winner) if traced else None
    return counts[winner], proof


def _hour_count(terms: list[_StepTerm], traced: bool) -> tuple[Fraction, boundary.Origin | None]:
    if any(not term.timed for term in terms):
        return _device_max(terms, traced)
    if traced:
        return _traced_hour(terms)
    devices: dict[Device, list[CountedInterval[Fraction]]] = defaultdict(list)
    for term in terms:
        devices[term.device].append((*term.span, term.count))
    if len(devices) == 1:
        return sum((term.count for term in terms), Fraction()), None
    return largest_disjoint_total(
        (span for device in devices.values() for span in merged_stream(sorted(device))),
        zero=Fraction(),
    ), None


def _traced_hour(terms: list[_StepTerm]) -> tuple[Fraction, boundary.Origin | None]:
    devices: dict[Device, list[_StepTerm]] = defaultdict(list)
    for term in terms:
        devices[term.device].append(term)
    if len(devices) == 1:
        return sum((term.count for term in terms), Fraction()), _first_proof(
            term.origin for term in terms
        )
    intervals, proofs = [], []
    for device in devices.values():
        ordered = sorted(device, key=lambda term: (*term.span, term.count))
        first = 0
        starts = [term.span[0] for term in ordered]
        for span in merged_stream([(*term.span, term.count) for term in ordered]):
            last = bisect_left(starts, span[1], lo=first)
            intervals.append(span)
            proofs.append(_first_proof(term.origin for term in ordered[first:last]))
            first = last
    chosen: list[int] = []
    total = largest_disjoint_total(intervals, zero=Fraction(), chosen=chosen)
    return total, _first_proof(proofs[index] for index in chosen)


def _daily_bucket_winners(
    hours: HourTerms, counts: dict[Hour, Fraction], undivided: DayTotals
) -> dict[date, tuple[Fraction, str | None, dict[int, Fraction]]]:
    bucket_days = {day for day, _ in undivided} | {
        day for (_, day, _, _), terms in hours.items() if any(term.daily for term in terms)
    }
    by_channel: dict[tuple[date, str | None], dict[int, Fraction]] = defaultdict(
        lambda: defaultdict(Fraction)
    )
    for (channel, day, hour, _), count in counts.items():
        if day in bucket_days:
            by_channel[day, channel][hour] += count
    winners: dict[date, tuple[Fraction, str | None, dict[int, Fraction]]] = {}
    for day, channel in sorted(
        by_channel.keys() | undivided.keys(),
        key=lambda item: (item[0], item[1] is None, item[1] or ""),
    ):
        chart = by_channel.get((day, channel), {})
        total = sum(chart.values(), Fraction())
        daily = undivided.get((day, channel))
        # An undivided total can compete for the day, but cannot enter any hour.
        if daily and (not chart or max(daily.values()) > total):
            total, chart = max(daily.values()), {}
        current = winners.get(day)
        if current is None or (total, channel == EXPORT) > (current[0], current[1] == EXPORT):
            winners[day] = total, channel, chart
    return winners


@dataclass(frozen=True)
class _StepCapture:
    builder: boundary.AdmissionBuilder
    evidence: _StepEvidence
    timezone: str

    def add(
        self, day: date, total: Fraction, primary: boundary.Origin | None, undivided: bool
    ) -> None:
        ids = self.evidence.days[day]
        if primary is None or None in ids:
            return
        proofs = (
            primary,
            *sorted(
                (
                    self.evidence.native[ref]
                    for ref in ids
                    if ref is not None and ref != primary.witness
                ),
                key=boundary.daily_admission.logical_key,
            ),
        )
        key = boundary.CellKey(
            day,
            self.timezone,
            APPLE,
            "steps",
            HEALTH_KIT,
            "daily_step_total",
            "apple/steps/device_channel_selection/1",
        )
        published = boundary.PublishedCell(
            key,
            total,
            round(total),
            "civil_day_summary" if undivided else "interval_allocation",
            "count",
        )
        self.builder.record_aggregate(published, proofs)


def _record_step_days(
    capture: _StepCapture,
    totals: dict[date, Fraction],
    winners: dict[date, tuple[Fraction, str | None, dict[int, Fraction]]],
    undivided: DayTotals,
    selected: Iterable[Hour],
    proofs: dict[Hour, boundary.Origin | None],
) -> None:
    contributors: dict[date, list[boundary.Origin | None]] = defaultdict(list)
    for hour in selected:
        contributors[hour[1]].append(proofs[hour])
    for day, total in totals.items():
        winner = winners.get(day)
        whole_day = winner is not None and not winner[2]
        if whole_day and winner is not None:
            channel = winner[1]
            counts = undivided[day, channel]
            device = max(counts, key=counts.__getitem__)
            primary = capture.evidence.offset_primary.get((day, channel, device))
        else:
            primary = _first_proof(contributors[day])
        capture.add(day, total, primary, whole_day)


def _choose_days(
    hours: HourTerms,
    undivided: DayTotals,
    chart_date: date,
    *,
    undivided_days: set[date] | None = None,
    capture: _StepCapture | None = None,
) -> tuple[dict[date, float], list[float | None]]:
    results = {hour: _hour_count(terms, capture is not None) for hour, terms in hours.items()}
    counts = {hour: result[0] for hour, result in results.items()}
    winners = _daily_bucket_winners(hours, counts, undivided)
    # Channels are alternatives within a local hour. Distinct UTC hours, including
    # the two sides of a clock fold, establish disjoint coverage.
    slots: dict[tuple[date, int, int], Hour] = {}
    for key, count in counts.items():
        _, day, hour, fold = key
        if day not in winners:
            slot = day, hour, fold
            previous = slots.get(slot)
            if previous is None or count > counts[previous]:
                slots[slot] = key
    charts: dict[date, dict[int, Fraction]] = defaultdict(lambda: defaultdict(Fraction))
    for key in slots.values():
        _, day, hour, _ = key
        charts[day][hour] += counts[key]
    totals = {day: sum(chart.values(), Fraction()) for day, chart in charts.items()}
    for day, (total, _, chart) in winners.items():
        totals[day] = total
        charts[day] = chart
        if undivided_days is not None and not chart:
            undivided_days.add(day)
    if capture is not None:
        selected = [
            key
            for key in counts
            if (winner := winners.get(key[1])) is not None and winner[2] and key[0] == winner[1]
        ]
        _record_step_days(
            capture,
            totals,
            winners,
            undivided,
            (*slots.values(), *selected),
            {hour: result[1] for hour, result in results.items()},
        )
    chart = charts.get(chart_date, {})
    return (
        {day: float(round(totals[day])) for day in sorted(totals)},
        [float(round(chart[hour], 1)) if hour in chart else None for hour in range(24)],
    )


async def _timed_bounds(
    session: AsyncSession,
    stop: datetime,
    zone: ZoneInfo,
    *,
    offsets: dict[tuple[str | None, Device], _Coverage] | None = None,
) -> tuple[date | None, date | None]:
    coverage = offsets or {}
    left = await _visible_timed_edge(session, stop, coverage, earliest=True)
    right = await _visible_timed_edge(session, stop, coverage, earliest=False)
    return (
        left.astimezone(zone).date() if left is not None else None,
        right.astimezone(zone).date() if right is not None else None,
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
            if step is None:
                continue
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
            if step is None:
                continue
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
    first, last = await _timed_bounds(session, stop, zone, offsets=offsets)
    return ArchiveBounds(
        min((day for day in (first, daily.earliest) if day is not None), default=None),
        max((day for day in (last, daily.latest) if day is not None), default=None),
    )
