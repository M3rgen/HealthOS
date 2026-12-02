"""Two complete misses, a day apart, before a deletion mark (maintainer's decision).

Google's list answers leave out records it still holds, also in complete, paginated fetches: a
window of minute records can come back without some of them, the missing ones spread through the
span its pages covered, and a later fetch returns them. Marking on one complete miss flagged
many minutes a night and unmarked them again soon after.
On the sync path a record without a Google id is marked only when two complete fetches begun at
least ``SECOND_MISS_AFTER`` apart both missed it and nothing returned it in between:

* The first miss is noted (``raw_health_data_pending_misses``: the row, its data type and the
  start of the fetch that missed it); the row is not marked.
* A later complete fetch that misses it again marks it, if it began ``SECOND_MISS_AFTER`` or more
  after the noted start, and removes the note; one begun sooner leaves the note as it is.
* A note is void once the record was returned after the noted start (its last sighting,
  app/models/raw_seen.py): the archive writer never touches this table, so a page costs what it
  cost before and no raw row is rewritten for a note. The next miss of a void note notes it
  again. A row the identity rules keep (its record returned under another row) has its note
  removed by the marker; a deferred row, a row of a silent stream and a row a writer held are
  not decided, so their notes stay as they are.
* A note older than ``FIRST_MISS_KEPT`` is dropped: a record noted once and never fetched again
  (older than every reconciliation window) does not stay here for good. Its next miss starts over.

A record carrying its own Google id (sleep, exercise) is still marked on its first complete
miss: its deletion is the owner's act, which Google announces with a DELETE notification whose
re-fetch must mark it at once (docs/reference/sync.md), its answers are a few records far below
any page limit, and the dropped records measured were all minute records without an id. A hollow
name (``.../dataPoints/``) names the data type, not the record: such a record takes two misses.

Only a pass that would have marked records notes them: a round cut short, a round with a
rejected record and a resumed round note nothing, as they mark nothing.

Notes are written only under the data type's deferral lock (``try_lock_deferrals``), taken when
free: a complete fetch never waits for another one's notes, and one that finds the lock held
marks and notes nothing (``SOURCE_DELETIONS_MISSES_BUSY``); the fetch holding it is deciding
the same data type right now, and the next complete fetch of the window decides the rest.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import event
from app.core.timeutil import as_utc
from app.db.dialect import dialect_insert
from app.models.raw_pending_miss import RawHealthDataPendingMiss as Pending
from app.models.raw_seen import unseen_since
from app.models.state import RawHealthData
from app.parsers.common import google_name, hollow_name
from app.services.identities import among, try_lock_deferrals

logger = logging.getLogger(__name__)

# The least time between the starts of the two complete fetches that must both miss a record.
SECOND_MISS_AFTER = timedelta(hours=24)
# How long a first miss waits for its second. Records older than the nightly window are fetched
# completely once a week (the 90-day reconciliation): two weeks and a day leave room for one
# weekly run that failed.
FIRST_MISS_KEPT = timedelta(days=15)
# Rows written per statement.
BATCH = 1000


@dataclass(slots=True)
class PendingMisses:
    """One complete fetch's misses of a data type: ``since`` is the fetch's start."""

    data_type: str
    since: datetime
    noted: int = 0
    waiting: int = 0

    async def confirmed(self, session: AsyncSession, ids: list, named: set) -> list:
        """The rows of ``ids`` (locked by the marker, missed by this fetch) to mark: those of
        ``named`` (their record carries a Google id), and those an earlier complete fetch,
        begun ``SECOND_MISS_AFTER`` or more before this one, missed too with nothing returning
        them since. Notes the first miss of every other row without a live note."""
        marked = [raw_id for raw_id in ids if raw_id in named]
        ids = [raw_id for raw_id in ids if raw_id not in named]
        if not ids:
            return marked
        raw = RawHealthData
        notes = {
            raw_id: as_utc(first)
            for raw_id, first in await session.execute(
                select(Pending.raw_id, Pending.first_missed_at)
                .join(raw, raw.id == Pending.raw_id)
                .where(
                    among(session, Pending.raw_id, ids),
                    # Not returned since the noted fetch began: the note holds.
                    unseen_since(raw, Pending.first_missed_at),
                )
            )
        }
        latest = self.since - SECOND_MISS_AFTER
        marked += [raw_id for raw_id in ids if raw_id in notes and notes[raw_id] <= latest]
        self.waiting += sum(1 for raw_id in ids if raw_id in notes and notes[raw_id] > latest)
        first = sorted((raw_id for raw_id in ids if raw_id not in notes), key=str)
        await self._note(session, first)
        return marked

    async def forget(self, session: AsyncSession, ids: Collection) -> None:
        """Remove the notes of rows marked now, or returned under another row (a chunk of the
        marker's candidates at most: one statement)."""
        if ids:
            await session.execute(
                delete(Pending)
                .where(among(session, Pending.raw_id, sorted(ids, key=str)))
                .execution_options(synchronize_session=False)
            )

    async def _note(self, session: AsyncSession, ids: list) -> None:
        if not ids:
            return
        statement = dialect_insert(session, Pending.__table__)
        # A void note (the record was returned since) starts over at this fetch.
        statement = statement.on_conflict_do_update(
            index_elements=["raw_id"],
            set_={
                "data_type": statement.excluded.data_type,
                "first_missed_at": statement.excluded.first_missed_at,
            },
        )
        values = [
            {"raw_id": raw_id, "data_type": self.data_type, "first_missed_at": self.since}
            for raw_id in ids
        ]
        for offset in range(0, len(values), BATCH):
            await session.execute(statement, values[offset : offset + BATCH])
        self.noted += len(ids)

    def report(self) -> None:
        if self.noted or self.waiting:
            event(
                logger,
                "SOURCE_DELETIONS_FIRST_MISS",
                data_type=self.data_type,
                noted=self.noted,
                waiting=self.waiting,
            )


def carries_google_id(raw_json: object) -> bool:
    """The record has its own Google id (not a hollow name): one miss marks it."""
    name = google_name(raw_json)
    return name is not None and not hollow_name(name)


async def open_misses(
    session: AsyncSession, data_type: str, since: datetime
) -> PendingMisses | None:
    """The data type's misses for the complete fetch begun at ``since``, under the data type's
    deferral lock; ``None`` when another complete fetch holds it (nothing is noted or marked)."""
    if not await try_lock_deferrals(session, data_type):
        event(logger, "SOURCE_DELETIONS_MISSES_BUSY", data_type=data_type)
        return None
    await session.execute(
        delete(Pending)
        .where(Pending.data_type == data_type, Pending.first_missed_at < since - FIRST_MISS_KEPT)
        .execution_options(synchronize_session=False)
    )
    return PendingMisses(data_type, since)
