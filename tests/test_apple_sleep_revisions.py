"""Reconcile phone sleep summaries by archive order and their own ending interval."""

from datetime import timedelta

import pytest
from apple_fixtures import hae_body
from apple_fixtures import hae_metric as wire_metric
from apple_norm_records import hae_metric, sleep
from sqlalchemy import select
from test_apple_readers import BAND, DAY, DST_DAY, ZONE, at, ingest

from app.apple.hae import parse_hae
from app.models.apple import AppleRawRecord
from app.models.health import SleepSession
from app.services.providers.apple_normalize import normalize_archive
from app.services.providers.apple_receiver import receive_hae
from app.services.providers.apple_sleep import sleep_days
from app.services.readers import daily_window


def _summary(start, end, total, *, in_bed=False):
    prefix = "inBed" if in_bed else "sleep"
    return {
        f"{prefix}Start": start.isoformat(),
        f"{prefix}End": end.isoformat(),
        "totalSleep": total,
        "source": BAND,
    }


async def _deliver(sessions, point):
    body = hae_body(metrics=[wire_metric("sleep_analysis", "hr", point)])
    headers = {"Automation-Aggregation": "days"}
    parsed = parse_hae(body, headers).records[0]
    synthetic = hae_metric("sleep_analysis", "hr", point, aggregation="days")
    assert synthetic == parsed and synthetic.digest == parsed.digest
    assert await receive_hae(sessions, body, headers) == "ok"
    return parsed


async def _days(sessions, day):
    window = daily_window(day, 2, ZONE)
    async with sessions() as session:
        return await sleep_days(session, window.start, window.stop, ZONE)


@pytest.mark.parametrize("day", [DAY, DST_DAY], ids=["midnight", "dst-fold"])
@pytest.mark.parametrize(
    "corrected_first", [False, True], ids=["earlier-start-last", "later-start-last"]
)
async def test_summary_uses_latest_raw_id_with_stages_and_the_same_end(
    sessions, day, corrected_first
):
    prior = day - timedelta(days=1)
    end = at(6, day=day)
    original = _summary(at(22, day=prior), end, 8)
    corrected = _summary(at(21, day=prior), end, 9)
    first, last = (corrected, original) if corrected_first else (original, corrected)
    old = await _deliver(sessions, first)
    assert await _days(sessions, day) == {day: first["totalSleep"] * 3600}
    new = await _deliver(sessions, last)
    assert old.key != new.key
    await ingest(sessions, sleep("AsleepCore", at(23, day=prior), at(4, day=day), source=BAND))
    expected = {day: last["totalSleep"] * 3600}
    assert await _days(sessions, day) == expected
    async with sessions.begin() as session:
        await normalize_archive(session, batch=1)
        keys = (await session.scalars(select(AppleRawRecord.key).order_by(AppleRawRecord.id))).all()
        assert keys[:2] == [old.key, new.key] and len(keys) == 3
        assert len((await session.scalars(select(SleepSession.id))).all()) == 3
    assert await _days(sessions, day) == expected


async def test_separate_daytime_summaries_both_count_after_a_start_correction(sessions):
    original = await _deliver(sessions, _summary(at(9), at(10), 1, in_bed=True))
    await _deliver(sessions, _summary(at(14), at(16), 2, in_bed=True))
    assert await _days(sessions, DAY) == {DAY: 10800}
    revised = await _deliver(sessions, _summary(at(8), at(10), 2, in_bed=True))
    assert revised.key != original.key
    assert await _days(sessions, DAY) == {DAY: 14400}
