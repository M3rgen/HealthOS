"""Shared asleep estimate for normalized Google and Garmin sleep sessions."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import DecimalException
from fractions import Fraction
from heapq import heappop, heappush
from itertools import pairwise

from app.core.daily_operands import finite_sleep_seconds, sleep_operand
from app.core.daily_validity import publish_ratio
from app.core.timeutil import as_utc, microseconds
from app.models.health import SleepSession
from app.parsers.sleep import (
    SLEEP_NUMERIC_ERROR,
    sleep_asleep_seconds,
    sleep_minutes_seconds,
    sleep_stages,
)
from app.services.shared import finite_difference, finite_number, finite_scale

# Machine-readable reasons a day's sleep value is not a plain measurement, in this order.
SLEEP_ASSUMPTIONS = (
    "invalid_sessions_skipped",  # sessions ending at or before their start are left out
    SLEEP_NUMERIC_ERROR,  # invalid evidence is left out
    "from_normalized_columns",  # no readable raw payload: duration less awake columns
    "duration_from_payload",  # period from the payload's top-level duration (no schema)
    "awake_unknown",  # no summary or stages: the whole period, an upper bound
    "overlap_estimated",  # overlapping sessions: the least asleep fraction of each overlap
)


@dataclass(frozen=True)
class SleepEstimate:
    seconds: float | None
    assumptions: list[str] = field(default_factory=list)
    exact_seconds: Fraction | None = field(default=None, kw_only=True, compare=False, repr=False)


@dataclass(frozen=True)
class SleepMeasure:
    seconds: Fraction | None
    assumptions: tuple[str, ...]
    source_seconds: Fraction | None = field(default=None, kw_only=True, compare=False)
    facts: dict[str, object] = field(default_factory=dict, kw_only=True, compare=False)
    basis: str = field(default="asleep_seconds", kw_only=True, compare=False)


def normalized_sleep_number(value: object) -> Fraction | None:
    """Distinguish a missing operand from a rejected numeric operand."""
    measured = sleep_operand(value)
    if measured is None:
        return None
    if measured < 0:
        raise ValueError("Invalid sleep operand")
    return Fraction(finite_sleep_seconds(measured))


def _normalized_measure(row: SleepSession, elapsed: Fraction) -> SleepMeasure:
    assumptions = ("from_normalized_columns",)
    if row.awake_seconds is None:
        assumptions += ("awake_unknown",)
    try:
        duration = normalized_sleep_number(row.duration_seconds)
        awake = normalized_sleep_number(row.awake_seconds)
    except (DecimalException, ValueError):
        return SleepMeasure(None, (*assumptions, SLEEP_NUMERIC_ERROR))
    remaining = (elapsed if duration is None else duration) - (awake or Fraction())
    if remaining < 0 or (not remaining and awake is None):
        return SleepMeasure(None, (*assumptions, SLEEP_NUMERIC_ERROR))
    return SleepMeasure(min(elapsed, remaining), assumptions)


def _legacy_normalized_measure(row: SleepSession, elapsed: float) -> SleepMeasure:
    assumptions = ("from_normalized_columns",)
    duration = elapsed if row.duration_seconds is None else finite_number(row.duration_seconds)
    awake = 0.0 if row.awake_seconds is None else finite_number(row.awake_seconds)
    if row.awake_seconds is None:
        assumptions += ("awake_unknown",)
    if duration is None or awake is None or min(duration, awake) < 0:
        return SleepMeasure(None, (*assumptions, SLEEP_NUMERIC_ERROR))
    remaining = finite_difference(duration, awake)
    if remaining is None:
        return SleepMeasure(None, (*assumptions, SLEEP_NUMERIC_ERROR))
    return SleepMeasure(Fraction(max(0.0, min(elapsed, remaining))), assumptions)


def sleep_measure(
    row: SleepSession, payload: dict | None, *, legacy: bool = False, retain_facts: bool = False
) -> SleepMeasure:
    """Validate one session before it can enter any day accumulator."""
    start, end = as_utc(row.start_time), as_utc(row.end_time)
    elapsed = Fraction(microseconds(end - start), 1_000_000)
    if elapsed <= 0:
        return SleepMeasure(None, ("invalid_sessions_skipped",))
    if payload is None:
        if legacy:
            return _legacy_normalized_measure(row, (end - start).total_seconds())
        return _normalized_measure(row, elapsed)
    measured = sleep_asleep_seconds(payload, start, end)
    seconds = measured.period if measured.seconds is None else measured.seconds
    source_seconds = Fraction(seconds) if seconds is not None else None
    admitted = None if source_seconds is None else min(elapsed, source_seconds)
    if not retain_facts or admitted is None:
        return SleepMeasure(admitted, measured.assumptions)
    return _sleep_facts(payload, admitted, source_seconds, measured.period, measured.assumptions)


def _sleep_facts(
    payload: dict,
    admitted: Fraction,
    source_seconds: Fraction | None,
    period: object,
    assumptions: tuple[str, ...],
) -> SleepMeasure:
    stages = sleep_stages(payload)
    summary = payload.get("summary")
    asleep = (
        sleep_minutes_seconds(summary.get("minutesAsleep")) if isinstance(summary, dict) else None
    )
    basis = "minutesAsleep" if asleep is not None else "period_less_awake"
    return SleepMeasure(
        admitted,
        assumptions,
        source_seconds=source_seconds,
        basis=basis,
        facts={
            "period_seconds": period,
            "awake_seconds": stages.get("awake", stages.get("wake")),
            "stage_totals_seconds": stages,
        },
    )


@dataclass
class SleepAccumulator:
    """Consume evidence immediately; retain only boundary events and assumption codes.

    O(n) small events support the O(n log n) overlap sweep. Raw payloads and session
    objects are never retained, so their size only affects the caller's current batch.
    """

    events: dict[datetime, list[tuple[int, Fraction, datetime]]] = field(default_factory=dict)
    found: set[str] = field(default_factory=set)

    def add(self, row: SleepSession, payload: dict | None, *, legacy: bool = False) -> None:
        """Apply the same raw/legacy evidence rules for one session, then release it."""
        self.add_measure(row, sleep_measure(row, payload, legacy=legacy), legacy=legacy)

    def add_measure(
        self, row: SleepSession, measure: SleepMeasure, *, legacy: bool = False
    ) -> None:
        self.found.update(measure.assumptions)
        if measure.seconds is None:
            return
        start, end = as_utc(row.start_time), as_utc(row.end_time)
        if legacy:
            ratio = finite_scale(float(measure.seconds), 1.0, (end - start).total_seconds())
            if ratio is None:
                self.found.add(SLEEP_NUMERIC_ERROR)
                return
            fraction = Fraction(ratio)
        else:
            elapsed = Fraction(microseconds(end - start), 1_000_000)
            fraction = measure.seconds / elapsed
        self.events.setdefault(start, []).append((1, fraction, end))
        self.events.setdefault(end, []).append((-1, fraction, end))

    def result(self, *, legacy: bool = False) -> SleepEstimate:
        """Resolve half-open overlaps without rescanning active sessions."""
        events, found = self.events, self.found.copy()
        # Each span enters the minimum heap once and leaves at most once. Expired
        # nonminimum entries may stay buried until needed; no active set is rescanned.
        minimums: list[tuple[Fraction, datetime]] = []
        active = 0
        total = Fraction()
        legacy_total = 0.0
        for left, right in pairwise(sorted(events)):
            # End events precede starts at equal times: intervals are half open.
            for delta, fraction, end in sorted(events[left]):
                active += delta
                if delta > 0:
                    heappush(minimums, (fraction, end))
            # A minimum may have ended even when another span keeps active nonzero.
            while minimums and minimums[0][1] <= left:
                heappop(minimums)
            if active:
                fraction = minimums[0][0]
                if legacy:
                    legacy_total += (right - left).total_seconds() * float(fraction)
                else:
                    total += microseconds(right - left) * fraction
                if active > 1 and fraction < 1:
                    found.add("overlap_estimated")
        seconds = exact_seconds = None
        if events:
            if legacy:
                seconds = legacy_total if SLEEP_NUMERIC_ERROR not in found else None
            else:
                exact_seconds = total / 1_000_000
                seconds = publish_ratio(exact_seconds)
        return SleepEstimate(
            seconds,
            [code for code in SLEEP_ASSUMPTIONS if code in found],
            exact_seconds=exact_seconds if seconds is not None else None,
        )


def sleep_estimate(sessions: Sequence[tuple[SleepSession, dict | None]]) -> SleepEstimate:
    """One day's asleep total from (session, sleep payload or None) pairs.

    Raw evidence determines asleep time; without it, legacy normalized columns do.
    Each overlap takes the least asleep fraction, counted once.
    """
    accumulator = SleepAccumulator()
    for row, payload in sessions:
        accumulator.add(row, payload)
    return accumulator.result()


def sleep_total(sessions: list[SleepSession]) -> float | None:
    """Asleep total from normalized columns alone; see `sleep_estimate`."""
    return sleep_estimate([(row, None) for row in sessions]).seconds
