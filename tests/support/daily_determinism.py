"""Literal daily determinism vectors shared by both database engines."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from uuid import UUID

from sqlalchemy import text
from test_apple_readers import DAY, ZONE, at

from app.models.health import HeartRateVariability, OxygenSaturation, RestingHeartRate
from app.services.providers import apple_readers
from app.services.readers import ArchiveTrace, daily_window


def ranked(index, reverse):
    return UUID(int=1000 - index if reverse else index + 1)


async def reverse_scan(session, reverse):
    if reverse and session.get_bind().dialect.name == "sqlite":
        await session.execute(text("PRAGMA reverse_unordered_selects = ON"))


async def check_apple_scalar_order_and_mean(sessions, site, reverse, scan=False):
    first, later = at(7), at(8)
    previous = first - timedelta(days=1)
    if site == 12:
        values = (
            (RestingHeartRate, "0", first, {"bpm": 0}),
            (RestingHeartRate, "a", first, {"bpm": 61}),
            (RestingHeartRate, "b", first, {"bpm": 62}),
            (RestingHeartRate, "c", later, {"bpm": 63}),
        )
        expected = {DAY: {"resting_bpm": 63}}
    else:
        values = (
            (HeartRateVariability, "a", first, {"metrics": {"sdnn_ms": 0.0004}}),
            (HeartRateVariability, "b", later, {"metrics": {"sdnn_ms": 0.0006}}),
            (OxygenSaturation, "a", first, {"spo2": "97.0004"}),
            (OxygenSaturation, "b", later, {"spo2": "97.0006"}),
            (HeartRateVariability, "c", previous, {"metrics": {"sdnn_ms": 1.25}}),
        )
        expected = {DAY: {"spo2": 97}, previous.date(): {"hrv_ms": 1.25}}
    async with sessions() as session, session.begin():
        for index, (model, mark, stamp, fields) in enumerate(values):
            session.add(
                model(
                    id=ranked(index, reverse),
                    provider="APPLE",
                    google_data_point_id=f"apple:legacy:{mark}",
                    source_record_id="legacy",
                    timestamp=stamp,
                    **fields,
                )
            )
    async with sessions() as session:
        await reverse_scan(session, scan)
        window = daily_window(DAY, 2, ZONE)
        trace = ArchiveTrace()
        metrics = ("resting_bpm", "hrv_ms", "spo2")
        if site == 12:
            short = daily_window(DAY, 1, ZONE)
            short = replace(short, stop=later)
            result, _ = await apple_readers.daily_values(session, short, ZONE, metrics, trace=trace)
            assert result == {DAY: {"resting_bpm": 61}}
            assert str(ranked(1, reverse)) in trace.scalars[DAY, "resting_bpm", "HEALTH_KIT"].ids[0]
        result, _ = await apple_readers.daily_values(session, window, ZONE, metrics, trace=trace)
        assert result == expected
        if site == 12:
            assert str(ranked(3, reverse)) in trace.scalars[DAY, "resting_bpm", "HEALTH_KIT"].ids[0]
        else:
            assert (DAY, "hrv_ms", "HEALTH_KIT") not in trace.scalars


async def check_garmin_daily_binding(sessions, metric, state, reverse, scan=False):
    import pytest

    from app.models.health import Steps
    from app.services.providers import garmin_readers

    first, last = DAY - timedelta(days=1), DAY + timedelta(days=1)
    if metric == "steps":
        model, kind, value_field = Steps, "steps", "count"
        times = {"start_time": at(7), "end_time": at(8)}
    else:
        model, column, kind, _ = garmin_readers.SCALARS[metric]
        value_field, times = column.key, {"timestamp": at(7)}

    async with sessions() as session, session.begin():
        points = {
            "a": (DAY.isoformat(), 61),
            "b": (DAY.isoformat(), 0 if metric != "steps" else -1),
            "c": (first.isoformat() + ":alias", 70),
        }
        if state == "collision":
            points["b"] = (DAY.isoformat(), 62)
        elif state == "missing":
            points["a"] = (DAY.isoformat(), -1)
        for index, (mark, (day, value)) in enumerate(points.items()):
            session.add(
                model(
                    id=ranked(index, reverse),
                    provider="GARMIN",
                    google_data_point_id=f"garmin:legacy:{mark}",
                    source_record_id=f"{kind}:{day}",
                    **times,
                    **{value_field: value},
                )
            )
    async with sessions() as session:
        await reverse_scan(session, scan)
        trace = ArchiveTrace()
        reading = garmin_readers.DailyReading((metric,), "GARMIN", trace)
        if state == "collision":
            with pytest.raises(ValueError, match="Ambiguous Garmin daily binding"):
                await garmin_readers.read_daily_values(session, first, last, ZONE, reading)
            assert not trace.scalars
        else:
            result = await garmin_readers.read_daily_values(session, first, last, ZONE, reading)
            assert result == ({DAY: {metric: 61}} if state == "sole" else {})
            if state == "sole":
                assert str(ranked(0, reverse)) in trace.scalars[DAY, metric, "GARMIN"].ids[0]


async def check_google_step_shares(sessions, monkeypatch, reverse, scan=False, *, postgres=False):
    from zoneinfo import ZoneInfo

    from derived_records import T0, steps, store

    from app.services.archive import storage
    from app.services.interpretation import (
        canonical_daily,
        google_daily_readers,
        google_step_packets,
    )
    from app.services.readers import (
        CalendarRead,
        DashboardSources,
        PacketsUnusable,
        daily_window,
        step_window,
    )

    zone = ZoneInfo("UTC")
    day, before = T0.date(), (T0 - timedelta(days=1)).date()
    cross = steps("a", 3, T0 - timedelta(milliseconds=3), T0 + timedelta(milliseconds=15))
    # A different platform exercises the long arm without changing the half-step witness.
    from derived_records import PHONE

    long_start, long_stop = T0 + timedelta(days=2), T0 + timedelta(days=4)
    long = steps("long", 48, long_start, long_stop, source=PHONE)
    zero = steps("zero", 0, T0 + timedelta(hours=1))
    bad = steps("invalid", -1, long_stop)
    records = [cross, long, zero, bad]
    make = storage._raw_row
    ranks = {record["name"]: ranked(index, reverse) for index, record in enumerate(records)}

    def build(spec, item, *args, **kwargs):
        return {**make(spec, item, *args, **kwargs), "id": ranks[item.record["name"]]}

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_raw_row", build)
        await store(sessions, "steps", *(reversed(records) if reverse else records))
    window = daily_window(long_start.date(), 4, zone)
    packet_window = daily_window(day, 2, zone)
    sources = DashboardSources(metrics=("steps",))
    calendar = CalendarRead(day, zone, sources)
    async with sessions() as session:
        await reverse_scan(session, scan)
        reads = {}
        await google_daily_readers.read_steps(session, window, reads, calendar=calendar)
        check_step_days(reads, before, day, long_date=long_start.date())
        for target, share in ((before, 0.5), (day, 2.5)):
            result = await canonical_daily.canonical_day(session, target, "UTC")
            rows = [row for row in result["streams"] if row["metric"] == "steps"]
            row = next(r for r in rows if r["source_metadata"]["platform"] == "FITBIT")
            assert row["value"] == share
            assert row["observations"][0]["value"] == share
        invalid = await canonical_daily.canonical_day(session, long_stop.date(), "UTC")
        assert invalid["streams"][0]["value"] is None
        bounds = await google_daily_readers.archive_bounds(session, "steps", long_stop.date(), zone)
        assert (bounds.earliest, bounds.latest) == (before, day + timedelta(days=3))
    if postgres:
        from app.services.readers import refresh_step_hours

        await refresh_step_hours(sessions, budget=30)
        packed = {}
        async with sessions() as session:
            assert await google_step_packets.packed_steps(session, packet_window, packed, calendar)
        check_step_days(packed, before, day)

    async def partial(*_args, **_kwargs):
        yield cross
        raise PacketsUnusable

    monkeypatch.setattr(google_step_packets, "packed_documents", partial)
    async with sessions() as session:
        result = await google_daily_readers.daily_values(session, window, day, zone, sources)
    fallback = {next(iter(read.days.values()))["steps"].source: read for read in result}
    check_step_days(fallback, before, day, long_date=long_start.date())
    large = steps("large", 10_000_000_000_000_003, T0)
    allocation = step_window(large, T0, T0 + timedelta(hours=1))
    assert allocation is not None
    assert allocation.count == 10_000_000_000_000_003
    check_coprime_step_terms(T0, reverse)


def check_coprime_step_terms(at_midnight, reverse):
    from decimal import Decimal

    from app.services.interpretation.step_totals import StepTotals
    from app.services.readers import DailyRead

    terms = [
        (Decimal(65536), 1, 1),
        (Decimal(1), 1, 137438953555),
        (Decimal(1), 1, 137438953494),
        (Decimal(1), 1, 137438953367),
    ]
    total = StepTotals(at_midnight.date())
    for term in reversed(terms) if reverse else terms:
        total.add("FITBIT", at_midnight, term)
    sources = {"FITBIT": DailyRead({})}
    total.publish(sources)
    read = sources["FITBIT"]
    assert read.days[at_midnight.date()]["steps"].value == 65536
    assert read.step_hours == [65536.00000000003] + [None] * 23


def check_step_days(reads, before, day, *, long_date=None):
    assert set(reads) == ({"FITBIT"} if long_date is None else {"FITBIT", "HEALTH_KIT"})
    assert reads["FITBIT"].days[before]["steps"].value == 0
    assert reads["FITBIT"].days[day]["steps"].value == 2
    assert reads["FITBIT"].step_hours == [2.5, 0.0] + [None] * 22
    if long_date is not None:
        assert reads["HEALTH_KIT"].days[long_date]["steps"].value == 24
        assert reads["HEALTH_KIT"].step_hours is None


async def check_apple_step_shares(sessions, monkeypatch, reverse, site, scan=False):
    fixtures, expected = apple_step_vectors(site)
    await _check_apple_step_vectors(sessions, monkeypatch, reverse, scan, fixtures, expected)


async def _check_apple_step_vectors(sessions, monkeypatch, reverse, scan, fixtures, expected):
    from test_apple_readers import ingest

    from app.core.providers import apple_record_key
    from app.services.providers import apple_normalize

    ranks = {
        apple_record_key(record.channel, record.kind, record.key): ranked(index, reverse)
        for index, record in enumerate(fixtures)
    }
    writer = apple_normalize.write_rows

    async def write_ranked(session, model, rows):
        written = [{**row, "id": ranks[row["google_data_point_id"]]} for row in rows]
        return await writer(session, model, written)

    with monkeypatch.context() as patch:
        patch.setattr(apple_normalize, "write_rows", write_ranked)
        await ingest(sessions, *(reversed(fixtures) if reverse else fixtures))
    async with sessions() as session:
        await reverse_scan(session, scan)
        for day, (total, hours, undivided) in expected.items():
            trace = ArchiveTrace()
            values, chart = await apple_readers.daily_values(
                session, daily_window(day, 1, ZONE), ZONE, ("steps",), trace=trace
            )
            assert values == ({} if total is None else {day: {"steps": total}})
            assert chart == [hours.get(h) for h in range(24)]
            assert (day in trace.undivided_steps) is undivided


async def check_apple_adjacent_steps(sessions, monkeypatch, reverse, scan=False):
    from apple_norm_records import quantity
    from sqlalchemy import select
    from test_apple_readers import PHONE

    from app.models.apple import AppleRawRecord

    fixtures = [
        quantity("StepCount", "0.1", "count", at(8), at(8, 10)),
        quantity("StepCount", "0.25", "count", at(8, 10), at(8, 20), source=PHONE),
    ]
    await _check_apple_step_vectors(
        sessions, monkeypatch, reverse, scan, fixtures, {DAY: (0, {8: 0.4}, False)}
    )
    async with sessions() as session:
        await reverse_scan(session, scan)
        ids = await session.execute(select(AppleRawRecord.id, AppleRawRecord.body_sha256))
        trace = ArchiveTrace()
        window = daily_window(DAY, 1, ZONE)
        traced = await apple_readers.daily_values(session, window, ZONE, ("steps",), trace=trace)
        assert traced == await apple_readers.daily_values(session, window, ZONE, ("steps",))
        expected = tuple(sorted(f"raw.apple.{identifier}.{sha}" for identifier, sha in ids))
        assert len(expected) == 2
        assert trace.scalars[DAY, "steps", "HEALTH_KIT"].ids == expected


async def check_google_adjacent_steps(sessions, monkeypatch, reverse, scan=False):
    from zoneinfo import ZoneInfo

    from derived_records import T0, steps, store
    from sqlalchemy import select

    from app.models.state import RawHealthData
    from app.services.archive import storage
    from app.services.interpretation import canonical_daily, google_daily_readers
    from app.services.readers import CalendarRead, DashboardSources

    raw_row = storage._raw_row
    records = [steps("a", "0.1", T0), steps("b", "0.2", T0 + timedelta(hours=1))]
    ranks = {record["name"]: ranked(index, reverse) for index, record in enumerate(records)}

    def build(spec, item, *args, **kwargs):
        return {**raw_row(spec, item, *args, **kwargs), "id": ranks[item.record["name"]]}

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_raw_row", build)
        await store(sessions, "steps", *(reversed(records) if reverse else records))
    day, zone = T0.date(), ZoneInfo("UTC")
    calendar = CalendarRead(day, zone, DashboardSources(metrics=("steps",)))
    async with sessions() as session:
        await reverse_scan(session, scan)
        result = await canonical_daily.canonical_day(session, day, "UTC")
        (stream,) = (row for row in result["streams"] if row["metric"] == "steps")
        assert [row["value"] for row in stream["observations"]] == [0.1, 0.2]
        assert stream["value"] == 0.3
        trace = ArchiveTrace()
        window = daily_window(day, 1, zone)
        values = {}
        await google_daily_readers.read_steps(
            session, window, values, calendar=calendar, trace=trace
        )
        assert values["FITBIT"].days[day]["steps"].value == 0
        assert values["FITBIT"].step_hours == [0.1, 0.2] + [None] * 22
        ids = await session.execute(select(RawHealthData.id, RawHealthData.payload_hash))
        expected = tuple(sorted(f"raw.google.{identifier}.{sha}" for identifier, sha in ids))
        assert len(expected) == 2
        assert trace.scalars[day, "steps", "FITBIT"].ids == expected


def apple_step_vectors(site):
    from apple_norm_records import hae_metric, quantity, stamp
    from test_apple_readers import BAND, PHONE

    def bucket(count, hour, day=DAY, **metadata):
        point = {"date": stamp(at(hour, day=day)), "qty": count, "source": BAND, **metadata}
        return hae_metric("step_count", "count", point, aggregation="days")

    def slot(count, hour, day=DAY, source=PHONE):
        return hae_metric(
            "step_count",
            "count",
            {"date": stamp(at(hour, day=day)), "qty": count, "source": source},
            aggregation="hours",
        )

    next_day = DAY + timedelta(days=1)
    if site == 16:
        spring, autumn = (
            at(0, day=DAY.replace(month=3, day=30)),
            at(0, day=DAY.replace(month=10, day=26)),
        )
        night = at(0, day=next_day)
        return (
            [
                quantity(
                    "StepCount",
                    147,
                    "count",
                    night - timedelta(seconds=1),
                    night + timedelta(seconds=97),
                ),
                bucket(23, 0, spring.date(), timeZone=ZONE.key),
                bucket(25, 0, autumn.date(), timeZone=ZONE.key),
                slot(40, 8, autumn.date(), source=BAND),
            ],
            {
                DAY: (2, {23: 1.5}, False),
                spring.date(): (23, {hour: 1.0 for hour in range(24) if hour != 2}, False),
                autumn.date(): (25, {**dict.fromkeys(range(24), 1.0), 2: 2.0}, False),
            },
        )
    if site == 17:
        # The terms are individually observed. Their exact device sum is a tie at 0.5.
        disjoint_day = next_day + timedelta(days=1)
        start = at(8, day=disjoint_day)
        return (
            [
                bucket(0.048, 0),
                bucket(0.171, 1),
                bucket(0.281, 2),
                bucket(-1, 0, next_day),
                quantity("StepCount", 0.2, "count", start, start + timedelta(minutes=10)),
                quantity(
                    "StepCount",
                    0.1,
                    "count",
                    start + timedelta(minutes=5),
                    start + timedelta(minutes=15),
                ),
                quantity(
                    "StepCount",
                    0.3,
                    "count",
                    start + timedelta(minutes=15),
                    start + timedelta(minutes=25),
                ),
                quantity(
                    "StepCount",
                    0.5,
                    "count",
                    start,
                    start + timedelta(minutes=25),
                    source=PHONE,
                ),
            ],
            {
                DAY: (0, {}, True),
                next_day: (None, {}, False),
                disjoint_day: (1, {8: 0.6}, False),
            },
        )
    chart_day = next_day + timedelta(days=1)
    return (
        [
            bucket(0.3, 0),
            slot(0.1, 8),
            slot(0.2, 9),
            quantity("StepCount", 0.3, "count", at(11)),
            bucket(0.8, 0, next_day),
            slot(0.1, 8, next_day),
            slot(0.7, 9, next_day),
            quantity("StepCount", 0.15, "count", at(11, day=chart_day)),
        ],
        {
            DAY: (0, {11: 0.3}, False),
            next_day: (1, {8: 0.1, 9: 0.7}, False),
            chart_day: (0, {11: 0.2}, False),
        },
    )


async def check_google_summary_order(sessions, monkeypatch, clock, reverse, scan=False):
    from zoneinfo import ZoneInfo

    from derived_records import DAY as google_day
    from derived_records import store, summary

    from app.services.archive import storage
    from app.services.interpretation.google_daily_readers import read_summaries
    from app.services.readers import DashboardSources

    kind, metric, source = "daily-resting-heart-rate", "resting_bpm", "FITBIT"
    upper = summary(kind, "Z", beatsPerMinute=61)
    lower = summary(kind, "a", beatsPerMinute=62)
    rejected = summary(kind, "z", beatsPerMinute=0)
    records = (upper, lower, rejected)
    ranks = {record["name"]: ranked(index, reverse) for index, record in enumerate(records)}
    make = storage._raw_row

    def build(spec, item, *args, **kwargs):
        return {**make(spec, item, *args, **kwargs), "id": ranks[item.record["name"]]}

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_raw_row", build)
        await store(sessions, kind, *(reversed(records) if reverse else records))
    window = daily_window(google_day, 1, ZoneInfo("UTC"))
    for refetch, winner, value in ((False, lower, 62), (True, upper, 61)):
        if refetch:
            clock.advance(seconds=1)
            await store(sessions, kind, upper)
        async with sessions() as session:
            await reverse_scan(session, scan)
            for projected in (False, True):
                sources = DashboardSources(metrics=(metric,), project_google_summaries=projected)
                trace = ArchiveTrace(decoded_summaries={})
                reads = {}
                async with capture_summary_order(session, monkeypatch):
                    await read_summaries(session, window, sources, reads, trace=trace)
                assert reads[source].days[google_day][metric].value == value
                key = google_day, metric, source
                assert trace.decoded_summaries[key] == 2  # winner and one rival
                assert str(ranks[winner["name"]]) in trace.scalars[key].ids[0]


@asynccontextmanager
async def capture_summary_order(session, monkeypatch):
    stream = session.stream
    dialect = session.get_bind().dialect
    statements = []

    async def capture(statement, *args, **kwargs):
        statements.append(str(statement.compile(dialect=dialect)).rsplit("ORDER BY", 1)[1])
        return await stream(statement, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(session, "stream", capture)
        yield
    collation = '"C"' if dialect.name == "postgresql" else '"BINARY"'
    [order] = statements
    assert f"google_data_point_id COLLATE {collation}" in order
    assert order.strip().endswith("raw_health_data.id")
