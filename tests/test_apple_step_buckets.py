"""Civil step buckets and overlapping Health Auto Export representations."""

from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest
from apple_fixtures import hae_body, hae_metric
from sqlalchemy import select
from test_apple_readers import BAND, PHONE, ZONE, at

from app.core.timeutil import as_utc
from app.models.apple import AppleRawRecord
from app.models.health import Steps
from app.services.providers import apple_readers
from app.services.providers.apple_receiver import receive_hae
from app.services.readers import daily_window

SPRING = date(2042, 3, 30)
AUTUMN = date(2042, 10, 26)
ORDINARY = date(2042, 11, 13)


async def _send(sessions, day, count, *, iana=False, hour=None, source=BAND, daily_label="days"):
    point = {"date": at(hour or 0, day=day).isoformat(), "qty": count, "source": source}
    if iana:
        point["timeZone"] = ZONE.key if iana is True else iana
    payload = hae_body(metrics=[hae_metric("step_count", "count", point)])
    header = {"Automation-Aggregation": daily_label if hour is None else "hours"}
    assert await receive_hae(sessions, payload, header) == "ok"


async def _read(sessions, day, *, days=1, zone=ZONE):
    async with sessions() as session:
        values, chart = await apple_readers.daily_values(
            session, daily_window(day, days, zone), zone, ("steps",)
        )
    return {when: row["steps"] for when, row in values.items()}, chart


@pytest.mark.parametrize(("day", "hours"), [(SPRING, 23), (AUTUMN, 25), (ORDINARY, 24)])
@pytest.mark.parametrize("iana", [True, False], ids=["source-zone", "offset-only"])
async def test_daily_totals_follow_source_civil_days(sessions, day, hours, iana):
    count = 24000
    await _send(sessions, day, count, iana=iana)
    following = day + timedelta(days=1)
    days, chart = await _read(sessions, day)
    assert days == {day: count}
    assert (await _read(sessions, following, days=2))[0] == {day: count}
    async with sessions.begin() as session:
        row = (await session.scalars(select(Steps))).one()
        assert as_utc(row.end_time) - as_utc(row.start_time) == timedelta(
            hours=hours if iana else 0
        )
        # Existing archives can still carry the old fixed-width projection.
        row.end_time = as_utc(row.start_time) + timedelta(days=1)
    assert await _read(sessions, day) == (days, chart)
    async with sessions() as session:
        bounds = await apple_readers.archive_bounds(session, "steps", following, ZONE)
        assert (bounds.earliest, bounds.latest) == (day, day)
    if iana:
        hour = round(count / hours, 1)
        assert chart[2] == (
            None if hours == 23 else round(2 * count / hours, 1) if hours == 25 else hour
        )
        assert chart[3] == hour
        assert sum(value is not None for value in chart) == min(24, hours)
    else:
        assert chart == [None] * 24
        # A different display zone cannot supply the missing source IANA clock.
        assert await _read(sessions, day, zone=ZoneInfo("Pacific/Honolulu")) == (days, chart)


@pytest.mark.parametrize("daily_first", [True, False])
@pytest.mark.parametrize("second_device", [True, False])
async def test_daily_and_hourly_steps_are_alternative_representations(
    sessions, daily_first, second_device
):
    for daily in (daily_first, not daily_first):
        if daily:
            await _send(sessions, ORDINARY, 2400, iana=True)
        else:
            await _send(sessions, ORDINARY, 100, hour=8)
        days, chart = await _read(sessions, ORDINARY)
        assert days == {ORDINARY: 2400 if daily or daily_first else 100}
        assert chart[8] == 100
    if second_device:
        await _send(sessions, ORDINARY, 175, hour=8, source=PHONE)
        days, chart = await _read(sessions, ORDINARY)
        assert days == {ORDINARY: 2475} and chart[8] == 175
    async with sessions() as session:
        raws = (await session.scalars(select(AppleRawRecord))).all()
        assert len(raws) == 2 + second_device
        assert {raw.body["aggregation"] for raw in raws} == {"days", "hours"}


async def test_offset_only_daily_total_competes_without_inventing_hours(sessions):
    await _send(sessions, SPRING, 2400)
    await _send(sessions, SPRING, 4000, hour=8)
    await _send(sessions, SPRING, 170, hour=8, source=PHONE)
    assert await _read(sessions, SPRING) == ({SPRING: 2400}, [None] * 24)


async def test_daily_alias_does_not_use_a_system_zone_or_suppress_the_next_day(sessions):
    await _send(sessions, SPRING, 2400, iana="localtime", daily_label="Daily")
    following = SPRING + timedelta(days=1)
    await _send(sessions, following, 75, hour=0)
    assert await _read(sessions, following, days=2) == (
        {SPRING: 2400, following: 75},
        [75] + [None] * 23,
    )


async def test_suppressed_hour_in_another_display_date_does_not_extend_history(sessions):
    zone = ZoneInfo("Pacific/Honolulu")
    await _send(sessions, ORDINARY, 2400)
    await _send(sessions, ORDINARY, 150, hour=1)
    assert (await _read(sessions, ORDINARY, days=2, zone=zone))[0] == {ORDINARY: 2400}
    async with sessions() as session:
        bounds = await apple_readers.archive_bounds(session, "steps", ORDINARY, zone)
    assert (bounds.earliest, bounds.latest) == (ORDINARY, ORDINARY)
