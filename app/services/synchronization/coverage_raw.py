"""Read raw coverage values in dashboard units, without changing the archive.

Daily aliases skip ineligible signs and retain numeric representation barriers.
A rejected row is yielded once with no day so the shared
coverage reader can count it as invalid_shape, separately from retrieval evidence.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import NotNullable, Text, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.daily_operands import exact_json_loads
from app.core.normalization import first_number
from app.core.records import RecordType
from app.models.eligibility import raw_counted_of_type
from app.models.state import RawHealthData
from app.parsers.common import number, parse_date, payload_for
from app.parsers.google_daily import daily_spo2
from app.services.interpretation import SUMMARY_FIELDS, civil_summary_candidates, summary_value
from app.services.shared import finite_number, finite_scale

_RAW_BATCH = 1000

if TYPE_CHECKING:
    from .coverage_types import Metric, Window


def summary_coverage_candidates(session: AsyncSession, kind: str | None, window: Window):
    if kind is not None and kind in SUMMARY_FIELDS:
        return civil_summary_candidates(
            session, window.first, window.end + timedelta(days=1), (kind,)
        )
    return None


async def _summary_value_days(session: AsyncSession, metric: Metric, window: Window):
    raw = RawHealthData
    kind = metric.data_type or ""
    spec = RecordType(kind)
    candidates = civil_summary_candidates(
        session, window.first, window.end + timedelta(days=1), (kind,)
    )
    rows = await session.stream(
        select(cast(raw.raw_json, Text), candidates.c.civil_day)
        .join(candidates, raw.id == candidates.c.id)
        .where(raw_counted_of_type(raw, kind)),
        execution_options={"yield_per": _RAW_BATCH},
    )
    lower, upper = window.first.isoformat(), window.end.isoformat()
    try:
        async for archived, key in rows:
            record = exact_json_loads(archived, retain_wire_types=True)
            valid = key is not None and lower <= key <= upper
            measured = valid and _summary_has_value(metric, payload_for(spec, record))
            yield record.get("dataSource"), date.fromisoformat(key) if key and measured else None
    finally:
        await rows.close()


def _summary_has_value(metric: Metric, payload: dict) -> bool:
    if metric.key == "spo2":
        return daily_spo2(payload)[1] is not None
    return summary_value(metric.key, payload, metric.fields) is not None


async def raw_value_days(
    session: AsyncSession, metric: Metric, window: Window
) -> AsyncGenerator[tuple[object, date | None], None]:
    """Yield each eligible source and its value day; None means an invalid row.

    Daily values use civil dates and daily query bounds. Samples use the local
    day of the stored source timestamp, including a correction's current time.
    Height keeps its source Decimal through conversion from millimeters to cm:
    a value outside float range may still be representable in the final unit.
    Daily heart, HRV and oxygen require a positive source value. For body samples
    a measured zero still counts and negatives retain their own rejection policy.
    Overflow, underflow to zero and nonfinite values cannot establish presence.
    """
    if metric.data_type in SUMMARY_FIELDS:
        async with aclosing(_summary_value_days(session, metric, window)) as summaries:
            async for row in summaries:
                yield row
        return
    spec = RecordType(metric.data_type or "")
    start, stop = window.start, window.stop
    if metric.read == "raw_daily":
        start = datetime.combine(window.first, time.min, UTC)
        stop = datetime.combine(window.end + timedelta(days=1), time.min, UTC)
    rows = await session.stream(
        select(RawHealthData.raw_json, NotNullable(RawHealthData.source_start_time)).where(
            RawHealthData.data_type == metric.data_type,
            RawHealthData.source_start_time >= start,
            RawHealthData.source_start_time < stop,
            raw_counted_of_type(RawHealthData, metric.data_type or ""),
        ),
        execution_options={"yield_per": _RAW_BATCH},
    )
    try:
        async for record, started in rows:
            payload = payload_for(spec, record)
            day = (
                parse_date(payload.get("date"))
                if metric.read == "raw_daily"
                else window.local(started)
            )
            if day is not None and window.first <= day <= window.end:
                supplied = first_number(payload, metric.fields, parse=number)
                if (
                    metric.key in ("height", "body_fat")
                    and supplied is not None
                    and supplied.is_finite()
                    and supplied < 0
                ):
                    yield record.get("dataSource"), None
                    continue
                value = (
                    finite_scale(supplied, 0.1)
                    if metric.key == "height" and supplied is not None
                    else finite_number(supplied)
                )
                if value is not None:
                    yield record.get("dataSource"), day
                    continue
            yield record.get("dataSource"), None
    finally:
        await rows.close()
