"""Verify reader SQL ownership and cleanup through the published real-worker path."""

import asyncio
import os
import signal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, func, select, text
from support.metric_runtime import REFERENCE, history, make_host, record_measurement
from test_dashboard_worker_readers import OWNER, SOURCE, WINDOW, call, load
from test_plugin_worker_readers import (
    OTHER_READER,
    SCOPED_WORKER,
    compute_scope,
    publish_scoped_worker,
    published_reader_origin,
)
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core.plugin_wire import WorkerCode
from app.models.plugin_metric_history import PluginMetricResult
from app.plugin_context import Database
from app.services.dashboard_views.active_readers import ActiveReaderHost
from app.services.synchronization.plugin_runtime import PluginRuntime
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker

pytestmark = pytest.mark.integration

SQL_READ = """
async def daily(call, window):
    async with call.db.transaction() as transaction:
        value = await transaction.execute(
            "SELECT current_setting('transaction_read_only')", {}
        )
        assert value.scalar_one() == "on"
    return [DailyRead({window.start.date(): {"steps": DailyValue(314159, OWNER, PROVIDER)}})]
"""

SQL_WAIT = """
async def daily(call, window):
    async with call.db.transaction() as transaction:
        await transaction.execute("SELECT pg_advisory_xact_lock(:fixture)", {"fixture": 478159})
    return []
"""


def source(daily):
    return SOURCE.replace("async def daily(", "async def sample_daily(").replace(
        "def setup(ctx):", daily + "\n\ndef setup(ctx):"
    )


def host(worker, pg_sessions):
    registry = worker.registry
    registry.publish(worker.loaded.registrations)
    runtime = PluginRuntime(registry.snapshot)

    def make_call(owner):
        return call(owner, db=Database(pg_sessions, owner, readonly=True))

    return ActiveReaderHost(runtime, make_call)


async def test_worker_read_sees_readonly_transaction_and_releases_pool(
    pg_sessions, worker, tmp_path
):
    await load(worker, tmp_path / "fixture", source(SQL_READ))
    reader = host(worker, pg_sessions)
    reader.runtime.capacity = 1
    pool = pg_sessions.kw["bind"].sync_engine.pool
    before = pool.checkedout()
    plugins = await reader.snapshot().plugins.prefetch(("daily", WINDOW), ("heart_rate", WINDOW))
    assert (await plugins.daily(WINDOW))[0].days[WINDOW.start.date()]["steps"].value == 314159
    assert (await plugins.heart(WINDOW))[0].summary_source == OWNER
    assert reader.runtime.in_use == 0 and pool.checkedout() == before


async def test_dead_worker_cancels_postgres_reader_without_a_partial_publication(
    pg_sessions, worker, tmp_path
):
    await load(worker, tmp_path / "fixture", source(SQL_WAIT))
    reader = host(worker, pg_sessions)
    engine = pg_sessions.kw["bind"].sync_engine
    waiting = asyncio.Event()

    def request_sent(conn, cursor, statement, params, ctx, many):
        if "pg_advisory_xact_lock" in statement:
            waiting.set()

    async with pg_sessions.begin() as blocker:
        await blocker.execute(text("SELECT pg_advisory_xact_lock(478159)"))
        before = engine.pool.checkedout()
        event.listen(engine, "before_cursor_execute", request_sent)
        try:
            snapshot = reader.snapshot()
            read = asyncio.create_task(snapshot.plugins.daily(WINDOW))
            try:
                await asyncio.wait_for(waiting.wait(), 3)
                os.kill(worker.loaded.process.pid, signal.SIGKILL)
                assert await read == []
            finally:
                if not read.done():
                    read.cancel()
                    await asyncio.gather(read, return_exceptions=True)
        finally:
            event.remove(engine, "before_cursor_execute", request_sent)
        assert engine.pool.checkedout() == before
    assert await worker.loaded.wait_closed() == WorkerCode.CRASHED
    assert reader.runtime.in_use == 0
    async with pg_sessions() as session:
        assert await session.scalar(text("SELECT pg_try_advisory_xact_lock(478159)"))
        assert await session.scalar(select(func.count()).select_from(PluginMetricResult)) == 0


@pytest.mark.parametrize("winner", ["core", "plugin"])
async def test_health_metric_leaves_pool_free_before_reader_ipc(
    pg_sessions, worker, tmp_path, monkeypatch, winner
):
    host = make_host(pg_sessions, tmp_path)
    other = PluginWorker(tmp_path / "second-worker")
    try:
        await publish_scoped_worker(
            host, worker, tmp_path / "first-project", OWNER, reads="resting_bpm", offers="steps"
        )
        source = SCOPED_WORKER.replace("from datetime", "import asyncio\nfrom datetime").replace(
            '    assert not hasattr(call, "health")',
            """    await asyncio.sleep(0.32)
    async with call.db.transaction() as tx:
        readonly = await tx.execute("SELECT current_setting('transaction_read_only')", {})
        assert readonly.scalar_one() == "on"
    assert not hasattr(call, "health")""",
        )
        reader = await publish_scoped_worker(
            host,
            other,
            tmp_path / "second-project",
            OTHER_READER,
            reads="steps",
            offers="resting_bpm",
            source=source,
        )
        if winner == "core":
            await record_measurement(pg_sessions)
        pool = pg_sessions.kw["bind"].sync_engine.pool
        baseline = pool.checkedout()
        request = reader.process.request

        async def checked_request(*args, **kwargs):
            assert pool.checkedout() == baseline
            return await request(*args, **kwargs)

        dispatched = AsyncMock(side_effect=checked_request)
        monkeypatch.setattr(reader.process, "request", dispatched)
        await compute_scope(host, OWNER)
        dispatched.assert_awaited_once()
        [result] = (await history(host, owner=OWNER)).items
        assert result.value == (REFERENCE if winner == "core" else 0.03125)
        assert result.evidence.count == 1
        if winner == "plugin":
            [member] = result.inputs.members
            assert member.selected.origin == published_reader_origin(reader)
            assert result.evidence.ids[0].startswith("reader.")
        assert host.runtime.in_use == 0 and pool.checkedout() == baseline
        async with pg_sessions.begin() as session:
            assert await session.scalar(text("SHOW transaction_read_only")) == "off"
    finally:
        await other.close()
