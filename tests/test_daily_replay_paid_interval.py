"""A paid replay's interval read tests each paid row for candidacy instead of joining the
window's candidates (tests/integration/test_pg_daily_paid_interval_work.py: the joined
form's work grew with paid rows times candidates without statistics). Both forms return
the same rows, columns and order, on every kind of row a window holds."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import insert
from support.paid_interval import joined_paid_interval_statement

from app.models.health import SleepSession, Steps
from app.models.identity_tables import RawHealthDataSupersession
from app.models.state import RawHealthData
from app.services.interpretation.canonical_daily import interval_statement

FIRST = datetime(2042, 9, 19, tzinfo=UTC)
STOP = FIRST + timedelta(days=2)
BEFORE = FIRST - timedelta(days=3)
AFTER = STOP + timedelta(days=3)
SEEN = datetime(2042, 11, 1, tzinfo=UTC)
NOON = FIRST + timedelta(hours=12)


def ident(n: int) -> UUID:
    return UUID(int=0x51EE9 * 10**6 + n)


def raw(n: int, kind: str, start: datetime | None, end: datetime | None, **extra) -> dict:
    key = f"synthetic/{kind}/{n:03d}"
    return dict(
        id=ident(n),
        data_type=kind,
        google_data_point_id=key,
        raw_json={"name": key},
        source_start_time=start,
        source_end_time=end,
        source_timezone="Europe/Brussels",
        payload_hash=f"{n:064x}",
        first_seen_at=SEEN,
        last_seen_at=SEEN,
        # Every row names every column: an executemany takes its columns from the first.
        **({"is_quarantined": False, "source_deleted_at": None} | extra),
    )


def normalized(n: int, kind: str, start: datetime, end: datetime, **extra) -> dict:
    return dict(
        id=UUID(int=n + 10**9),
        google_data_point_id=f"synthetic/{kind}/{n:03d}",
        start_time=start,
        end_time=end,
        **({"count": 10} if kind == "steps" else {}),
        **({"is_quarantined": False} | extra),
    )


HOUR = timedelta(hours=1)
# Number -> (raw bounds, normalized bounds or None, raw extras, normalized extras).
ROWS = {
    # Raw only, inside the window; two of them start together (the key breaks the tie).
    1: ((NOON, NOON + HOUR), None, {}, {}),
    2: ((NOON, NOON + HOUR), None, {}, {}),
    # Both sides inside.
    3: ((FIRST, FIRST + HOUR), (FIRST, FIRST + HOUR), {}, {}),
    # Raw inside, its normalized row outside.
    4: ((NOON, NOON + 2 * HOUR), (BEFORE, BEFORE + HOUR), {}, {}),
    # Raw outside, its normalized row inside (a step candidate only through it).
    5: ((BEFORE, BEFORE + HOUR), (NOON, NOON + HOUR), {}, {}),
    # Neither side inside; and a raw row after the window without a normalized row.
    6: ((BEFORE, BEFORE + HOUR), (AFTER, AFTER + HOUR), {}, {}),
    7: ((AFTER, AFTER + HOUR), None, {}, {}),
    # Raw quarantined; normalized quarantined.
    8: ((NOON, NOON + HOUR), (NOON, NOON + HOUR), {"is_quarantined": True}, {}),
    9: ((NOON, NOON + HOUR), (NOON, NOON + HOUR), {}, {"is_quarantined": True}),
    # Superseded by 11 (a live holder); 11 itself counts.
    10: ((NOON, NOON + HOUR), None, {}, {}),
    11: ((NOON + HOUR, NOON + 2 * HOUR), None, {}, {}),
    # Missing raw times: the normalized row is inside, the raw row has no date of its own.
    12: ((None, NOON + HOUR), (NOON, NOON + HOUR), {}, {}),
    13: ((NOON, None), (NOON, NOON + HOUR), {}, {}),
    14: ((None, None), None, {}, {}),
    # Marked deleted at the source.
    15: ((NOON, NOON + HOUR), None, {"source_deleted_at": SEEN}, {}),
    # Inside both ways but not paid.
    16: ((NOON, NOON + HOUR), (NOON, NOON + HOUR), {}, {}),
    # A sleep ending exactly at the window's start (kept) and at its stop (not).
    17: ((FIRST - 8 * HOUR, FIRST), (FIRST - 8 * HOUR, FIRST), {}, {}),
    18: ((STOP - 8 * HOUR, STOP), (STOP - 8 * HOUR, STOP), {}, {}),
}
UNPAID = {16}


async def seed(sessions, kind: str, model) -> tuple[UUID, ...]:
    async with sessions.begin() as session:
        await session.execute(
            insert(RawHealthData.__table__),
            [raw(n, kind, *bounds, **extra) for n, (bounds, _, extra, _) in ROWS.items()],
        )
        await session.execute(
            insert(model.__table__),
            [
                normalized(n, kind, *bounds, **extra)
                for n, (_, bounds, _, extra) in ROWS.items()
                if bounds is not None
            ],
        )
        await session.execute(
            insert(RawHealthDataSupersession.__table__),
            [
                dict(
                    old_raw_id=ident(10),
                    new_raw_id=ident(11),
                    data_type=kind,
                    old_google_data_point_id=f"synthetic/{kind}/010",
                    new_google_data_point_id=f"synthetic/{kind}/011",
                    reason="duplicate",
                    old_fingerprint="f" * 64,
                    new_fingerprint="f" * 64,
                    same_reading=True,
                    new_payload_hash=f"{11:064x}",
                )
            ],
        )
    return tuple(sorted(ident(n) for n in ROWS if n not in UNPAID))


async def both_forms(sessions, kind: str, model) -> tuple[list, list]:
    paid = await seed(sessions, kind, model)
    async with sessions() as session:
        joined = joined_paid_interval_statement(session, model, kind, FIRST, STOP, paid)
        per_row = interval_statement(session, model, kind, FIRST, STOP, paid_ids=paid)
        assert [c.key for c in per_row.selected_columns] == [c.key for c in joined.selected_columns]
        return (
            [tuple(row) for row in await session.execute(joined)],
            [tuple(row) for row in await session.execute(per_row)],
        )


def numbers(rows: list, kind: str) -> list[int]:
    return [int(row[0].removeprefix(f"synthetic/{kind}/")) for row in rows]


async def test_paid_steps_read_equals_the_joined_form(sessions):
    joined, per_row = await both_forms(sessions, "steps", Steps)
    assert per_row == joined
    # Start, key, id: 5 (a candidate through its normalized row) starts days before; 17
    # ends where the window starts (out), 18 where it stops (in).
    assert numbers(per_row, "steps") == [5, 3, 1, 2, 4, 11, 18]


async def test_paid_sleep_read_equals_the_joined_form(sessions):
    joined, per_row = await both_forms(sessions, "sleep", SleepSession)
    assert per_row == joined
    # Sleep belongs to its wake day: only the raw row's own end decides (17 ends at the
    # window's start: in; 18 at its stop: out; 5 only through its normalized row: out).
    assert numbers(per_row, "sleep") == [17, 3, 1, 2, 4, 11]
