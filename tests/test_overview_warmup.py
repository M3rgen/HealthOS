"""The Overview warm-up: the browser's reads, nothing written, one at a time (synthetic data)."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from derived_records import T0, sleep, steps, store
from pydantic import ValidationError
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError
from support.clock import freeze_app_clock

from app import main
from app.core.config import Settings
from app.db.base import Base
from app.db.dialect import database as adapter
from app.db.request_sessions import read_limit
from app.services.dashboard_views import overview_warmup as warmup_module
from app.services.dashboard_views.overview_warmup import (
    STATEMENT_SECONDS,
    OverviewWarmup,
    display_zone,
    overview_warmup,
)
from app.services.operations import settings as display_settings
from app.services.operations.settings import DisplayPreferencesBody
from app.services.synchronization.scheduler import JOB_DEFAULTS, add_overview_warmup
from app.services.synchronization.scheduler_shutdown import AppScheduler

NOW = T0 + timedelta(hours=20)  # 2026-09-29 20:00 UTC; already 30 September in Asia/Tokyo
WARM_CONTROL = f"SET LOCAL statement_timeout = {STATEMENT_SECONDS * 1000}"


def warm_settings(**values) -> Settings:
    return Settings(_env_file=None, overview_warm_interval_minutes=10, **values)


async def save_zone(sessions, zone: str) -> None:
    body = DisplayPreferencesBody(schema_version=1, preferences={"timezone": zone})
    async with sessions.begin() as session:
        await display_settings.put_display(session, body)


@pytest.fixture
def recorded(monkeypatch):
    """The read functions the warm-up calls, with their arguments; nothing is read."""
    calls = []

    async def dashboard(session, *, query, settings):
        calls.append(("dashboard", query.end_date, query.days, query.timezone, settings))

    async def history(session, metric, page, timezone, today, *, reading):
        calls.append((f"history-{metric}", today, page, timezone, reading.settings))

    monkeypatch.setattr(warmup_module, "dashboard_data", dashboard)
    monkeypatch.setattr(warmup_module, "history_data", history)
    return calls


@pytest.mark.parametrize(
    "preferences,zone",
    [
        ({"timezone": "Asia/Tokyo"}, "Asia/Tokyo"),
        ({"timezone": "auto"}, "UTC"),
        ({"timezone": "Mars/Olympus_Mons"}, "UTC"),
        ({"motion": False}, "UTC"),
        ({}, "UTC"),
    ],
)
def test_display_zone_is_the_saved_zone_or_utc(preferences, zone):
    display = {"schema_version": 1, "preferences": preferences, "updated_at": None}
    assert display_zone(display) == zone


async def test_warmup_reads_what_the_overview_asks_first(sessions, monkeypatch, recorded):
    freeze_app_clock(monkeypatch, NOW)
    await save_zone(sessions, "Asia/Tokyo")
    settings = warm_settings()
    seconds = await OverviewWarmup(sessions, settings).run()
    assert isinstance(seconds, float)
    # The browser's "today" is the zone's: 30 September in Tokyo while UTC is still on the 29th.
    today = date(2026, 9, 30)
    assert recorded == [
        ("dashboard", today, 7, "Asia/Tokyo", settings),  # cards, charts, weekly table
        ("dashboard", today, 30, "Asia/Tokyo", settings),  # history panel: this month to date
        ("history-steps", today, 1, "Asia/Tokyo", settings),
        ("history-sleep", today, 1, "Asia/Tokyo", settings),
        ("history-heart", today, 1, "Asia/Tokyo", settings),
    ]


async def test_an_unusable_saved_zone_warms_in_utc(sessions, monkeypatch, recorded):
    freeze_app_clock(monkeypatch, NOW)
    await save_zone(sessions, "Mars/Olympus_Mons")  # valid shape, unknown to the zone database
    await OverviewWarmup(sessions, warm_settings()).run()
    assert {call[3] for call in recorded} == {"UTC"}
    assert {call[1] for call in recorded} == {date(2026, 9, 29)}


async def test_warmup_writes_nothing(sessions, monkeypatch):
    freeze_app_clock(monkeypatch, NOW)
    await store(sessions, "steps", steps("a", 800, T0 + timedelta(hours=8)))
    await store(sessions, "steps", steps("b", 300, T0 - timedelta(days=3, hours=-9)))
    await store(sessions, "sleep", sleep("night", T0 - timedelta(hours=7), T0 - timedelta(hours=1)))
    await save_zone(sessions, "Europe/Brussels")

    async def counts():
        async with sessions() as session:
            return {
                table.name: await session.scalar(select(func.count()).select_from(table))
                for table in Base.metadata.sorted_tables
            }

    before = await counts()
    statements = []
    engine = sessions.kw["bind"].sync_engine

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().split(None, 1)[0].upper())

    event.listen(engine, "before_cursor_execute", record)
    try:
        seconds = await OverviewWarmup(sessions, warm_settings()).run()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert seconds is not None
    assert statements, "the real reads ran"
    assert not {"INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "ALTER", "DROP"} & set(statements)
    assert await counts() == before


@pytest.fixture
def controls(sessions, monkeypatch):
    """Transaction controls sent through the dialect (SQLite would otherwise ignore them)."""
    implementation = adapter(sessions)
    statements = []

    async def record(session, statement, parameters=None):
        statements.append(str(statement))

    monkeypatch.setattr(implementation, "control", record)
    return statements


async def test_every_read_has_the_warmups_own_limit_not_the_apis(sessions, monkeypatch, controls):
    freeze_app_clock(monkeypatch, NOW)
    opened = []
    factory = sessions

    def counting():
        opened.append(1)
        return factory()

    counting.begin = factory.begin
    token = read_limit.set(60)  # even if a request's limit leaked into the job's context
    try:
        seconds = await OverviewWarmup(
            counting, warm_settings(api_read_statement_timeout_seconds=60)
        ).run()
    finally:
        read_limit.reset(token)
    assert seconds is not None
    # The saved-zone read and the five Overview reads: six sessions, every transaction limited
    # by the warm-up's own ceiling, which lets a cold statement outlast the API's 60 s.
    assert len(opened) == 6
    limits = [statement for statement in controls if "statement_timeout" in statement]
    assert len(limits) >= 6
    assert set(limits) == {WARM_CONTROL}
    assert STATEMENT_SECONDS > 60


@pytest.mark.parametrize("code", ["57014", None])
async def test_a_failed_read_is_logged_without_values_and_the_others_still_run(
    sessions, monkeypatch, recorded, caplog, code
):
    freeze_app_clock(monkeypatch, NOW)
    original = warmup_module.history_data

    async def history(session, metric, page, timezone, today, *, reading):
        if metric == "sleep":
            await session.execute(text("SELECT 1"))
            raise DBAPIError("private query", {"value": "private"}, SimpleNamespace(sqlstate=code))
        await original(session, metric, page, timezone, today, reading=reading)

    monkeypatch.setattr(warmup_module, "history_data", history)
    seconds = await OverviewWarmup(sessions, warm_settings()).run()
    assert seconds is not None
    assert [call[0] for call in recorded][-2:] == ["history-steps", "history-heart"]
    failed = [r for r in caplog.records if getattr(r, "event", None) == "OVERVIEW_WARM_FAILED"]
    assert [r.read for r in failed] == ["history-sleep"]
    # A cancelled statement is the warm-up's own timeout, never logged as an API one.
    expected = "ReadTimedOut" if code else "DBAPIError"
    assert failed[0].error_chain.startswith(expected)
    events = [getattr(r, "event", None) for r in caplog.records]
    assert "API_READ_TIMEOUT" not in events
    (warmed,) = [r for r in caplog.records if getattr(r, "event", None) == "OVERVIEW_WARMED"]
    assert warmed.failed == 1
    assert "private" not in caplog.text


async def test_an_unreadable_display_setting_stops_the_run(sessions, monkeypatch, recorded, caplog):
    monkeypatch.setattr(
        display_settings, "get_display", AsyncMock(side_effect=OSError("private outage"))
    )
    assert await OverviewWarmup(sessions, warm_settings()).run() is None
    assert recorded == []
    failed = [r for r in caplog.records if getattr(r, "event", None) == "OVERVIEW_WARM_FAILED"]
    assert [r.read for r in failed] == ["display"]
    assert "private" not in caplog.text


async def test_two_warmups_never_run_at_once(sessions, monkeypatch, caplog):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(session, *, query, settings):
        started.set()
        await release.wait()

    monkeypatch.setattr(warmup_module, "dashboard_data", slow)
    monkeypatch.setattr(warmup_module, "history_data", AsyncMock())
    warmup = OverviewWarmup(sessions, warm_settings())
    first = asyncio.create_task(warmup.run())
    await started.wait()
    assert await warmup.run() is None  # the scheduled run finds the start-up run still reading
    assert "OVERVIEW_WARM_SKIPPED" in [getattr(r, "event", None) for r in caplog.records]
    release.set()
    assert isinstance(await first, float)
    assert warmup.running is False
    assert isinstance(await warmup.run(), float), "the next run after it goes ahead"


def test_setting_default_range_and_switches(sessions):
    assert Settings.model_fields["overview_warm_interval_minutes"].default == 10
    for minutes in (-1, 1441, "often"):
        with pytest.raises(ValidationError) as caught:
            Settings(_env_file=None, overview_warm_interval_minutes=minutes)
        assert "input_value" not in str(caught.value)
    assert overview_warmup(sessions, warm_settings(app_env="development")) is not None
    assert overview_warmup(sessions, warm_settings(app_env="test")) is None
    off = Settings(_env_file=None, overview_warm_interval_minutes=0)
    assert overview_warmup(sessions, off) is None


def test_scheduler_repeats_the_warmup_on_its_interval():
    class Warmup:
        async def run(self):
            return None

    warm = Warmup()
    scheduler = AppScheduler(timezone="UTC")
    add_overview_warmup(scheduler, Settings(_env_file=None, overview_warm_interval_minutes=7), warm)
    job = scheduler.get_job("overview-warm")
    assert job.func == warm.run
    assert "0:07:00" in str(job.trigger)
    assert job.max_instances == JOB_DEFAULTS["max_instances"]
    assert job.coalesce is True
    assert job.misfire_grace_time == JOB_DEFAULTS["misfire_grace_time"]
    for settings, overview in (
        (Settings(_env_file=None, overview_warm_interval_minutes=0), warm),
        (Settings(_env_file=None, overview_warm_interval_minutes=7), None),
    ):
        scheduler = AppScheduler(timezone="UTC")
        add_overview_warmup(scheduler, settings, overview)
        assert scheduler.get_job("overview-warm") is None


PRODUCTION = {
    "app_env": "production",
    "healthos_sources": "none",
    "healthos_allow_superuser_until": date.today() + timedelta(days=1),
    "database_url": "postgresql+asyncpg://health:synthetic-db-Q3v8Lr2Xk9Tw5Zp7Nm4Hc6Jd@postgres:5432/health",
    "app_ui_token": "synthetic-ui-token-0123456789abcdef",
}


@pytest.mark.parametrize("minutes", [10, 0])
async def test_production_startup_warms_once_and_schedules_the_rest(sessions, monkeypatch, minutes):
    settings = Settings(_env_file=None, overview_warm_interval_minutes=minutes, **PRODUCTION)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    run = AsyncMock(return_value=1.0)
    monkeypatch.setattr(OverviewWarmup, "run", run)
    application = main.create_app()
    runtime = application.state.runtime
    async with application.router.lifespan_context(application):
        for _ in range(5):
            await asyncio.sleep(0)
        job = runtime.scheduler.get_job("overview-warm")
        if minutes:
            assert "0:10:00" in str(job.trigger)
            assert job.next_run_time > datetime.now(UTC) + timedelta(minutes=9)
        else:
            assert job is None
    # The start-up warm-up is not awaited: it was spawned, the application was ready meanwhile.
    assert run.await_count == (1 if minutes else 0)
