"""Sleep evidence: missing measurements and invalid numbers remain distinct."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, DecimalException, InvalidOperation
from fractions import Fraction

from app.core import normalization as numeric
from app.core.daily_operands import (
    exact_json_loads,
    exact_measurement_view,
    finite_sleep_seconds,
    sleep_operand,
)
from app.core.records import RecordType
from app.core.timeutil import microseconds
from app.parsers.common import parse_datetime, payload_for

SLEEP_NUMERIC_ERROR = "numeric_overflow:sleep_estimate"


def sleep_document_metadata(document: str) -> dict:
    """Keep JSON types for interval selection and source fingerprints."""
    return exact_json_loads(document, retain_wire_types=True)


def sleep_measurement_payload(record: dict) -> dict:
    """Derive exact sleep operands without changing the source or interval view."""
    return exact_measurement_view(payload_for(RecordType("sleep"), record))


def sleep_document(document: str) -> tuple[dict, dict]:
    record = sleep_document_metadata(document)
    return record, sleep_measurement_payload(record)


def exact_sleep_payload(document: str) -> dict:
    """Decode sleep numbers without changing the types used for dates and source metadata."""
    return sleep_document(document)[1]


def nonnegative_sleep_duration(value: Decimal) -> Decimal:
    """Reject negative source evidence before summing or clamping estimates.

    Signed zero remains a measurement.
    """
    if value < 0:
        raise InvalidOperation("Negative sleep duration")
    return value


def sleep_duration_operand(value: object, *, for_storage: bool = False) -> Decimal | None:
    spelling = value[:-1] if isinstance(value, str) and value.endswith("s") else value
    return sleep_operand(spelling, allow_binary64_overflow=for_storage)


def sleep_minutes_seconds(value: object) -> Decimal | None:
    """Check representability before expanding the coefficient into a fraction."""
    minutes = sleep_operand(value)
    if minutes is None:
        return None
    if not minutes:
        return Decimal(0)
    finite_sleep_seconds(minutes)
    seconds = numeric.terminating_decimal(Fraction(nonnegative_sleep_duration(minutes)) * 60)
    return finite_sleep_seconds(seconds)


def sleep_stages(payload: dict, *, strict: bool = False) -> dict[str, Decimal]:
    """Keep invalid read totals as NaN evidence; writes reject them instead.

    Readers must validate the totals they use. This preserves independent sound
    stage totals for the timeline even when another stage's number is unusable.
    """
    totals: dict[str, Decimal] = {}

    def add(entry: dict, *, minutes: bool = False) -> None:
        label = entry.get("type") if minutes else entry.get("stage") or entry.get("type")
        name = str(label or "").lower()
        if not name:
            return
        try:
            duration = _stage_duration(entry, minutes)
            if duration is not None:
                duration = finite_sleep_seconds(nonnegative_sleep_duration(duration))
                previous = finite_sleep_seconds(totals.get(name, Decimal(0)))
                total = numeric.terminating_decimal(Fraction(previous) + Fraction(duration))
                totals[name] = finite_sleep_seconds(total)
        except DecimalException:
            if strict:
                raise
            totals[name] = Decimal("NaN")

    summary = payload.get("summary", {})
    if isinstance(summary, dict) and isinstance(summary.get("stagesSummary"), list):
        for entry in summary["stagesSummary"]:
            if isinstance(entry, dict):
                add(entry, minutes=True)
        if totals:
            return totals
    entries = payload.get("stages") or payload.get("sleepStages") or []
    if isinstance(entries, dict):
        entries = entries.get("stages") or entries.get("data") or []
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict):
                add(entry)
    return totals


def _stage_duration(entry: dict, minutes: bool) -> Decimal | None:
    if minutes:
        return sleep_minutes_seconds(entry.get("minutes"))
    supplied = entry.get("duration")
    if supplied is None:
        supplied = entry.get("durationSeconds")
    duration = sleep_duration_operand(supplied)
    if duration is not None:
        return duration
    start = parse_datetime(entry.get("startTime"))
    end = parse_datetime(entry.get("endTime"))
    return _elapsed_seconds(start, end) if start and end else None


def _elapsed_seconds(start: datetime, end: datetime) -> Decimal:
    return numeric.terminating_decimal(Fraction(microseconds(end - start), 1_000_000))


def sleep_period_seconds(
    payload: dict, start: datetime, end: datetime, *, for_storage: bool = False
) -> tuple[Decimal, bool]:
    """The one duration rule for writes and reads; True when the payload supplied it.

    Top-level duration has no Google schema meaning, so readers mark its use.
    A finite duration exceeding the storage column becomes NULL during projection fitting.
    """
    duration = sleep_duration_operand(payload.get("duration"), for_storage=for_storage)
    if duration is not None:
        return nonnegative_sleep_duration(duration), True
    return nonnegative_sleep_duration(_elapsed_seconds(start, end)), False


@dataclass(frozen=True)
class SleepAsleep:
    """None seconds with a period means unknown awake; no period means invalid evidence."""

    seconds: Decimal | None
    period: Decimal | None
    assumptions: tuple[str, ...] = ()


def sleep_asleep_seconds(payload: dict, start: datetime, end: datetime) -> SleepAsleep:
    """Prefer Google's asleep summary, else subtract AWAKE and RESTLESS from the period.

    A missing awake measurement keeps the period as an explicitly marked upper bound.
    Invalid used numeric evidence never supports that fallback. A sound summary, like
    the subtraction, is independent of stage totals it does not use.
    """
    try:
        if end <= start:
            return SleepAsleep(None, None, ("invalid_sessions_skipped",))
        period, supplied = sleep_period_seconds(payload, start, end)
        period = finite_sleep_seconds(period)
        summary = payload.get("summary")
        asleep = (
            sleep_minutes_seconds(summary.get("minutesAsleep"))
            if isinstance(summary, dict)
            else None
        )
        if asleep is not None:
            return SleepAsleep(asleep, period)
        assumptions = ("duration_from_payload",) if supplied else ()
        stages = sleep_stages(payload)
        awake = stages["awake"] if "awake" in stages else stages.get("wake")
        restless = stages.get("restless")
        if awake is None:
            assumptions = (*assumptions, "awake_unknown")
        if awake is None and restless is None:
            if not period:
                return SleepAsleep(None, None, assumptions)
            return SleepAsleep(period if stages else None, period, assumptions)
        remainder = Fraction(period) - Fraction(finite_sleep_seconds(awake or Decimal(0)))
        remainder -= Fraction(finite_sleep_seconds(restless or Decimal(0)))
        asleep = finite_sleep_seconds(
            nonnegative_sleep_duration(numeric.terminating_decimal(remainder))
        )
        return SleepAsleep(asleep, period, assumptions)
    except DecimalException:
        # Only source parsing/arithmetic is contained here; database failures propagate.
        return SleepAsleep(None, None, (SLEEP_NUMERIC_ERROR,))
