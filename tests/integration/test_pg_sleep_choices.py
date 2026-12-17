"""Append-only main sleep events and downgrade refusal on PostgreSQL."""

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from support.migration_chain import HEAD, PENDING_MISSES

from app.models.sleep_choices import CHOICE_TABLE
from app.services.archive.raw_history_verification import verify_guards

pytestmark = pytest.mark.integration

INSERT_CHOICE = text(
    f"INSERT INTO {CHOICE_TABLE} (provider, source, method, start_time, end_time, action) "
    "VALUES ('GOOGLE', 'FITBIT', 'google/sleep/estimate/1', "
    "'2026-09-29T00:30:00Z', '2026-09-29T04:30:00Z', 'main')"
)


async def test_sleep_choice_events_refuse_update_delete_truncate(pg_sessions):
    async with pg_sessions.begin() as session:
        await session.execute(INSERT_CHOICE)
    for statement in (
        f"UPDATE {CHOICE_TABLE} SET action = 'auto'",
        f"DELETE FROM {CHOICE_TABLE}",
        f"TRUNCATE {CHOICE_TABLE}",
    ):
        with pytest.raises(DBAPIError, match="keeps every record"):
            async with pg_sessions.begin() as session:
                await session.execute(text(statement))
    with pytest.raises(DBAPIError, match="keeps every record"):
        async with pg_sessions.begin() as session:
            await session.execute(text("SET LOCAL session_replication_role = replica"))
            await session.execute(text(f"DELETE FROM {CHOICE_TABLE}"))
    async with pg_sessions() as session:
        assert await session.scalar(text(f"SELECT action FROM {CHOICE_TABLE}")) == "main"


async def test_verify_reports_a_missing_sleep_choice_guard(pg_sessions) -> None:
    trigger = f"{CHOICE_TABLE}_append_only"
    async with pg_sessions() as session:
        assert await verify_guards(session) == []
    async with pg_sessions.begin() as session:
        await session.execute(text(f"DROP TRIGGER {trigger} ON {CHOICE_TABLE}"))
    async with pg_sessions() as session:
        assert await verify_guards(session) == [
            f"protective trigger missing: {CHOICE_TABLE}.{trigger}"
        ]


def test_downgrade_refuses_while_sleep_choices_exist(database_url, alembic_config):
    command.upgrade(alembic_config, "head")
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.begin() as connection:
            connection.execute(INSERT_CHOICE)
        with pytest.raises(RuntimeError, match=f"{CHOICE_TABLE} holds rows"):
            command.downgrade(alembic_config, PENDING_MISSES)
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
            assert connection.scalar(text(f"SELECT action FROM {CHOICE_TABLE}")) == "main"
    finally:
        engine.dispose()


async def test_selected_sleep_snapshot_keeps_an_in_flight_choice_and_expires_its_cursor(
    pg_sessions, monkeypatch
):
    from asyncio import Event, create_task
    from datetime import timedelta

    from derived_records import DAY, T0, sleep, steps, store
    from support.selection_oracle import KeyedOracle

    from app.core.config import Settings
    from app.services.archive import SleepChoice, record_choice
    from app.services.dashboard_views import selected_build
    from app.services.dashboard_views.sleep_sessions import session_key
    from app.services.interpretation import health_interpretation
    from app.services.umay.codex_health import read_health

    settings = Settings(_env_file=None, app_env="test")
    args = {
        "action": "sleep",
        "basis": "selected",
        "start_date": str(DAY),
        "end_date": str(DAY + timedelta(days=1)),
        "timezone": "UTC",
        "limit": 1,
    }
    nap_start = T0 + timedelta(hours=12)
    await store(
        pg_sessions,
        "sleep",
        sleep("night", T0, T0 + timedelta(hours=6)),
        sleep("nap", nap_start, nap_start + timedelta(hours=1)),
    )
    warm = await read_health(pg_sessions, args, settings=settings)
    entered, release = Event(), Event()
    load = health_interpretation.load_inputs
    choice_lookup = selected_build.latest_choice_events
    grouped_calls = []

    async def grouped(session, scopes):
        grouped_calls.append(len(scopes))
        return await choice_lookup(session, scopes)

    async def gated(*a, **kw):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await load(*a, **kw)

    monkeypatch.setattr(health_interpretation, "load_inputs", gated)
    monkeypatch.setattr(selected_build, "latest_choice_events", grouped)
    in_flight = create_task(read_health(pg_sessions, args, settings=settings))
    await entered.wait()
    try:
        async with pg_sessions.begin() as writer:
            await record_choice(
                writer,
                choice=SleepChoice(
                    "GOOGLE",
                    "FITBIT",
                    "google/sleep/estimate/1",
                    nap_start,
                    nap_start + timedelta(hours=1),
                    "main",
                ),
            )
    finally:
        release.set()
    assert await in_flight == warm
    assert grouped_calls == [1]
    stale = await read_health(
        pg_sessions, args | {"cursor": warm["next_cursor"]}, settings=settings
    )
    assert stale["code"] == "stale_cursor"
    current = await read_health(pg_sessions, args, settings=settings)
    nap_end = nap_start + timedelta(hours=1)
    local = session_key("GOOGLE", "FITBIT", "google/sleep/estimate/1", nap_start, nap_end)
    expected = KeyedOracle(settings).choice(local)
    (summary,) = current["summaries"]
    assert summary["main_by"] == "user" and summary["main_session_key"] == expected
    assert [
        (row["session_key"], row["role"]) for row in summary["sessions"] if row["role"] == "main"
    ] == [(expected, "main")]
    await store(pg_sessions, "steps", steps())
    following = await read_health(
        pg_sessions, args | {"cursor": current["next_cursor"]}, settings=settings
    )
    assert following["summary_offset"] == 1
