"""Records of one measurement, newest first, and which source counts at one instant."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Row, Select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.services.identities import Policy, category, google_source

FIRST_PAGE = 100
PAGE_GROWTH = 8


class ReadCutShort(Exception):
    """A limited read ended before the rows did: its last instant may be incomplete."""


def page_sizes() -> Iterator[int]:
    """How many of the newest rows to ask for, one attempt after the other."""
    size = FIRST_PAGE
    while True:
        yield size
        size *= PAGE_GROWTH


async def newest_rows[At: datetime | None, *Values](
    session: AsyncSession,
    statement: Select[At, str, *Values],
    at: InstrumentedAttribute[At],
    name: InstrumentedAttribute[str],
    *,
    limit: int | None = None,
) -> AsyncGenerator[Row[At, str, *Values]]:
    """Stream the rows newest first, those of one instant by descending ``name``.

    ``at`` and ``name`` (unique) are the statement's first two columns. PostgreSQL plans a
    stream for all of its rows: it may read and sort a whole archive before giving the first
    one to a caller that stops there. Such a caller sets a ``limit`` from ``page_sizes``. After
    that many rows the stream raises ``ReadCutShort`` instead of ending, so no reader takes a
    cut instant for a whole one. The caller then starts over with the next size: a statement
    sees one moment of the archive, and going on behind the last row in another one could miss
    a record that a correction has moved in between.
    """
    ordered = statement.order_by(at.desc(), name.desc()).execution_options(yield_per=100)
    rows = await session.stream(ordered if limit is None else ordered.limit(limit))
    read = 0
    try:
        async for row in rows:
            read += 1
            yield row
    finally:
        await rows.close()
    if read == limit:
        raise ReadCutShort


@dataclass(slots=True)
class SourceReading:
    """One data source at one instant, in constant space: its value, or that it has several.

    ``supplied`` tells a rejected value from an absent one while there is no valid value.
    """

    code: str
    name: str
    value: float | None = None
    conflicting: bool = False
    supplied: bool = False

    def add(self, name: str, value: float | None, *, supplied: bool) -> None:
        self.name = max(self.name, name)
        self.supplied |= supplied
        if value is not None:
            self.conflicting |= self.value is not None and value != self.value
            self.value = value


class TiedReadings:
    """The Google records of one metric at one instant, apart per data source.

    One source counts, the others are left out: nothing is merged across sources. A source
    without a valid value leaves the next one available; among the rest the source precedence
    decides. Devices of one platform have no precedence: the record name that sorts last
    counts. So neither the order of the rows nor the database takes part in the choice.
    """

    def __init__(self) -> None:
        self._sources: list[tuple[object, SourceReading]] = []  # a handful at most

    def add(self, record: dict, name: str, value: float | None, *, supplied: bool = True) -> None:
        source = record.get("dataSource")
        reading = next((each for known, each in self._sources if known == source), None)
        if reading is None:
            platform = source.get("platform") if isinstance(source, dict) else None
            reading = SourceReading(google_source(platform), name)
            self._sources.append((source, reading))
        reading.add(name, value, supplied=supplied)

    def counted(self, metric: str, policy: Policy) -> SourceReading:
        readings = [reading for _, reading in self._sources]
        if len(readings) == 1:
            return readings[0]
        kind = category(metric)
        readings.sort(key=lambda reading: reading.name, reverse=True)
        return min(
            readings,
            key=lambda reading: (reading.value is None, *policy.sort_key(reading.code, kind)),
        )
