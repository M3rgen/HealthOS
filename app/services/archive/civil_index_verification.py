"""Read-only membership check of the civil-day index of Google daily summaries (0063).

The index holds one key for every daily summary whose payload's civil date differs from the
UTC date of its start (or that has no start); readers take remote summaries from it alone.
A key the writer missed (a damaged extractor, a hand edit) or one left behind is invisible to
guard verification, so the integrity verification recomputes every key with the relation's
own expression (``app.db.dialect``), independent of the installed function, and compares.
Only counts are reported; both comparisons run in the database.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, and_, case, exists, func, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.dialect import database, database_operation
from app.models.google_civil_days import PAYLOAD_KEYS, GoogleSummaryDiscordantDay
from app.models.state import RawHealthData

_KINDS = tuple(kind for kind, _, _ in PAYLOAD_KEYS)


@database_operation
def utc_day_text(session: AsyncSession, moment: ColumnElement) -> ColumnElement:
    """The UTC calendar date of a stored instant, as ``YYYY-MM-DD`` text."""
    return func.to_char(func.timezone("UTC", moment), "YYYY-MM-DD")


def _payload() -> ColumnElement:
    raw = RawHealthData.raw_json
    return case(
        *(
            (
                RawHealthData.data_type == kind,
                func.coalesce(*(raw.op("->")(key) for key in (json_key, payload_key, kind))),
            )
            for kind, json_key, payload_key in PAYLOAD_KEYS
        )
    )


async def verify_civil_index(session: AsyncSession) -> list[str]:
    """One error line with the counts of missing and of obsolete or extra keys, if any.

    Before 0063 the index does not exist: one line says so, and the guard verification's
    missing-trigger lines carry the rest of the upgrade diagnosis.
    """
    raw, side = RawHealthData, GoogleSummaryDiscordantDay
    present = await session.run_sync(
        lambda sync: inspect(sync.connection()).has_table(side.__tablename__)
    )
    if not present:
        return [
            f"civil-day index {side.__tablename__} missing: "
            "run `alembic upgrade head` before verifying"
        ]
    key = database(session).google_summary_day(_payload(), raw.__table__)
    expected = (
        select(
            raw.id.label("raw_id"),
            raw.data_type.label("data_type"),
            raw.source_start_time.label("start"),
            key.label("civil_day"),
        )
        .where(raw.data_type.in_(_KINDS))
        .subquery("expected")
    )
    start = expected.c.start
    discordant = (
        select(expected.c.raw_id, expected.c.data_type, expected.c.civil_day)
        .where(
            expected.c.civil_day.is_not(None),
            or_(start.is_(None), utc_day_text(session, start) != expected.c.civil_day),
        )
        .subquery("discordant")
    )
    keyed = and_(
        side.raw_id == discordant.c.raw_id,
        side.data_type == discordant.c.data_type,
        side.civil_day == discordant.c.civil_day,
    )
    missing = await session.scalar(
        select(func.count()).select_from(discordant).where(~exists().where(keyed))
    )
    stale = await session.scalar(
        select(func.count())
        .select_from(side)
        .where(side.civil_day.is_not(None), ~exists(select(discordant.c.raw_id).where(keyed)))
    )
    if not missing and not stale:
        return []
    return [
        f"civil-day index: {missing} discordant daily summaries without their key, "
        f"{stale} obsolete or extra keys"
    ]
