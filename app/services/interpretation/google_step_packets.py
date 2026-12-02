"""Google step reads served from hour packets (app/services/readers/step_packets.py).

The packets hold the very documents the raw reads select, so the readers' own validation,
allocation and summing run unchanged; only where the documents come from differs. A read
the packets cannot serve returns False and leaves its caller's state as it was: the caller
then reads raw data, as it did before the packets existed.
"""

from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.readers import (
    CalendarRead,
    DailyRead,
    DashboardWindow,
    PacketsUnusable,
    packed_documents,
    step_window,
    utc_hour,
)

from .google_summary_values import platform_source
from .step_totals import StepTotals


class _Pass(Protocol):
    stop: datetime

    async def consume(self, records: AsyncIterator[Any]) -> None: ...


async def packed_steps(
    session: AsyncSession,
    window: DashboardWindow,
    reads: dict[str, DailyRead],
    calendar: CalendarRead,
) -> bool:
    """``read_steps`` (untraced) from packets: the same documents, sums and result."""
    if calendar.sources.include_source_deleted:
        return False
    totals = StepTotals(calendar.end_date)
    sources: dict[str, None] = {}  # in first-seen order, as read_steps registers them

    def keep(left: datetime, right: datetime) -> bool:
        # read_steps' SQL window on the raw columns (raw_interval_window).
        return left < window.stop and right > window.start

    try:
        lo = utc_hour(window.start)
        async with aclosing(
            packed_documents(session, lo, window.start, window.stop, keep)
        ) as records:
            async for record in records:
                allocation = step_window(record, window.start, window.stop)
                if allocation is None:
                    continue
                source = platform_source(record)
                sources.setdefault(source)
                for local, term in allocation.hourly_terms(calendar.zone):
                    totals.add(source, local, term)
    except PacketsUnusable:
        return False
    for source in sources:
        reads.setdefault(source, DailyRead({}))
    totals.publish(reads)
    return True


async def packed_tail(
    session: AsyncSession, tail: _Pass, bound: datetime, packed: datetime
) -> bool:
    """One newest bounds window (rows ending at or after ``bound``) from packets.

    False, before any statement, when the window reaches hours the fill has not reached;
    False after ``PacketsUnusable``, when ``tail`` must be discarded.
    """
    try:
        lo = utc_hour(bound - timedelta(microseconds=1))  # the hour of a row ending at ``bound``
    except OverflowError:
        return False
    if lo < packed:
        return False

    def keep(left: datetime, right: datetime) -> bool:
        # _step_candidates' raw-column conditions and the window's COALESCE(end, start) bound.
        return left < tail.stop and right > left and right >= bound

    try:
        async with aclosing(packed_documents(session, lo, bound, tail.stop, keep)) as records:
            await tail.consume(records)
    except PacketsUnusable:
        return False
    return True
