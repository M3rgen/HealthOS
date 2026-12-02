"""Streams a complete fetch did not return at all: their rows are not marked deleted yet.

Google sometimes leaves a whole source out of a list answer for hours, then returns it again:
the same twelve-hour distance window can come back with a watch's minute records and a phone's,
then with the phone's alone, then with both again, and every short answer marked the watch's rows
deleted until the next long one returned them.
A source that returned nothing at all in a complete fetch says nothing about each of its rows:
they are held back, and a source that returned some records still has its missing rows marked.

A source here is a *stream*: the stable source fields (``RecordIdentity.stable``: platform,
recording method, form factor, manufacturer, package), not the whole fingerprint. A renamed
device changes its fingerprint but not its stream, so the rows of its old name are decided as
before (by record identity, app/services/identities/identity_presence.py); two devices of one
stream count as one, and one of them vanishing is not held back.

The rule needs no state of its own: the stream's newest sighting (``raw_source_sightings``,
written with every page that returned a fingerprint) older than the fetch's start means the
fetch did not return it. It holds back only while that sighting is recent (``SILENCE_GRACE``):
a stream Google has not returned anywhere for longer is gone, and the next complete fetch
marks its rows.

What it cannot detect at once: every record of a source deleted across a whole window while the
same source was returned elsewhere within ``SILENCE_GRACE``. Such rows are marked by the first
complete fetch of a window that also holds records of that source it still returns (the nightly
seven-day window, while the device uploads), or once the source has been silent everywhere for
``SILENCE_GRACE``. Rows without a source fingerprint (records carrying a Google id: sleep,
exercise) and fingerprints never sighted are decided as before.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.records import RecordType
from app.models.identity_tables import RawSourceSighting
from app.parsers.identity import record_identity

from .identity_schema import identity_tables_missing

# The longest a source Google stopped returning is held back. A device that skips a sync or a
# short outage on Google's side must not get its rows marked; three days leave room for both.
SILENCE_GRACE = timedelta(days=3)


@dataclass(frozen=True, slots=True)
class SilentSources:
    """The streams (stable source classes) of a data type the fetch begun at ``since`` did not
    return."""

    streams: frozenset[str] = frozenset()

    def holds(self, spec: RecordType, raw_json: object) -> bool:
        """The row's record is of a silent source (and so is not marked now)."""
        if not self.streams:
            return False
        identity = record_identity(spec, raw_json)
        return identity is not None and identity.stable in self.streams


async def silent_sources(session: AsyncSession, data_type: str, since: datetime) -> SilentSources:
    """Streams last returned before ``since`` (the complete fetch's start), within
    ``SILENCE_GRACE`` of it. One read of the data type's sightings (a row per fingerprint)."""
    if await identity_tables_missing(session):
        return SilentSources()
    sighting = RawSourceSighting
    newest = func.max(sighting.last_seen_at)
    rows = await session.scalars(
        select(sighting.stable_class)
        .where(sighting.data_type == data_type)
        .group_by(sighting.stable_class)
        .having(newest < since, newest >= since - SILENCE_GRACE)
    )
    return SilentSources(frozenset(rows.all()))
