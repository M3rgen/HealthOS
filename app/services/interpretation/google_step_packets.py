"""Google step reads served from hour packets (app/services/readers/step_packets.py).

The packets hold the very documents the raw reads select, so the readers' own validation,
allocation and summing run unchanged; only where the documents come from differs. A read
the packets cannot serve returns False and leaves its caller's state as it was: the caller
then reads raw data, as it did before the packets existed.
"""

from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.identities import google_source
from app.services.readers import (
    ArchiveTrace,
    CalendarRead,
    DailyRead,
    DashboardWindow,
    PacketsUnusable,
    packed_documents,
    step_window,
    utc_hour,
)

from .google_summary_values import reported_platform
from .step_totals import StepEvidence, StepTotals


class _Pass(Protocol):
    stop: datetime

    async def consume(self, records: AsyncIterator[Any]) -> None: ...


async def packed_steps(
    session: AsyncSession,
    window: DashboardWindow,
    reads: dict[str, DailyRead],
    calendar: CalendarRead,
    *,
    trace: ArchiveTrace | None = None,
) -> bool:
    """``read_steps`` (untraced) from packets: the same documents, sums and result."""
    if calendar.sources.include_source_deleted or (trace is not None and trace.builder is not None):
        return False
    totals = StepTotals(calendar.end_date)
    sources: dict[str, None] = {}  # in first-seen order, as read_steps registers them
    evidence: dict[tuple[date, str], StepEvidence] = {}

    def keep(left: datetime, right: datetime) -> bool:
        # read_steps' SQL window on the raw columns (raw_interval_window).
        return left < window.stop and right > window.start

    try:
        lo = utc_hour(window.start)
        kwargs = {"with_evidence": True} if trace is not None else {}
        async with aclosing(
            packed_documents(session, lo, window.start, window.stop, keep, **kwargs)
        ) as records:
            async for entry in records:
                record, witness = entry if trace is not None else (entry, None)
                allocation = step_window(record, window.start, window.stop)
                if allocation is None:
                    continue
                platform = reported_platform(record)
                source = google_source(platform)
                sources.setdefault(source)
                for local, term, hours in allocation.day_terms(
                    calendar.zone, bucket_day=calendar.end_date
                ):
                    totals.add(source, local, term, platform=platform, hours=hours)
                    if trace is not None:
                        evidence.setdefault((local.date(), source), StepEvidence()).add(witness)
    except PacketsUnusable:
        return False
    for source in sources:
        reads.setdefault(source, DailyRead({}))
    totals.publish(reads)
    if trace is not None:
        for (day, source), members in evidence.items():
            trace.scalars[day, "steps", source] = members.evidence(
                reads[source].days[day]["steps"].reported_platform()
            )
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
