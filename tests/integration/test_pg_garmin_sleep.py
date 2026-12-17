"""Real PostgreSQL Numeric rounding must not erase Garmin's source sign."""

from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from garmin_records import store_page
from sqlalchemy import select
from test_garmin_normalize import DAY, NOW, garmin_sleep

from app.models.health import SleepSession
from app.services.providers.garmin_normalize import normalize_window
from app.services.providers.garmin_readers import daily_values

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "field,column",
    [("sleepTimeSeconds", "duration_seconds"), ("awakeSleepSeconds", "awake_seconds")],
)
@pytest.mark.parametrize("value", [-0.0001, "-0.0001", "-1e-1000", "-0e-1000", "0.0001"])
async def test_garmin_sleep_sign_survives_real_numeric_rounding(pg_sessions, field, column, value):
    for index, payload in enumerate(
        (garmin_sleep(DAY), {**garmin_sleep(DAY), field: value}, garmin_sleep(DAY))
    ):
        await store_page(pg_sessions, "sleep", [payload], NOW + timedelta(minutes=index))
        async with pg_sessions.begin() as session:
            await normalize_window(session, DAY, DAY)
        async with pg_sessions() as session:
            values = await daily_values(
                session, DAY, DAY, ZoneInfo("UTC"), metrics=("sleep_seconds",)
            )
            if index == 1:
                assert (
                    await session.scalar(
                        select(getattr(SleepSession, column)).order_by(SleepSession.id.desc())
                    )
                    == 0
                )
                source = Decimal(str(value))
                # The body keeps 1200 s awake: a duration below it is a negative balance, not
                # a zero night (as in test_garmin_sleep_validity.py on the unit engines).
                negative = source < (1200 if field == "sleepTimeSeconds" else 0)
                if negative:
                    assert values == {}
                else:
                    assert values[DAY]["sleep_seconds"] == 28800
            else:
                assert values[DAY]["sleep_seconds"] == 27600


@pytest.mark.parametrize(
    "duration,awake,stored,expected",
    [
        ("0.0001", 0, (0, 0), 0),
        ("-0e-1000", 0, (0, 0), 0),
        ("1200.0004", 1200, (1200, 1200), 0),
        (1200, "1200.0004", (1200, 1200), None),
    ],
)
async def test_garmin_sleep_remainder_sign_survives_real_numeric_rounding(
    pg_sessions, duration, awake, stored, expected
):
    """A stored zero remainder is a measured zero only when the raw remainder is not negative."""
    body = {**garmin_sleep(DAY), "sleepTimeSeconds": duration, "awakeSleepSeconds": awake}
    await store_page(pg_sessions, "sleep", [body], NOW)
    async with pg_sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
    async with pg_sessions() as session:
        row = (await session.execute(select(SleepSession))).scalar_one()
        assert (row.duration_seconds, row.awake_seconds) == stored
        values = await daily_values(session, DAY, DAY, ZoneInfo("UTC"), metrics=("sleep_seconds",))
    assert values == ({} if expected is None else {DAY: {"sleep_seconds": expected}})
