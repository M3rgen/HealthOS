"""Current step/sleep intervals and their civil-window allocation, shared by readers.

Candidate eligibility and source resolution belong to callers. Canonical evidence can
retain a missing step count on its current raw bounds; the dashboard requires a value.
Represent whole-interval and hourly shares with integer microseconds.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import (
    ColumnElement,
    TextClause,
    and_,
    case,
    false,
    func,
    literal_column,
    text,
    true,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.daily_validity import publish_ratio
from app.db.dialect import database_operation
from app.models.health import SleepSession

from .current_sleep import read_current_sleep, sleep_wake_window
from .current_steps import read_exact_current_steps_with_field

_MICROSECOND = timedelta(microseconds=1)
HOUR = timedelta(hours=1)


def shift_bounded(moment: datetime, delta: timedelta) -> datetime:
    try:
        return moment + delta
    except OverflowError:
        return (datetime.max if delta > timedelta(0) else datetime.min).replace(tzinfo=UTC)


def utc_hour(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def hour_runs(buckets: Iterable[datetime]) -> list[tuple[datetime, datetime]]:
    """Consecutive hours as [first, after last) ranges, one index range each."""
    ranges: list[tuple[datetime, datetime]] = []
    for bucket in sorted(buckets):
        stop = shift_bounded(bucket, HOUR)
        if ranges and ranges[-1][1] == bucket:
            ranges[-1] = (ranges[-1][0], stop)
        else:
            ranges.append((bucket, stop))
    return ranges


def interval_window(kind: str, left: Any, right: Any, start: datetime, stop: datetime):
    """The same half-open predicates for SQL candidates and validated payload dates."""
    if kind == "sleep":
        return sleep_wake_window(right, start, stop)
    return left < stop, right > start


def raw_interval_window(kind: str, raw: Any, start: datetime, stop: datetime):
    """``interval_window`` on a raw row's source bounds, plus the bound its index can use.

    The ``(data_type, source_start_time)`` index bounds an interval only from above, so
    every older interval of the type is fetched and dropped. Both windows require
    ``source_end_time >= start``, so the end is present and ``COALESCE(end, start) >= start``
    holds for every row they keep: the added predicate selects nothing else, and lets
    ``ix_raw_health_data_type_freshness`` start the scan at ``start``.
    """
    left, right = raw.source_start_time, raw.source_end_time
    return (*interval_window(kind, left, right, start, stop), func.coalesce(right, left) >= start)


# A step interval longer than this is "long"; the few there are have a partial index of
# their own (``ix_raw_health_data_long_steps``, migration 20261116_0041), whose predicate is
# ``step_is_long`` word for word (``LONG_STEP_SQL``).
LONG_STEP = timedelta(days=1)
LONG_STEPS_INDEX = "ix_raw_health_data_long_steps"
# Whether the long steps' index is valid, as a condition the planner evaluates once per part
# (an uncorrelated EXISTS: a one-time filter, so a part it rules out is never executed).
LONG_STEPS_VALID = (
    "EXISTS (SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = current_schema() "
    f"AND c.relname = '{LONG_STEPS_INDEX}' AND i.indisvalid)"
)
# Bounds within the years the application can hold (1-9999): only there are they subtracted.
_FIRST = "'0001-01-01 00:00:00+00'::timestamptz"
_PAST_LAST = "'10000-01-01 00:00:00+00'::timestamptz"
# Only step rows can be long: the type is part of the expression, so the statistics on it
# (migration 20261116_0041) count the long step rows among all rows, and every constant is
# written into the statement, so even a generic plan can use the partial index.
LONG_STEP_SQL = (
    "CASE WHEN data_type <> 'steps' THEN false "
    f"WHEN source_start_time >= {_FIRST} AND source_start_time < {_PAST_LAST} "
    f"AND source_end_time >= {_FIRST} AND source_end_time < {_PAST_LAST} "
    "THEN (source_end_time - source_start_time) > interval '1 day' ELSE true END"
)


def step_is_long(raw: Any):
    """A step row longer than ``LONG_STEP``, or not measurable: a bound missing, infinite or
    outside the years 1-9999 (``LONG_STEP_SQL``; any other type is never long).

    Only bounds in that range are subtracted, so neither this nor the index predicate can
    raise for any row the database accepts (a difference of two far-apart timestamps
    overflows ``interval``; PostgreSQL before 17 refuses infinite ones). Such rows count as
    long, which keeps them out of the closed range and in the long part.
    """
    left, right = raw.source_start_time, raw.source_end_time
    first, past_last = literal_column(_FIRST), literal_column(_PAST_LAST)
    measurable = and_(left >= first, left < past_last, right >= first, right < past_last)
    return case(
        (raw.data_type != literal_column("'steps'"), false()),
        (measurable, (right - left) > literal_column("interval '1 day'")),
        else_=true(),
    )


def raw_step_window_parts(raw: Any, start: datetime, stop: datetime):
    """``raw_interval_window("steps", ...)`` split in two disjoint parts, each bounded on
    both sides by an index, for PostgreSQL readers (a union of the two is the same rows).

    ``raw_interval_window`` bounds the ``COALESCE(end, start)`` index from below only, so an
    older window read every later step row up to today. A finite interval of at most
    ``LONG_STEP`` that meets the window ends before ``stop + LONG_STEP``: that bound closes the
    range. The others, which can start any time before, come from their own small index.
    """
    left, right = raw.source_start_time, raw.source_end_time
    window = raw_interval_window("steps", raw, start, stop)
    longer = step_is_long(raw)
    try:
        bounded = (func.coalesce(right, left) < stop + LONG_STEP,)
    except OverflowError:  # a window ending at the calendar's end: nothing later to leave out
        bounded = ()
    # The long part leaves out the COALESCE bound (implied by ``end > start`` there): with it
    # the planner, which has no statistics for an interval's length, reads the one-sided
    # freshness range instead of the long rows' own index.
    return (
        (*window, ~longer, *bounded),
        (*interval_window("steps", left, right, start, stop), longer),
    )


@database_operation
def step_window_parts(
    session: AsyncSession, raw: Any, start: datetime, stop: datetime
) -> tuple[tuple[ColumnElement[bool] | TextClause, ...], ...]:
    """The step window in two disjoint parts, each a closed range of an index, while the
    long steps' index is valid; otherwise the window as one part, as before migration
    20261116_0041 (the same rows, bounded from below only).

    The long part has no other bound: without its index (left for later by an upgrade, or
    invalid after an interrupted build) it would read every step row. The choice is made in
    the statement itself, so a read sends no extra query.
    """
    valid = text(LONG_STEPS_VALID)
    short, long = raw_step_window_parts(raw, start, stop)
    whole = raw_interval_window("steps", raw, start, stop)
    return ((*short, valid), (*long, valid), (*whole, text(f"NOT {LONG_STEPS_VALID}")))


type StepTerm = tuple[Decimal | Fraction | int | None, int, int]


def admitted_step_share(term: StepTerm) -> Fraction | None:
    count, included, duration = term
    if count is None or count < 0 or duration <= 0 or included <= 0:
        return None
    share = Fraction(count)
    if included != duration:
        share = share * included / duration
    return share if publish_ratio(share) is not None else None


@dataclass
class _DayPortions:
    local: datetime
    included: int = 0
    hours: dict[int, int] = field(default_factory=dict)
    end: datetime | None = None

    @property
    def span(self) -> tuple[datetime, datetime]:
        """The UTC hull of this date's pieces. A rollback across midnight leaves a hole
        (the repeated hour of the previous date) that no piece of this date occupies."""
        return self.local.astimezone(UTC), self.end or self.local.astimezone(UTC)


@dataclass(frozen=True)
class StepWindow:
    left: datetime
    right: datetime
    count: Decimal | Fraction | int | None
    start: datetime
    stop: datetime
    field: str | None = None

    @property
    def term(self) -> StepTerm:
        return (
            self.count,
            (self.stop - self.start) // _MICROSECOND,
            (self.right - self.left) // _MICROSECOND,
        )

    def day_terms(
        self, zone: ZoneInfo, *, bucket_day: date | None = None
    ) -> Iterator[tuple[datetime, StepTerm, dict[int, int]]]:
        """Gate the whole civil share before using any of its hourly portions."""
        for parts, term in self.day_shares(zone, bucket_day=bucket_day):
            yield parts.local, term, parts.hours

    def day_shares(
        self, zone: ZoneInfo, *, bucket_day: date | None = None
    ) -> Iterator[tuple["_DayPortions", StepTerm]]:
        """``day_terms`` with each date's pieces, for callers that also need their span."""
        for parts in self.day_portions(zone, bucket_day=bucket_day):
            term = self.day_term(parts)
            if admitted_step_share(term) is not None:
                yield parts, term

    def day_term(self, parts: _DayPortions) -> StepTerm:
        return self.count, parts.included, self.term[2]

    def day_portions(
        self, zone: ZoneInfo, *, bucket_day: date | None = None
    ) -> Iterator[_DayPortions]:
        """Every piece of the window assigned by its own local date, ungated.

        Within one civil window a rollback across midnight returns to the previous date:
        those pieces belong to that date, not to the window's date."""
        days: dict[date, _DayPortions] = {}
        for local, (_, included, _) in self.hourly_terms(zone):
            utc_day = local.astimezone(UTC).date().toordinal()
            # An offset rollback can return to a previous date. A date more than
            # one day behind the UTC cursor cannot recur.
            while days and (earliest := next(iter(days))).toordinal() < utc_day - 1:
                yield days.pop(earliest)
            day = local.date()
            parts = days.get(day)
            if parts is None:
                parts = days[day] = _DayPortions(local)
            parts.included += included
            parts.end = local.astimezone(UTC) + timedelta(microseconds=included)
            if day == bucket_day:
                parts.hours[local.hour] = parts.hours.get(local.hour, 0) + included
        yield from days.values()

    def civil_portion(self, zone: ZoneInfo, day: date) -> _DayPortions | None:
        """The ungated pieces of this window whose local date is ``day``, if any."""
        return next((parts for parts in self.day_portions(zone) if parts.local.date() == day), None)

    def hourly_terms(self, zone: ZoneInfo):
        """Stream UTC durations within one civil date/hour and constant UTC offset.

        Repeated hours keep the same label; callers merge their contributions into
        the existing 24 buckets. No contribution is rounded or retained here.
        """
        cursor = self.start
        duration = (self.right - self.left) // _MICROSECOND
        while cursor < self.stop:
            local = cursor.astimezone(zone)
            edge = _hour_edge(cursor, self.stop, local, zone)
            yield local, (self.count, (edge - cursor) // _MICROSECOND, duration)
            cursor = edge


def _hour_edge(cursor: datetime, stop: datetime, local: datetime, zone: ZoneInfo) -> datetime:
    """The next wall-hour boundary or earlier offset transition, on the UTC axis.

    ZoneInfo exposes offsets rather than a public transition table. Probe no
    farther than the next nominal hour (at most one UTC hour). IANA transitions
    are separated by more than an hour, so an offset difference brackets exactly
    one transition, even when the local hour label repeats across it.

    Bisect that bracket in integer timedelta arithmetic: at most 32 probes for
    an hour, with no second/microsecond scan and no floating-point edge rounding.
    The lower endpoint retains the old offset; the upper endpoint has the new
    one. Returning the upper endpoint guarantees progress even one µs away.
    """
    remaining = timedelta(hours=1) - timedelta(
        minutes=local.minute, seconds=local.second, microseconds=local.microsecond
    )
    # Compare before adding so a clipped window at datetime.max cannot overflow.
    edge = cursor + min(remaining, stop - cursor)
    offset = local.utcoffset()
    if edge.astimezone(zone).utcoffset() == offset:
        return edge
    lower = cursor
    resolution = timedelta(microseconds=1)
    while edge - lower > resolution:
        middle = lower + (edge - lower) // 2
        if middle.astimezone(zone).utcoffset() == offset:
            lower = middle
        else:
            edge = middle
    return edge


def step_window(
    record: dict[str, Any],
    start: datetime,
    stop: datetime,
    *,
    missing_bounds: tuple[datetime | None, datetime | None] | None = None,
) -> StepWindow | None:
    left, right, count, field_name = read_exact_current_steps_with_field(record)
    if count is None or left is None or right is None or right <= left:
        if missing_bounds is None:
            return None
        left, right = missing_bounds
        count = None
        if left is None or right is None:
            return None
    if not all(interval_window("steps", left, right, start, stop)):
        return None
    return StepWindow(left, right, count, max(left, start), min(right, stop), field_name)


def sleep_window(
    record: dict[str, Any], start: datetime, stop: datetime, *, identifier: str | None = None
):
    measurement = read_current_sleep(record)
    if measurement is None:
        return None
    left, right, payload = measurement
    if not all(interval_window("sleep", left, right, start, stop)):
        return None
    # A detached span never changes retained archive columns, even in the identity map.
    span = SleepSession(google_data_point_id=identifier, start_time=left, end_time=right)
    return span, payload
