"""Which parts of a timed Apple step interval a source's daily totals already cover.

A daily total covers its whole source-local day for its channel and device; timed rows count
only outside those days, and fixed (zoned) days merge with offset-only dates per clock.
"""

from datetime import UTC, date, datetime, timedelta, timezone

from app.services.providers.apple_steps import _Coverage

PLUS_TWO = timezone(timedelta(hours=2))
DAY = date(2026, 6, 10)


def at(day, hour, clock=UTC):
    return datetime(day.year, day.month, day.day, hour, tzinfo=clock).astimezone(UTC)


def test_timed_steps_count_only_outside_covered_days():
    coverage = _Coverage(dates={DAY})
    start, stop = at(DAY, 20) - timedelta(days=1), at(DAY, 4) + timedelta(days=1)
    assert list(coverage.uncovered(start, stop, UTC)) == [
        (start, at(DAY, 0)),
        (at(DAY, 0) + timedelta(days=1), stop),
    ]
    inside = (at(DAY, 9), at(DAY, 10))
    assert list(coverage.uncovered(*inside, UTC)) == []


def test_overlapping_and_touching_days_merge_into_one_span():
    nextday = DAY + timedelta(days=1)
    fixed = [(at(DAY, 12), at(DAY, 23))]  # a zoned day reaching into the offset date
    coverage = _Coverage(fixed=fixed, dates={DAY, nextday})
    start, stop = at(DAY, 0) - timedelta(hours=1), at(nextday, 0) + timedelta(days=1, hours=1)
    assert list(coverage.uncovered(start, stop, UTC)) == [
        (start, at(DAY, 0)),
        (at(nextday, 0) + timedelta(days=1), stop),
    ]


def test_an_instant_counts_unless_a_covered_day_holds_it():
    coverage = _Coverage(dates={DAY})
    before, inside, after = (
        at(DAY, 0) - timedelta(hours=1),
        at(DAY, 5),
        at(DAY, 0) + timedelta(days=2),
    )
    assert list(coverage.uncovered(before, before, UTC)) == [(before, before)]
    assert list(coverage.uncovered(inside, inside, UTC)) == []
    assert list(coverage.uncovered(after, after, UTC)) == [(after, after)]


def test_offset_dates_are_cut_per_clock_and_remembered():
    coverage = _Coverage(dates={DAY})
    start, stop = at(DAY, 0) - timedelta(hours=3), at(DAY, 0)
    # At +02:00 the covered day starts two hours before UTC midnight.
    assert list(coverage.uncovered(start, stop, PLUS_TWO)) == [(start, at(DAY, 0, PLUS_TWO))]
    assert list(coverage.uncovered(start, stop, UTC)) == [(start, stop)]
    assert set(coverage.by_offset) == {PLUS_TWO, UTC}


def test_the_last_representable_day_reaches_the_end_of_time():
    coverage = _Coverage(dates={date.max})
    last = datetime.max.replace(tzinfo=UTC)
    start = datetime.combine(date.max, datetime.min.time(), UTC) - timedelta(hours=1)
    assert list(coverage.uncovered(start, last, UTC)) == [(start, start + timedelta(hours=1))]
