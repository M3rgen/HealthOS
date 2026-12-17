"""The paid summary reads (``paid_summary_statement``, the current capture and the transfer's
input arm) test each paid row for civil candidacy (``paid_summary_day``) instead of joining
the window's candidates, whose rescans grew with paid rows times candidates without
statistics (tests/integration/test_pg_daily_paid_interval_work.py). On every kind of
summary row both give the same rows and civil days, on both engines."""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, insert, select

from app.db.dialect import database
from app.models.google_civil_days import GoogleSummaryDiscordantDay
from app.models.state import RawHealthData
from app.services.interpretation.google_daily_readers import paid_summary_statement
from app.services.interpretation.google_summary_values import (
    SUMMARY_FIELDS,
    civil_summary_candidates,
    paid_summary_day,
)
from app.services.readers import DashboardSources

FIRST = date(2042, 9, 19)
FOLLOWING = FIRST + timedelta(days=3)
SEEN = datetime(2042, 11, 1, tzinfo=UTC)
KINDS = tuple(SUMMARY_FIELDS)
KEYS = {
    "daily-resting-heart-rate": ("dailyRestingHeartRate", {"beatsPerMinute": 60}),
    "daily-heart-rate-variability": (
        "dailyHeartRateVariability",
        {"averageHeartRateVariabilityMilliseconds": 40},
    ),
    "daily-oxygen-saturation": ("dailyOxygenSaturation", {"averagePercentage": 97}),
}


def at(day: date, hour: int = 12) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def offset(days: int) -> date:
    return FIRST + timedelta(days=days)


# Number -> (data type, start, the payload's date: a date, an invalid value, or None).
ROWS = {
    # Ordinary: the start in the window; the date agrees, lies outside, is invalid or absent.
    1: ("daily-resting-heart-rate", at(offset(1)), offset(1)),
    2: ("daily-heart-rate-variability", at(offset(0), 0), offset(0)),
    3: ("daily-oxygen-saturation", at(offset(2), 23), offset(2)),
    4: ("daily-resting-heart-rate", at(offset(1)), offset(10)),
    5: ("daily-resting-heart-rate", at(offset(2)), {"year": 2042, "month": 13, "day": 1}),
    6: ("daily-heart-rate-variability", at(offset(2)), None),
    # Discordant: the start outside (or absent), the date inside (7-9) or outside (10, 11).
    7: ("daily-resting-heart-rate", at(offset(-2)), offset(1)),
    8: ("daily-oxygen-saturation", at(offset(5)), offset(0)),
    9: ("daily-heart-rate-variability", None, offset(2)),
    10: ("daily-resting-heart-rate", at(offset(-2)), offset(20)),
    11: ("daily-resting-heart-rate", None, offset(-1)),
    # Neither: start and date outside and agreeing; start at the following day exactly.
    12: ("daily-oxygen-saturation", at(offset(-4)), offset(-4)),
    13: ("daily-resting-heart-rate", at(FOLLOWING, 0), FOLLOWING),
    # Inside but not paid; a kind the read does not ask for.
    14: ("daily-resting-heart-rate", at(offset(1)), offset(1)),
    15: ("steps", at(offset(1)), None),
}
UNPAID = {14}


def ident(n: int) -> UUID:
    return UUID(int=0x5D3A7 * 10**6 + n)


def raw(n: int, kind: str, start: datetime | None, day: date | dict | None) -> dict:
    key = f"synthetic/{kind}/{n:03d}"
    document: dict = {"name": key}
    if kind in KEYS:
        name, fields = KEYS[kind]
        value = (
            {"year": day.year, "month": day.month, "day": day.day} if isinstance(day, date) else day
        )
        document[name] = fields | ({"date": value} if value is not None else {})
    return dict(
        id=ident(n),
        data_type=kind,
        google_data_point_id=key,
        raw_json=document,
        source_start_time=start,
        source_end_time=start,
        source_timezone="Europe/Brussels",
        payload_hash=f"{n:064x}",
        first_seen_at=SEEN,
        last_seen_at=SEEN,
    )


async def seed(sessions) -> tuple[UUID, ...]:
    async with sessions.begin() as session:
        await session.execute(
            insert(RawHealthData.__table__), [raw(n, *row) for n, row in ROWS.items()]
        )
    async with sessions() as session:
        # The discordant rows come from the raw rows' own triggers (4: an ordinary start
        # whose date lies elsewhere has one too).
        side = GoogleSummaryDiscordantDay
        found = set(await session.scalars(select(side.raw_id).where(side.civil_day.is_not(None))))
    assert found == {ident(n) for n in (4, 7, 8, 9, 10, 11)}
    return tuple(sorted(ident(n) for n in ROWS if n not in UNPAID))


def number(identifier: UUID) -> int:
    return identifier.int - 0x5D3A7 * 10**6


async def test_paid_summary_day_equals_the_joined_candidates(sessions):
    paid = await seed(sessions)
    async with sessions() as session:
        rows = RawHealthData
        civil = civil_summary_candidates(session, FIRST, FOLLOWING, KINDS)
        joined = (
            select(rows.id, civil.c.civil_day)
            .join(civil, rows.id == civil.c.id)
            .where(database(session).among(rows.id, paid))
            .order_by(rows.id)
        )
        day, candidate = paid_summary_day(session, rows, FIRST, FOLLOWING, KINDS)
        per_row = (
            select(rows.id, day.label("civil_day"))
            .where(database(session).among(rows.id, paid), candidate)
            .order_by(rows.id)
        )
        before = [tuple(row) for row in await session.execute(joined)]
        after = [tuple(row) for row in await session.execute(per_row)]
    assert after == before
    assert {number(identifier): day for identifier, day in after} == {
        1: offset(1).isoformat(),
        2: offset(0).isoformat(),
        3: offset(2).isoformat(),
        4: offset(10).isoformat(),
        5: None,
        6: None,
        7: offset(1).isoformat(),
        8: offset(0).isoformat(),
        9: offset(2).isoformat(),
    }


async def test_paid_summary_statement_equals_the_joined_form(sessions):
    paid = await seed(sessions)
    sources = DashboardSources()
    async with sessions() as session:
        rows = RawHealthData
        civil = civil_summary_candidates(session, FIRST, FOLLOWING, KINDS)
        day = civil.c.civil_day
        joined = (
            select(
                rows.id,
                rows.data_type,
                rows.payload_hash,
                rows.google_data_point_id,
                rows.source_start_time,
                rows.source_end_time,
                rows.source_timezone,
                day,
                sources.raw(KINDS).label("eligible"),
                func.row_number()
                .over(order_by=(rows.data_type, rows.google_data_point_id, rows.id))
                .label("ordinal"),
            )
            .join(civil, rows.id == civil.c.id)
            .where(database(session).among(rows.id, paid), day >= FIRST.isoformat())
            .where(day < FOLLOWING.isoformat())
        )
        statement = paid_summary_statement(session, (FIRST, FOLLOWING), sources, KINDS, list(paid))
        assert [c.key for c in statement.selected_columns] == [
            c.key for c in joined.selected_columns
        ]
        before = sorted(tuple(row) for row in await session.execute(joined))
        after = sorted(tuple(row) for row in await session.execute(statement))
    assert after == before
    assert sorted(number(row[0]) for row in after) == [1, 2, 3, 7, 8, 9]
