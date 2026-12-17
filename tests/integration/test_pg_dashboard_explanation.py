"""PostgreSQL snapshot consistency and bounded board metadata reads."""

import json
import logging
from datetime import timedelta
from time import perf_counter

import pytest
from derived_records import T0, sleep, steps, store
from sqlalchemy import event, text
from test_dashboard_explanation import BOARD, END, board, board_client, explanation

from app.services.archive import SleepChoice, record_choice
from app.services.dashboard_views import dashboard as composition
from app.services.dashboard_views import explanation_capture

pytestmark = pytest.mark.integration


@pytest.mark.timeout(300)
async def test_snapshot_racing_correction_and_choice(pg_sessions, monkeypatch):
    await store(pg_sessions, "steps", steps(count=41))
    await store(pg_sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=4)))
    collect = composition.collect_days
    changed = False

    async def racing_read(*args, **kwargs):
        nonlocal changed
        result = await collect(*args, **kwargs)
        if not changed:
            changed = True
            await store(pg_sessions, "steps", steps(count=82))
            async with pg_sessions.begin() as writer:
                await record_choice(
                    writer,
                    choice=SleepChoice(
                        "GOOGLE", "FITBIT", "google/sleep/1", T0, T0 + timedelta(hours=4), "auto"
                    ),
                )
        return result

    monkeypatch.setattr(composition, "collect_days", racing_read)
    async with board_client(pg_sessions) as client:
        old = await board(client)
        fresh = await board(client)
        before = (await explanation(client, old)).json()
        after = (await explanation(client, fresh)).json()
        assert before["displayed"]["value"] == 41 and before["history"] == []
        assert after["displayed"]["value"] == 82 and after["history"][0]["kind"] == "correction"
        old_sleep = (await explanation(client, old, "sleep_seconds")).json()
        new_sleep = (await explanation(client, fresh, "sleep_seconds")).json()
        assert old_sleep["history"] == []
        assert new_sleep["history"][0]["kind"] == "sleep_auto"


async def _explain_rows(sessions, captured):
    async with sessions() as session:
        connection = await session.connection()
        raw = await connection.get_raw_connection()
        counts = []
        for sql, params in captured:
            result = await raw.driver_connection.fetchval(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}",
                *params,
            )
            plan = json.loads(result) if isinstance(result, str) else result
            counts.append(plan[0]["Plan"]["Actual Rows"])
        return counts


@pytest.mark.timeout(300)
async def test_batched_metadata_and_statement_timeout(pg_sessions, monkeypatch, caplog):
    for offset in range(31):
        await store(pg_sessions, "steps", steps(f"day-{offset}", 41, T0 - timedelta(days=offset)))
    sql = []
    metadata = []

    def statements(conn, cursor, statement, params, context, many):
        sql.append(statement)
        if "/* dashboard_explanation_metadata */" in statement:
            metadata.append((statement, params))

    def configure(app):
        app.state.settings.api_read_statement_timeout_seconds = 1

    engine = pg_sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", statements)
    try:
        async with board_client(pg_sessions, configure=configure) as client:
            for days in (1, 7, 31):
                for run in ("cold", "warm"):
                    sql.clear()
                    metadata.clear()
                    started = perf_counter()
                    plain = await client.get(BOARD, params=END | {"days": days})
                    base_ms = 1000 * (perf_counter() - started)
                    base = sum(s.lstrip().startswith(("SELECT", "WITH")) for s in sql)
                    sql.clear()
                    started = perf_counter()
                    opted = await board(client, days=days)
                    opt_ms = 1000 * (perf_counter() - started)
                    assert plain.content == opted.content
                    extra = sum(s.lstrip().startswith(("SELECT", "WITH")) for s in sql) - base
                    assert 0 < extra <= 8
                    expected = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                    assert expected in sql
                    controls = [stmt for stmt in sql if stmt.startswith("SET ")]
                    sql.clear()
                    assert (await explanation(client, opted)).status_code == 200
                    assert sql == []
                    projected = await _explain_rows(pg_sessions, metadata.copy())
                    assert all(0 <= rows <= 50_001 for rows in projected)
                    print(
                        f"{run} {days} days: {base}+{extra} SELECTs "
                        f"{base_ms:.1f}/{opt_ms:.1f} ms, projected rows {projected}; {controls}"
                    )

            async def delay(session, *args):
                assert await session.scalar(text("SHOW statement_timeout")) == "1s"
                await session.execute(text("SELECT pg_sleep(2)"))

            monkeypatch.setattr(explanation_capture, "cache_scopes", delay)
            # Building the migrated template runs fileConfig(), which disables existing loggers,
            # and the bare test app configures no level: enable the timeout event explicitly.
            monkeypatch.setattr(logging.getLogger("app.db.request_sessions"), "disabled", False)
            caplog.set_level(logging.INFO, logger="app.db.request_sessions")
            timeout = await client.get(BOARD, params=END, headers={"X-HealthOS-Explain": "1"})
            assert timeout.status_code == 504
            assert timeout.json() == {"detail": "Database read timed out. Please try again."}
            assert timeout.headers["cache-control"] == "private, no-store"
            assert "x-healthos-board" not in timeout.headers
            events = [r for r in caplog.records if getattr(r, "event", None) == "API_READ_TIMEOUT"]
            assert [r.statement_timeout_seconds for r in events] == [1]
            assert [r.getMessage() for r in events] == ["API_READ_TIMEOUT"]
            plain = await client.get(BOARD, params=END)
            assert plain.status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", statements)
