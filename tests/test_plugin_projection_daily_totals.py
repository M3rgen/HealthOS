"""Daily summaries of projected rows: windows, per-kind aggregation and day boundaries.

The aggregation is checked on invented projected rows by replacing only the row source of
the reader; the database query is covered elsewhere.
"""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.plugin_types import DEFAULT_BUDGETS, LegacySourceBinding, ReadWindow
from app.services.archive import LegacyArchive, PluginArchiveError
from app.services.providers import plugin_projection_reading as reading

BINDING = LegacySourceBinding("example.daily", "DAILY", "daily:", "SYNTHETIC")
DAY = datetime(2097, 3, 10, tzinfo=UTC)


def _window(days=1, **changes):
    return ReadWindow(**({"start": DAY, "stop": DAY + timedelta(days=days)} | changes))


def _row(kind, start, *, end=None, channel="default", **values):
    payload = {"start_time": start.isoformat(), **values}
    if end is not None:
        payload["end_time"] = end.isoformat()
    return {"kind": kind, "channel": channel, "device": None, "values": payload}


class FixedRows(reading.ProjectionReader):
    def __init__(self, rows):
        super().__init__(None, BINDING, None, None)
        self.fixed = rows
        self.requests = []

    async def rows(self, kind, window, limit, *, wake_day=False):
        self.requests.append((kind, limit, wake_day))
        for row in self.fixed:
            yield row


async def _daily(kind, rows, window=None):
    reader = FixedRows(rows)
    result = await reader.daily(kind, window or _window(2))
    return reader, {
        day: {metric: value.value for metric, value in metrics.items()}
        for read in result
        for day, metrics in read.days.items()
    }


# Windows.


@pytest.mark.parametrize(
    "window",
    [
        _window(timezone="Not/AZone"),
        _window(start=datetime(2097, 3, 10)),
        _window(stop=DAY),
        _window(days=DEFAULT_BUDGETS.metric_days + 1),
        _window(metrics=["steps"]),
        _window(sources=("",)),
        _window(metrics=("x" * 129,)),
        _window(metrics=("m" * 128,) * 9_000),
    ],
    ids=["zone", "naive", "empty", "too-long", "list", "empty-name", "long-name", "many-bytes"],
)
def test_invalid_read_windows_are_refused(window):
    with pytest.raises(PluginArchiveError, match="archive_query_window"):
        reading.validate_window(window)


def test_a_valid_window_is_accepted():
    reading.validate_window(_window(timezone="Europe/Brussels", metrics=("steps",)))


async def test_unknown_kind_and_wrong_limits_are_refused_before_reading():
    reader = reading.ProjectionReader(None, BINDING, None, None)
    with pytest.raises(PluginArchiveError, match="archive_query_kind"):
        await reader.query("blood_type", _window(), 10)
    for limit in (0, True, DEFAULT_BUDGETS.metric_records + 1):
        with pytest.raises(PluginArchiveError, match="archive_query_limit"):
            await reader.query("steps", _window(), limit)


async def test_a_window_for_other_sources_reads_nothing():
    reader = reading.ProjectionReader(None, BINDING, None, None)
    assert await reader.query("steps", _window(sources=("OTHER",)), 10) == []


def test_retained_rows_need_a_legacy_archive_of_the_same_source():
    retained = object()
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        reading.ProjectionReader(None, BINDING, None, retained)
    other = LegacyArchive(LegacySourceBinding("example.other", "O", "o:", "O"), {})
    with pytest.raises(PluginArchiveError, match="projection_binding"):
        reading.ProjectionReader(None, BINDING, other, retained)


def test_normalized_values_need_a_timestamp():
    with pytest.raises(PluginArchiveError, match="projection_timestamp"):
        reading.normalized_values("steps", SimpleNamespace(start_time=None), {})


# Aggregation per kind.


async def test_interval_totals_are_split_across_local_days():
    start = DAY + timedelta(hours=23)
    reader, days = await _daily(
        "steps", [_row("steps", start, end=start + timedelta(hours=2), value=120)]
    )
    assert days == {date(2097, 3, 10): {"steps": 60.0}, date(2097, 3, 11): {"steps": 60.0}}
    assert reader.requests == [("steps", DEFAULT_BUDGETS.metric_records + 1, False)]


async def test_interval_totals_are_clipped_to_the_window():
    start = DAY - timedelta(hours=1)
    _reader, days = await _daily(
        "distance", [_row("distance", start, end=start + timedelta(hours=2), value=10.0)]
    )
    assert days == {date(2097, 3, 10): {"distance": 5.0}}


async def test_point_values_use_the_last_or_the_mean_by_kind():
    rows = [
        _row("resting_heart_rate", DAY + timedelta(hours=1), value=50),
        _row("resting_heart_rate", DAY + timedelta(hours=2), value=54),
    ]
    _reader, days = await _daily("resting_heart_rate", rows)
    assert days == {date(2097, 3, 10): {"resting_bpm": 54}}
    rows = [
        _row("oxygen_saturation", DAY + timedelta(hours=1), value=96),
        _row("oxygen_saturation", DAY + timedelta(hours=2), value=98),
        _row("oxygen_saturation", DAY - timedelta(hours=2), value=10),
    ]
    _reader, days = await _daily("oxygen_saturation", rows)
    assert days == {date(2097, 3, 10): {"spo2": 97.0}}


async def test_scalar_metrics_are_named_by_their_metric_type():
    rows = [_row("scalar_metrics", DAY + timedelta(hours=3), value=7, metric_type="hydration")]
    _reader, days = await _daily("scalar_metrics", rows)
    assert days == {date(2097, 3, 10): {"hydration": 7}}


async def test_rows_outside_the_requested_metrics_are_skipped():
    rows = [_row("scalar_metrics", DAY + timedelta(hours=3), value=7, metric_type="hydration")]
    _reader, days = await _daily("scalar_metrics", rows, _window(2, metrics=("glucose",)))
    assert days == {}
    _reader, days = await _daily("steps", [_row("steps", DAY, value=None)])
    assert days == {}


async def test_sleep_counts_on_its_wake_day_without_awake_stages():
    bedtime = DAY + timedelta(hours=22)
    wake = bedtime + timedelta(hours=8)
    rows = [
        _row("sleep_sessions", bedtime, end=wake, duration_seconds=25_200, stage="deep"),
        _row("sleep_sessions", bedtime, end=wake, duration_seconds=1_800, stage="awake"),
        _row(
            "sleep_sessions",
            bedtime,
            end=DAY + timedelta(days=3),
            duration_seconds=60,
            stage="light",
        ),
    ]
    reader, days = await _daily("sleep_sessions", rows)
    assert days == {date(2097, 3, 11): {"sleep_seconds": 25_200}}
    assert reader.requests[0][2] is True


async def test_hrv_reports_sdnn_beside_rmssd_when_requested():
    rows = [
        _row(
            "heart_rate_variability",
            DAY + timedelta(hours=6),
            value=40.0,
            metrics={"sdnn_ms": 55.0},
        )
    ]
    _reader, days = await _daily("heart_rate_variability", rows)
    assert days == {date(2097, 3, 10): {"hrv_ms": 40.0, "sdnn_ms": 55.0}}
    _reader, days = await _daily("heart_rate_variability", rows, _window(2, metrics=("sdnn_ms",)))
    assert days == {date(2097, 3, 10): {"sdnn_ms": 55.0}}


async def test_too_many_rows_for_one_daily_read_are_refused(monkeypatch):
    monkeypatch.setattr(
        reading,
        "DEFAULT_BUDGETS",
        SimpleNamespace(metric_records=1, metric_days=90, json_input_bytes=1024),
    )
    rows = [_row("steps", DAY, value=1), _row("steps", DAY, value=2)]
    with pytest.raises(PluginArchiveError, match="archive_query_limit"):
        await _daily("steps", rows)
