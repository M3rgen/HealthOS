"""The raw daily step read meets its rows in the hour packets' order (start, key, id), a total
order: a compensated sum then gets the same last bits from raw rows and from packets, whatever
plan or insertion order. Invented values; both engines."""

from datetime import timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from derived_records import T0, steps, store

from app.services.interpretation import google_daily_readers
from app.services.readers import CalendarRead, DashboardSources, DashboardWindow


@pytest.mark.parametrize("descending", [False, True])
async def test_the_raw_step_read_orders_rows_by_start_key_and_id(sessions, monkeypatch, descending):
    from app.services.archive import storage

    hour = T0 + timedelta(hours=10)
    long_start = hour - timedelta(days=2)  # a long interval: the read's second part
    records = [
        steps("b-short", 10, hour, hour + timedelta(minutes=5)),
        steps("a-short", 10, hour, hour + timedelta(minutes=5)),  # the same start: key decides
        steps("late", 10, hour + timedelta(minutes=30), hour + timedelta(minutes=35)),
        steps("long", 100, long_start, hour + timedelta(minutes=1)),
    ]
    make = storage._raw_row
    ids = iter(range(len(records), 0, -1) if descending else range(1, len(records) + 1))
    monkeypatch.setattr(
        storage, "_raw_row", lambda *a, **k: {**make(*a, **k), "id": UUID(int=next(ids))}
    )
    await store(sessions, "steps", *records)
    monkeypatch.setattr(storage, "_raw_row", make)
    seen = []
    real = google_daily_readers.step_window

    def recording(record, start, stop):
        seen.append(record["name"].rsplit("/", 1)[-1])
        return real(record, start, stop)

    monkeypatch.setattr(google_daily_readers, "step_window", recording)
    window = DashboardWindow(hour.date(), hour.date(), hour, hour + timedelta(hours=1))
    calendar = CalendarRead(hour.date(), ZoneInfo("UTC"), DashboardSources())
    async with sessions() as session:
        await google_daily_readers.read_steps(session, window, {}, calendar=calendar)
    # Earliest start first; at one start the key decides (the id only after equal keys).
    assert seen == ["long", "a-short", "b-short", "late"]


@pytest.mark.parametrize("descending", [False, True])
async def test_the_canonical_days_interval_read_orders_rows_by_start_key_and_id(
    sessions, monkeypatch, descending
):
    """The canonical day meets its step intervals in the same total order, so its sums and
    accumulators get one result whatever the plan (the reader rule compares a stored day
    with a fresh one)."""
    from app.services.archive import storage
    from app.services.interpretation import canonical_daily

    hour = T0 + timedelta(hours=10)
    records = [
        steps("b-short", 10, hour, hour + timedelta(minutes=5)),
        steps("a-short", 10, hour, hour + timedelta(minutes=5)),
        steps("late", 10, hour + timedelta(minutes=30), hour + timedelta(minutes=35)),
        steps("early", 10, hour - timedelta(hours=2), hour - timedelta(hours=1)),
    ]
    make = storage._raw_row
    ids = iter(range(len(records), 0, -1) if descending else range(1, len(records) + 1))
    monkeypatch.setattr(
        storage, "_raw_row", lambda *a, **k: {**make(*a, **k), "id": UUID(int=next(ids))}
    )
    await store(sessions, "steps", *records)
    monkeypatch.setattr(storage, "_raw_row", make)
    seen = []
    real = canonical_daily._step_observation

    def recording(record, *args):
        seen.append(record.google_data_point_id.rsplit("/", 1)[-1])
        return real(record, *args)

    monkeypatch.setattr(canonical_daily, "_step_observation", recording)
    async with sessions() as session:
        await canonical_daily.canonical_day(session, hour.date(), "UTC")
    assert seen == ["early", "a-short", "b-short", "late"]
