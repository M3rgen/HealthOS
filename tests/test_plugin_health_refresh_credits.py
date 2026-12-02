"""Exercise credit ownership during a real worker's nested metric refresh."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from support.metric_runtime import METRIC, WINDOW, history, make_host, record_measurement
from support.plugin_dispatch_project import project
from test_plugin_health_composition import http
from test_plugin_worker_readers import OTHER_READER, OWNER, SCOPED_WORKER, publish_scoped_worker
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.db import plugin_connection_credits
from app.db.plugin_connection_credits import ConnectionCredits
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker

VALUE = 7.015625
ROUTE = f"""
async def refresh(call):
    window = CivilWindow({WINDOW.first!r}, {WINDOW.until!r}, "UTC")
    await call.metrics.refresh({METRIC!r}, window=window)
    return {{"ok": True}}

def setup(ctx):
    ctx.routes.add("POST", "/refresh", refresh)
"""
DELAY = "    await asyncio.sleep(0.32)\n"
TRANSACTION = """    async with call.db.transaction() as tx:
        result = await tx.execute({query!r}, {{}})
        assert result.scalar_one() == {expected!r}
"""


async def load_route(host, worker, path):
    path.mkdir()
    source = (
        SCOPED_WORKER.replace("def setup(ctx):", ROUTE)
        .replace("OWNER_LITERAL", repr(OWNER))
        .replace("READ_LITERAL", repr("resting_bpm"))
        .replace("OFFER_LITERAL", repr("steps"))
    )
    await worker.load(
        project(path, source, extensions=("routes", "frontend", "sources", "metrics"))
    )
    loaded = worker.loaded
    host.contexts.builder(replace(loaded.record, receiver_owner="a7" * 32), {})
    host.registry.publish(loaded.registrations)


def reader_source(mode, postgres):
    start = "async def daily(call, window):\n"
    delayed = mode.startswith("delayed")
    code = DELAY if delayed else ""
    if mode.endswith("sql"):
        query, expected = (
            ("SELECT current_setting('transaction_read_only')", "on")
            if postgres
            else ("SELECT 1", 1)
        )
        code += TRANSACTION.format(query=query, expected=expected)
    source = SCOPED_WORKER.replace(start, start + code)
    return "import asyncio\n" + source if delayed else source


async def check_nested_refresh(sessions, tmp_path, worker, monkeypatch, case):
    limit, mode, ready_sql = case
    host = make_host(sessions, tmp_path)
    peer = PluginWorker(tmp_path / "reader-worker")
    pool = sessions.kw["bind"].pool
    postgres = sessions.kw["bind"].dialect.name == "postgresql"
    baseline = pool.checkedout() if postgres else None
    credits = ConnectionCredits(pool_size=limit * 3)
    monkeypatch.setitem(plugin_connection_credits._pool_credits, pool, credits)
    try:
        await load_route(host, worker, tmp_path / "caller-project")
        reader = await publish_scoped_worker(
            host,
            peer,
            tmp_path / "reader-project",
            OTHER_READER,
            reads="steps",
            offers="resting_bpm",
            source=reader_source(mode, postgres),
        )
        if ready_sql:

            async def ready(owner):
                async with sessions() as session:
                    assert await session.scalar(text("SELECT 1")) == 1
                return host.registry.snapshot().get(owner)

            host.runtime.ready = ready
        await record_measurement(sessions, VALUE, key="synthetic-refresh-credit-row")
        save = host.contexts.metrics.save
        publication_credits = []

        async def observe_save(prepared):
            publication_credits.append(credits._slots._value)
            await save(prepared)

        monkeypatch.setattr(host.contexts.metrics, "save", observe_save)
        request = reader.process.request
        free = []

        async def observe(*args, **kwargs):
            free.append(credits._slots._value)
            if postgres:
                assert pool.checkedout() == baseline
            return await request(*args, **kwargs)

        dispatched = AsyncMock(side_effect=observe)
        monkeypatch.setattr(reader.process, "request", dispatched)

        async with http(host) as api:
            reply = await api.post(f"/api/plugins/{OWNER}/refresh")
        assert credits._slots._value == limit and host.runtime.in_use == 0
        assert reply.status_code == 200, reply.text
        assert reply.json() == {"ok": True}
        assert free == [limit]
        assert publication_credits == [limit - 1]
        dispatched.assert_awaited_once()
        assert worker.loaded.process.returncode is None and reader.process.returncode is None
        [saved] = (await history(host, owner=OWNER, window=WINDOW)).items
        assert saved.value == VALUE and saved.provenance == "host_read"
        assert saved.evidence.count == 1
        [member] = saved.inputs.members
        assert member.metric == "resting_bpm"
        if postgres:
            assert pool.checkedout() == baseline
            async with sessions.begin() as session:
                assert await session.scalar(text("SHOW transaction_read_only")) == "off"
    finally:
        await peer.close()


@pytest.mark.parametrize(
    "case",
    [
        pytest.param((1, "sql", False), id="one-credit-sql"),
        pytest.param((1, "sql", True), id="one-credit-sql-with-ready-query"),
        pytest.param((2, "sql", False), id="two-credits-sql"),
        pytest.param((1, "no-db", False), id="one-credit-no-sql"),
        pytest.param((1, "delayed-no-db", False), id="reader-waits-past-checkout"),
    ],
)
async def test_post_refresh_releases_pool_credit_during_reader(
    sessions, tmp_path, worker, monkeypatch, case
):
    await check_nested_refresh(sessions, tmp_path, worker, monkeypatch, case)
