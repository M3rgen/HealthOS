"""Coverage presence of a type without a metric adapter, read from its hour cells.

The raw reader (``retrieval_coverage.presence``) reads every raw row of the window: its
exclusion class, and the ``dataSource`` of each counted row with the local day of its start.
The cells (app/models/coverage_projection.py) hold the same per UTC hour of the start, so they
answer a window exactly when its bounds are whole UTC hours and the local date does not change
inside any hour that holds a cell: every row of such an hour has that hour's local day. Daily
types count on UTC dates, whose bounds and hours always qualify. Any other window, and any
window the cells cannot serve yet (``CellsUnusable``), returns None: the raw reader answers.

Both readers list the sources in one order (``coverage_sources.in_order``): by their earliest
counted start, then by fingerprint.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timeutil import as_utc
from app.google_health.data_types import DataTypeSpec, RecordKind
from app.models.coverage_projection import projected
from app.services.readers import Cell, CellsUnusable, projected_cells

from .coverage_reading import Stream, in_order, source_regime, stream_of
from .coverage_types import Window

HOUR = timedelta(hours=1)
_LAST_INSTANT = HOUR - timedelta(microseconds=1)


@dataclass(frozen=True, slots=True)
class ProjectedPresence:
    records: int  # every raw row of the window, as the raw reader counts them first
    exclusions: dict[str, int]
    streams: dict[str, Stream]

    def presence(self, window: Window) -> tuple[set[date], list[dict], dict[str, int]]:
        """``presence``'s result: value days, source regimes in stream order, exclusions."""
        values: set[date] = set().union(*(stream.days for stream in self.streams.values()))
        regimes = [
            regime.model_dump(mode="json")
            for stream in self.streams.values()
            if (regime := source_regime(stream, window)) is not None
        ]
        return values, regimes, self.exclusions


def whole_hour(moment: datetime) -> bool:
    utc = moment.astimezone(UTC)
    return (utc.minute, utc.second, utc.microsecond) == (0, 0, 0)


def one_local_day(bucket: datetime, zone: ZoneInfo) -> bool:
    """Whether every instant of the UTC hour ``bucket`` has one local date in ``zone``: one
    offset at both ends (no change inside the hour) and one date."""
    first = as_utc(bucket).astimezone(zone)
    last = (as_utc(bucket) + _LAST_INSTANT).astimezone(zone)
    return first.utcoffset() == last.utcoffset() and first.date() == last.date()


def presence_from_cells(
    cells: list[Cell], spec: DataTypeSpec, window: Window
) -> ProjectedPresence | None:
    """The raw reader's counts, exclusions and source streams from ``cells``; None when an
    hour holding a cell spans two local dates."""
    daily = spec.kind == RecordKind.daily
    if not daily and not all(one_local_day(cell.bucket, window.zone) for cell in cells):
        return None
    exclusions = {
        "quarantined": sum(cell.quarantined for cell in cells),
        "without_raw_record": 0,
        "source_deleted": sum(cell.source_deleted for cell in cells),
        "superseded": sum(cell.superseded for cell in cells),
    }
    records = sum(cell.counted for cell in cells) + sum(
        exclusions[key] for key in ("quarantined", "source_deleted", "superseded")
    )
    streams: dict[str, Stream] = {}
    first: dict[int, datetime] = {}
    for cell in cells if spec.time_filtered else ():
        day: date = as_utc(cell.bucket).date() if daily else window.local(cell.bucket)
        if cell.counted and cell.first_counted is not None and window.first <= day <= window.end:
            stream = stream_of(cell.source, streams)
            stream.records += cell.counted
            stream.days.add(day)
            at = as_utc(cell.first_counted)
            first[id(stream)] = min(first.get(id(stream), at), at)
    return ProjectedPresence(records, exclusions, in_order(streams, first))


async def projected_presence(
    session: AsyncSession, spec: DataTypeSpec, window: Window, lower: datetime, upper: datetime
) -> ProjectedPresence | None:
    """``presence_from_cells`` for ``[lower, upper)``, the raw reader's own bounds; None when
    the cells cannot serve that window exactly."""
    if not (projected(spec.name) and whole_hour(lower) and whole_hour(upper)):
        return None
    try:
        cells = await projected_cells(session, spec.name, lower, upper)
    except CellsUnusable:
        return None
    return presence_from_cells(cells, spec, window)
