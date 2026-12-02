"""Build Apple sleep sessions from staged fragments before assigning wake days."""

from collections import defaultdict
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.apple.records import CATEGORY, EXPORT, HAE, HAE_METRIC
from app.core.providers import APPLE, HEALTH_KIT, apple_record_key
from app.core.timeutil import as_utc
from app.models.apple import AppleRawRecord
from app.models.health import SleepSession
from app.services.readers import (
    ArchiveTrace,
    InputEvidence,
    SleepInput,
    checked_dates,
    projection_id,
    raw_reference,
)
from app.services.shared import finite_number

from .apple_coverage import largest_disjoint_total
from .apple_normalize_values import ASLEEP_STAGES, NIGHT, channel_of, sleep_stage
from .apple_raw_reading import latest_hae_metric

SESSION_GAP = timedelta(hours=1)
_ORIGIN = datetime.min.replace(tzinfo=UTC)
type SummarySource = tuple[str | None, str | None, str | None]


@dataclass
class AppleSleep:
    start: datetime
    end: datetime
    seconds: float
    channel: str | None
    device: str | None
    summarized: bool = False
    asleep_until: datetime | None = None
    evidence_ids: set[str] | None = None

    def add_stage(self, start: datetime, end: datetime, *, asleep: bool) -> None:
        self.end = max(self.end, end)
        if asleep:
            # Fragments arrive in start order. Only the uncovered tail adds sleep.
            covered = max(start, self.asleep_until or start)
            self.seconds += max(0.0, (end - covered).total_seconds())
            self.asleep_until = max(covered, end)

    @property
    def measured(self) -> bool:
        return self.summarized or self.asleep_until is not None


def _summary(
    start: datetime,
    end: datetime,
    channel: str | None,
    device: str | None,
    duration: Decimal | None,
) -> AppleSleep | None:
    total = finite_number(duration)
    if total is None or total < 0:
        return None
    return AppleSleep(
        start,
        end,
        min((end - start).total_seconds(), total),
        channel,
        device,
        summarized=True,
    )


def single_raw_version(projection_key: InstrumentedAttribute[str], export_kind: str):
    """A namespaced projection can name raw evidence only with an unambiguous version."""
    raw = AppleRawRecord.__table__.alias("apple_origin")
    matches = []
    for channel, kind in ((EXPORT, export_kind), (HAE, HAE_METRIC)):
        prefix = apple_record_key(channel, kind, "")
        matches.append(
            and_(
                func.substr(projection_key, 1, len(prefix)) == prefix,
                raw.c.channel == channel,
                raw.c.kind == kind,
                raw.c.key == func.substr(projection_key, len(prefix) + 1),
            )
        )
    versions = select(raw.c.id).where(or_(*matches)).order_by(raw.c.id).correlate_except(raw)
    return case(
        (
            versions.limit(1).offset(1).scalar_subquery().is_(None),
            versions.limit(1).scalar_subquery(),
        )
    )


def apple_input_id(
    kind: str,
    row_id: UUID,
    raw_id: int | None,
    sha: str | None,
    fields: tuple[tuple[str, object], ...],
    *times: datetime,
) -> str:
    return raw_reference("apple", raw_id, sha) or projection_id(
        "apple", kind, row_id, fields, *times
    )


async def _sleep_summaries(
    session: AsyncSession, stop: datetime, since: datetime | None, *, traced: bool = False
) -> AsyncGenerator[AppleSleep, None]:
    row, raw = SleepSession, AppleRawRecord
    point = raw.body["point"]
    query = (
        select(
            row.start_time,
            row.end_time,
            row.source_record_id,
            row.device,
            row.duration_seconds,
            raw.id,
            raw.body["aggregation"].as_string(),
            point["source"].as_string(),
            point["device"].as_string(),
        )
        .outerjoin(raw, raw.id == latest_hae_metric(row.google_data_point_id))
        .where(
            row.provider == APPLE,
            row.is_quarantined.is_(False),
            row.source_record_id.endswith(f":{NIGHT}"),
            row.end_time > row.start_time,
            row.end_time < stop,
        )
    )
    if traced:
        query = query.add_columns(
            row.id,
            case(
                (raw.id == single_raw_version(row.google_data_point_id, CATEGORY), raw.body_sha256)
            ),
        )
    if since is not None:
        query = query.where(row.end_time >= since)
    rows = await session.stream(
        query.order_by(row.end_time, raw.id.desc()),
        execution_options={
            "yield_per": 1000,
        },
    )
    previous_end = None
    groups: set[tuple[str | None, str | None, SummarySource]] = set()
    try:
        async for (
            left,
            right,
            key,
            device,
            duration,
            raw_id,
            aggregation,
            source,
            raw_device,
            *origin,
        ) in rows:
            start, end = as_utc(left), as_utc(right)
            if end != previous_end:
                groups.clear()
                previous_end = end
            channel = channel_of(key)
            if raw_id is not None:
                evidence = (source, raw_device, aggregation)
                # Positive intervals with the same end always overlap. Reverse raw
                # ID order selects the latest evidence even after a projection replay.
                group = (channel, device, evidence)
                if group in groups:
                    continue
                groups.add(group)
            if (summary := _summary(start, end, channel, device, duration)) is not None:
                if traced:
                    row_id, sha = origin
                    summary.evidence_ids = {
                        apple_input_id(
                            "sleep",
                            row_id,
                            raw_id,
                            sha,
                            (("duration_seconds", duration),),
                            start,
                            end,
                        )
                    }
                yield summary
    finally:
        await rows.close()


async def sleep_sessions(
    session: AsyncSession,
    stop: datetime,
    *,
    since: datetime | None = None,
    traced: bool = False,
) -> AsyncGenerator[AppleSleep, None]:
    """Read completed sessions with UTC end before stop, one open stage group per source.

    Include lookahead so a group continuing past stop cannot appear to end in the window.
    A supplied since cuts off fragments ending earlier; callers can widen it for groups
    that touch that edge. Summary revisions are resolved independently of stage groups.
    """
    row = SleepSession
    lookahead = stop + min(SESSION_GAP, datetime.max.replace(tzinfo=UTC) - stop)
    query = select(row.start_time, row.end_time, row.source_record_id, row.device).where(
        row.provider == APPLE,
        row.is_quarantined.is_(False),
        row.start_time < lookahead,
        row.end_time > row.start_time,
        ~row.source_record_id.endswith(f":{NIGHT}"),
    )
    if traced:
        raw = AppleRawRecord
        query = query.add_columns(row.id, raw.id, raw.body_sha256).outerjoin(
            raw, raw.id == single_raw_version(row.google_data_point_id, CATEGORY)
        )
    if since is not None:
        query = query.where(row.end_time >= since)
    rows = await session.stream(
        query.order_by(row.start_time, row.id),
        execution_options={"yield_per": 1000},
    )
    groups: dict[tuple[str | None, str | None], AppleSleep] = {}
    try:
        async for left, right, key, device, *origin in rows:
            start, end = as_utc(left), as_utc(right)
            stage, channel = sleep_stage(key), channel_of(key)
            if stage in ASLEEP_STAGES or stage == "awake":
                group = groups.get((channel, device))
                if group is None or start - group.end >= SESSION_GAP:
                    if group is not None and group.end < stop and group.measured:
                        yield group
                    group = groups[channel, device] = AppleSleep(
                        start, end, 0.0, channel, device, evidence_ids=set() if traced else None
                    )
                group.add_stage(start, end, asleep=stage in ASLEEP_STAGES)
                if group.evidence_ids is not None:
                    row_id, raw_id, sha = origin
                    group.evidence_ids.add(
                        apple_input_id(
                            "sleep", row_id, raw_id, sha, (("stage", stage),), start, end
                        )
                    )
        for group in groups.values():
            if group.end < stop and group.measured:
                yield group
    finally:
        await rows.close()
    async with aclosing(_sleep_summaries(session, stop, since, traced=traced)) as summaries:
        async for summary in summaries:
            yield summary


async def sleep_days(
    session: AsyncSession,
    start: datetime,
    stop: datetime,
    zone: ZoneInfo,
    *,
    trace: ArchiveTrace | None = None,
) -> dict[date, float]:
    """Assign sessions to their ending day and combine only disjoint coverage."""
    reach = timedelta(days=1)
    while True:
        since = start - min(reach, start - _ORIGIN)
        days: dict[date, list[AppleSleep]] = defaultdict(list)
        widen = False
        async with aclosing(
            sleep_sessions(session, stop, since=since, traced=trace is not None)
        ) as sessions:
            async for item in sessions:
                if item.end < start:
                    continue
                if not item.summarized and since > _ORIGIN and item.start - since < SESSION_GAP:
                    widen = True
                    break
                with checked_dates():
                    day = item.end.astimezone(zone).date()
                days[day].append(item)
        if not widen:
            break
        reach *= 2
    if trace is not None:
        for day, items in days.items():
            for item in items:
                branch = "summary" if item.summarized else "stages"
                evidence = InputEvidence(
                    f"apple/sleep/{branch}/1", tuple(sorted(item.evidence_ids or ()))
                )
                trace.add_sleep(
                    day,
                    HEALTH_KIT,
                    SleepInput(
                        item.start, item.end, item.seconds, ("from_normalized_columns",), evidence
                    ),
                )
    return {
        day: largest_disjoint_total((item.start, item.end, item.seconds) for item in items)
        for day, items in days.items()
    }
