"""Select only Apple step and sleep coverage proven to be disjoint."""

import pytest
from apple_fixtures import hae_body
from apple_fixtures import hae_metric as wire_metric
from apple_norm_records import hae_metric, quantity, sleep, stamp
from test_apple_precedence import config
from test_apple_readers import BAND, DAY, PHONE, ZONE, at, ingest

from app.services.dashboard_views.dashboard import dashboard_data
from app.services.providers import apple_sleep
from app.services.providers.apple_receiver import receive_hae
from app.services.readers import DashboardQuery, daily_window


async def _board(sessions):
    async with sessions() as session:
        return await dashboard_data(
            session,
            query=DashboardQuery(DAY, 1, ZONE.key),
            settings=config("apple"),
        )


async def _steps(sessions):
    board = await _board(sessions)
    return board["days"][0]["steps"], board["charts"]["steps"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("phone_start", "phone_end", "total"),
    [(at(8, 30), at(9), 2000), (at(8, 15), at(8, 45), 1000), (at(8), at(8, 30), 1000)],
    ids=["adjacent", "partial-overlap", "same-interval"],
)
async def test_timed_steps_from_two_devices(sessions, reverse, phone_start, phone_end, total):
    records = [
        quantity("StepCount", 1000, "count", at(8), at(8, 30), source=BAND),
        quantity("StepCount", 1000, "count", phone_start, phone_end, source=PHONE),
    ]
    for item in reversed(records) if reverse else records:
        await ingest(sessions, item)
    value, chart = await _steps(sessions)
    assert value == chart[8] == total


async def test_competing_step_interval_does_not_hide_two_disjoint_intervals(sessions):
    await ingest(
        sessions,
        quantity("StepCount", 1000, "count", at(8), at(8, 20), source=BAND),
        quantity("StepCount", 1500, "count", at(8, 10), at(8, 50), source="Fixture third band"),
        quantity("StepCount", 1000, "count", at(8, 40), at(9), source=PHONE),
    )
    value, chart = await _steps(sessions)
    assert value == chart[8] == 2000


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("phone_hour", [8, 10])
async def test_export_and_phone_channel_coverage(sessions, reverse, phone_hour):
    export = quantity("StepCount", 1000, "count", at(8), at(9), source=BAND)
    phone = hae_body(
        metrics=[wire_metric("step_count", "count", {"date": stamp(at(phone_hour)), "qty": 1500})]
    )
    for channel in ("hae", "export") if reverse else ("export", "hae"):
        if channel == "export":
            await ingest(sessions, export)
        else:
            assert await receive_hae(sessions, phone, {"Automation-Aggregation": "hours"}) == "ok"
    value, chart = await _steps(sessions)
    if phone_hour == 10:
        assert (value, chart[8:11]) == (2500, [1000, None, 1500])
    else:
        assert (value, chart[8:11]) == (1500, [1500, None, None])


async def test_unknown_hour_competes_with_timed_steps_in_that_hour(sessions):
    await ingest(
        sessions,
        hae_metric(
            "step_count",
            "count",
            {"date": stamp(at(8)), "qty": 123, "source": BAND},
            aggregation="hours",
        ),
        hae_metric(
            "step_count",
            "count",
            {"start": stamp(at(8, 30)), "end": stamp(at(9)), "qty": 234, "source": PHONE},
        ),
    )
    value, chart = await _steps(sessions)
    assert value == chart[8] == 234


async def test_unknown_daily_bucket_competes_with_timed_channel(sessions):
    await ingest(
        sessions,
        hae_metric(
            "step_count",
            "count",
            {"date": stamp(at(0)), "qty": 2222, "source": BAND},
            aggregation="days",
        ),
        quantity("StepCount", 1000, "count", at(8), at(9), source=PHONE),
    )
    value, chart = await _steps(sessions)
    assert (value, chart) == (2222, [None] * 24)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("phone_start", "phone_end", "hours"),
    [(at(13), at(14), 8), (at(6), at(8), 7), (at(0), at(7), 7)],
    ids=["nap", "partial-overlap", "same-interval"],
)
async def test_sleep_from_two_devices(sessions, reverse, phone_start, phone_end, hours):
    records = [
        sleep("AsleepCore", at(0), at(7), source=BAND),
        sleep("AsleepCore", phone_start, phone_end, source=PHONE),
    ]
    for item in reversed(records) if reverse else records:
        await ingest(sessions, item)
    window = daily_window(DAY, 1, ZONE)
    async with sessions() as session:
        assert await apple_sleep.sleep_days(session, window.start, window.stop, ZONE) == {
            DAY: hours * 3600
        }
    board = await _board(sessions)
    assert board["days"][0]["sleep_seconds"] == hours * 3600


async def test_overlapping_summary_does_not_hide_two_disjoint_sessions(sessions):
    await ingest(
        sessions,
        sleep("AsleepCore", at(0), at(7), source=BAND),
        sleep("AsleepCore", at(13), at(14), source=PHONE),
        hae_metric(
            "sleep_analysis",
            "hr",
            {
                "sleepStart": stamp(at(6, 30)),
                "sleepEnd": stamp(at(13, 30)),
                "totalSleep": 7,
                "source": "Fixture third band",
            },
        ),
    )
    board = await _board(sessions)
    assert board["days"][0]["sleep_seconds"] == 28800
