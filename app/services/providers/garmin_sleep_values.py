"""Read daily sleep against published source signs before SQL/float rounding."""

import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, String, case, false, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.providers import GARMIN
from app.core.timeutil import as_utc
from app.models.garmin import GarminRawRecord
from app.models.health import SleepSession
from app.parsers.common import number
from app.services.interpretation import SleepAccumulator
from app.services.readers import (
    ArchiveTrace,
    InputEvidence,
    SleepInput,
    projection_id,
    raw_reference,
)

from .garmin_daily_input import daily_input_rows
from .garmin_daily_values import published_projection
from .garmin_versions import current_row

_SLEEP_BATCH = 1000


def _negative(source: object) -> bool:
    # Decode just a selected JSON member. Default JSON floats can underflow a
    # numeric token before the sign check; Decimal also preserves numeric text.
    value = number(
        json.loads(source, parse_float=Decimal, parse_int=Decimal)
        if isinstance(source, str)
        else None
    )
    return value is not None and value.is_finite() and value < 0


def _query(start: datetime, stop: datetime, provider: str, *, traced: bool = False):
    row = SleepSession
    eligible = select(row).where(
        row.provider == provider,
        current_row(row),
        row.is_quarantined.is_(False),
        row.end_time >= start,
        row.end_time < stop,
    )
    resolved = daily_input_rows(eligible, row, "sleep", ("sleep", "sleep-summaries"))
    row = aliased(SleepSession, resolved)
    query = select(row).select_from(resolved)
    sources = []
    for index, kind in enumerate(("sleep", "sleep-summaries")):
        raw = aliased(GarminRawRecord, name=kind.replace("-", "_"))
        input_id = resolved.c[f"input_{index}"]
        query = query.outerjoin(raw, (row.provider == GARMIN) & (raw.id == input_id))
        sources.append(raw)
    primary, alternate = sources
    # The converter falls back by whole record, never by individual member.
    present = (
        primary.id.is_not(None)
        & (primary.body != {})
        & (primary.body != [])
        & (primary.body != JSON.NULL)
    )
    for member in ("sleepTimeSeconds", "awakeSleepSeconds"):
        query = query.add_columns(
            case(
                (present, sql_cast(primary.body.op("->")(member), String)),
                else_=sql_cast(alternate.body.op("->")(member), String),
            )
        )
    if traced:
        query = query.add_columns(
            case((present, primary.id), else_=alternate.id),
            case((present, primary.body_sha256), else_=alternate.body_sha256),
            case((present, "sleep"), else_="sleep-summaries"),
            published_projection(row.source_record_id) if provider == GARMIN else false(),
        )
    return query.order_by(row.end_time, row.id)


def _session_input(row: SleepSession, origin: list) -> SleepInput:
    raw_id, sha, branch, published = origin
    archive = row.provider.lower()
    start, end = as_utc(row.start_time), as_utc(row.end_time)
    accumulator = SleepAccumulator()
    accumulator.add(row, None)
    estimate = accumulator.result()
    identifier = raw_reference(archive, raw_id, sha) if published else None
    fields = (("duration_seconds", row.duration_seconds), ("awake_seconds", row.awake_seconds))
    identifier = identifier or projection_id(archive, "sleep", row.id, fields, start, end)
    evidence = InputEvidence(
        f"{archive}/sleep/normalized/1", (identifier,), branch if raw_id is not None else None
    )
    return SleepInput(start, end, estimate.seconds, tuple(estimate.assumptions), evidence)


async def iter_sleep_days(
    session: AsyncSession,
    start: datetime,
    stop: datetime,
    zone: ZoneInfo,
    provider: str = GARMIN,
    *,
    trace: ArchiveTrace | None = None,
) -> AsyncGenerator[tuple[date, float], None]:
    """One query, only two raw members, no raw bodies or per-night queries.

    Completed projections own immutable inputs; only pre-projection archives use
    current observation/legacy selection. Normalized-only and DEMO rows retain
    their existing calculation. Garmin bodies never enter Google's sleep parser.
    A negative selected source invalidates the whole wake day, even alongside a
    valid session. Keep the shared estimator's normalized negative checks too.

    Rows are ordered by UTC end time, then id, across all driver batches. Local
    dates need not be monotone (an offset rollback can cross midnight). Every
    Python UTC offset is strictly within +/-24 hours: once UTC reaches day D,
    no future row can wake before D-1. Finalize only days strictly before D-1.
    Thus at most three civil days retain events, even across date-line changes;
    empty calendar days require neither iteration nor queries. Ordinals avoid
    subtracting past datetime.min. The caller must close this iterator on exit.
    """
    days: dict[date, SleepAccumulator] = {}
    invalid: set[date] = set()
    pending = ArchiveTrace() if trace is not None else None

    def finish(day: date) -> float | None:
        seconds = days.pop(day).result().seconds
        valid = day not in invalid and seconds is not None
        invalid.discard(day)
        if trace is not None and pending is not None:
            group = pending.sleeps.pop((day, provider), [])
            if valid:
                trace.sleeps[day, provider] = group
        return seconds if valid else None

    rows = await session.stream(
        _query(start, stop, provider, traced=trace is not None).execution_options(
            yield_per=_SLEEP_BATCH
        )
    )
    try:
        async for row, total, awake, *origin in rows:
            end = as_utc(row.end_time)
            for day in sorted(days):
                if day.toordinal() >= end.date().toordinal() - 1:
                    break
                if (seconds := finish(day)) is not None:
                    yield day, seconds
            day = end.astimezone(zone).date()
            if provider == GARMIN and (_negative(total) or _negative(awake)):
                invalid.add(day)
            accumulator = days.get(day)
            if accumulator is None:
                accumulator = days[day] = SleepAccumulator()
            accumulator.add(row, None)
            if pending is not None and row.start_time < row.end_time:
                pending.add_sleep(day, provider, _session_input(row, origin))
            del accumulator  # a yielded result must not keep a completed day's events alive
    finally:
        await rows.close()
    for day in sorted(days):
        if (seconds := finish(day)) is not None:
            yield day, seconds


async def sleep_days(
    session: AsyncSession, start: datetime, stop: datetime, zone: ZoneInfo, provider: str = GARMIN
) -> dict[date, float]:
    """Collect only daily values; completed days' session events are released."""
    async with aclosing(iter_sleep_days(session, start, stop, zone, provider)) as days:
        return {day: seconds async for day, seconds in days}
