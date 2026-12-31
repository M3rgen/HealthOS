"""Google records of several sources at one instant: the source precedence decides which counts.

The answer may not depend on the write order, a rewrite, the record names, the read plan or the
database; the suite runs on SQLite and PostgreSQL.
"""

from datetime import date, datetime, timedelta

import pytest
from derived_records import BAND, DAY, PHONE, T0, store
from profile_records import CASES, measurement
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.services.dashboard_views.dashboard import dashboard_data
from app.services.dashboard_views.dashboard_body import body_measurements
from app.services.dashboard_views.dashboard_profile import (
    BodyScope,
    body_readers,
    dashboard_profile,
)
from app.services.readers import DashboardSources, rows_by_instant
from app.services.readers.dashboard_queries import DashboardQuery

WATCH = {"platform": "HEALTH_KIT", "device": {"formFactor": "WATCH"}}
CONNECT = {"platform": "HEALTH_CONNECT"}
UNKNOWN = {"device": {"displayName": "Synthetic scale"}}
each_metric = pytest.mark.parametrize("kind,metric,field,raw_value,value", CASES)


def settings(**values) -> Settings:
    return Settings(_env_file=None, app_env="test", healthos_sources="google", **values)


async def shown(sessions, metric, day: date = DAY, **values):
    """What the profile shows for the day, after checking that the series says the same."""
    query = DashboardQuery(day, 1, "UTC")
    async with sessions() as session:
        profile = (await dashboard_data(session, query=query, settings=settings(**values)))[
            "profile"
        ].get(metric)
        series = (await body_measurements(session, query, settings=settings(**values)))["metrics"][
            metric
        ]
    newest = series["points"][-1] if series["points"] else None
    assert (newest and newest["value"]) == (profile and profile["value"])
    assert (newest or {}).get("uncertainties", []) == (profile or {}).get("uncertainties", [])
    return profile


@each_metric
@pytest.mark.parametrize("names", [("a", "z"), ("z", "a")])
@pytest.mark.parametrize("phone_first", [False, True])
async def test_fitbit_counts_at_a_tie_however_the_records_were_written(
    sessions, kind, metric, field, raw_value, value, names, phone_first
):
    band = measurement(kind, field, names[0], raw_value)
    phone = measurement(kind, field, names[1], raw_value * 2, source=PHONE)
    for record in (phone, band) if phone_first else (band, phone):
        await store(sessions, kind, record)
    assert (await shown(sessions, metric))["value"] == value
    # A new version with the same reading moves the row; the answer stays.
    for record in (band, phone, band):
        await store(sessions, kind, {**record, "note": f"rewritten {record['name']}"})
        item = await shown(sessions, metric)
        assert item["value"] == value and "uncertainties" not in item
        if sessions.kw["bind"].dialect.name == "postgresql":
            async with sessions.begin() as session:
                for path in ("indexscan", "bitmapscan"):
                    await session.execute(text(f"SET LOCAL enable_{path} = off"))
                data = await dashboard_data(
                    session, query=DashboardQuery(DAY, 1, "UTC"), settings=settings()
                )
                assert data["profile"][metric]["value"] == value


@each_metric
async def test_the_configured_order_decides(sessions, kind, metric, field, raw_value, value):
    await store(
        sessions,
        kind,
        measurement(kind, field, "band", raw_value),
        measurement(kind, field, "phone", raw_value * 2, source=PHONE),
        measurement(kind, field, "connect", raw_value * 3, source=CONNECT),
        measurement(kind, field, "unknown", raw_value * 4, source=UNKNOWN),
    )
    for order, factor in (
        ("FITBIT,GARMIN,HEALTH_KIT", 1),
        ("HEALTH_KIT,FITBIT", 2),
        ("HEALTH_CONNECT,HEALTH_KIT,FITBIT", 3),
        ("GARMIN", 4),  # none is listed: an unknown platform comes before the others' names
    ):
        item = await shown(sessions, metric, source_precedence_health=order)
        assert item["value"] == value * factor, order


@each_metric
async def test_two_devices_of_one_platform_have_a_fixed_choice(
    sessions, kind, metric, field, raw_value, value
):
    """The record name that sorts last, as weight has always chosen."""
    day = DAY
    for first, second in ((PHONE, WATCH), (WATCH, PHONE)):
        for reverse in (False, True):
            when = T0 + (day - DAY)
            records = [
                measurement(kind, field, f"a{day}", raw_value * 2, when, first),
                measurement(kind, field, f"b{day}", raw_value, when, second),
            ]
            for record in records[:: -1 if reverse else 1]:
                await store(sessions, kind, record)
            assert (await shown(sessions, metric, day))["value"] == value
            await store(sessions, kind, {**records[0], "note": "rewritten"})
            assert (await shown(sessions, metric, day))["value"] == value
            day -= timedelta(days=1)


@each_metric
async def test_a_conflict_is_within_the_counted_source_only(
    sessions, kind, metric, field, raw_value, value
):
    await store(
        sessions,
        kind,
        measurement(kind, field, "a", raw_value),
        measurement(kind, field, "y", raw_value * 2, source=PHONE),
        measurement(kind, field, "z", raw_value * 3, source=PHONE),
    )
    item = await shown(sessions, metric)
    assert item["value"] == value and "uncertainties" not in item
    await store(sessions, kind, measurement(kind, field, "b", raw_value * 4))
    item = await shown(sessions, metric)
    assert item["value"] is None and item["uncertainties"] == ["conflicting_values"]


@each_metric
@pytest.mark.parametrize("rejected", ["broken", -1])
async def test_a_rejected_reading_leaves_the_next_source_available(
    sessions, kind, metric, field, raw_value, value, rejected
):
    await store(sessions, kind, measurement(kind, field, "z", rejected))
    await store(sessions, kind, measurement(kind, field, "a", raw_value, source=PHONE))
    assert (await shown(sessions, metric))["value"] == value


@each_metric
@pytest.mark.parametrize("page", [1, 2, 3, 100])
async def test_pages_of_any_size_give_the_same_profile(
    sessions, monkeypatch, kind, metric, field, raw_value, value, page
):
    """An instant cut by a page, invalid rows filling pages, and the end of the archive."""
    monkeypatch.setattr(rows_by_instant, "FIRST_PAGE", page)
    monkeypatch.setattr(rows_by_instant, "PAGE_GROWTH", 2)
    old = T0 - timedelta(days=2)
    await store(sessions, kind, measurement(kind, field, "old", raw_value * 2, old))
    ties = [measurement(kind, field, f"p{i}", raw_value * 3, source=PHONE) for i in range(3)]
    band = [measurement(kind, field, f"b{i}", raw_value) for i in range(3)]
    await store(sessions, kind, *ties, *band)
    rejected = [
        measurement(kind, field, f"r{i}", "broken", T0 + timedelta(hours=1)) for i in range(5)
    ]
    await store(sessions, kind, *rejected)
    item = await shown_at(sessions, metric, T0 + timedelta(minutes=1))
    assert (item["value"], item["measured_at"]) == (value, T0)
    if kind == "weight":  # a rejected weight makes no group; the scan goes on behind it
        assert await shown_at(sessions, metric, T0 + timedelta(days=1)) == item
    item = await shown_at(sessions, metric, T0)
    assert (item["value"], item["measured_at"]) == (value * 2, old)
    assert await shown_at(sessions, metric, old) is None


@each_metric
async def test_an_answer_is_what_one_statement_saw(
    sessions, monkeypatch, kind, metric, field, raw_value, value
):
    """Each statement sees its own moment. Going on where the page before ended would miss the
    corrected record, and for weight show the one of a month ago."""
    monkeypatch.setattr(rows_by_instant, "FIRST_PAGE", 4)
    older, moved = T0 - timedelta(days=30), T0 + timedelta(hours=5)
    # Weight reads on behind rejected corrections, the others behind a tie that fills the page.
    ties = [measurement(kind, field, f"n{i}", raw_value * 3, T0, PHONE) for i in range(4)]
    await store(sessions, kind, *ties)
    if kind == "weight":
        await store(
            sessions,
            kind,
            *(measurement(kind, field, f"n{i}", "broken", T0, PHONE) for i in range(4)),
        )
    await store(
        sessions,
        kind,
        measurement(kind, field, "current", raw_value, T0 - timedelta(days=1)),
        measurement(kind, field, "older", raw_value * 2, older),
    )
    real, reads = AsyncSession.stream, []

    async def stream(self, statement, *args, **options):
        reads.append(statement)
        if len(reads) == 2:  # the synchronization corrects the time of the current value
            await store(sessions, kind, measurement(kind, field, "current", raw_value, moved))
        return await real(self, statement, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "stream", stream)
        item = await latest_of(sessions, kind, T0 + timedelta(days=1))
    assert len(reads) == 2
    assert (item.value, item.measured_at) == (value, moved)


async def latest_of(sessions, kind, stop: datetime):
    """One source's own read, which the profile takes: no other source's statements."""
    index = {"weight": 0, "height": 1, "body-fat": 2}[kind]
    async with sessions() as session:
        return await body_readers(DashboardSources(), BodyScope())[index].latest(session, stop)


async def shown_at(sessions, metric, stop: datetime):
    async with sessions() as session:
        return (await dashboard_profile(session, stop, DashboardSources())).get(metric)


@each_metric
async def test_the_profile_reads_one_bounded_page_of_a_long_history(
    sessions, kind, metric, field, raw_value, value
):
    hours = 3 * rows_by_instant.FIRST_PAGE
    await store(
        sessions,
        kind,
        *(
            measurement(kind, field, f"n{i:04}", raw_value + i, T0 - timedelta(hours=i), BAND)
            for i in range(hours)
        ),
    )
    statements = []

    def trace(conn, cursor, statement, parameters, context, many):
        if "raw_json" in statement and kind in str(parameters):
            statements.append(statement)

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", trace)
    try:
        item = await shown_at(sessions, metric, T0 + timedelta(days=1))
    finally:
        event.remove(engine, "before_cursor_execute", trace)
    assert item["value"] == value
    [statement] = statements
    assert "LIMIT" in statement
