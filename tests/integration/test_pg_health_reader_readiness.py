"""Count physical PostgreSQL checkouts during foreign reader admission."""

import asyncio
from collections import Counter
from contextlib import AsyncExitStack, suppress

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.metric_runtime import WINDOW, make_host
from test_plugin_health_composition import http
from test_plugin_health_reader_surfaces import CONSUMER, load_consumer
from test_plugin_worker_readers import SCOPED_WORKER, publish_scoped_worker
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.db.plugin_connection_credits import CHECKOUT_SECONDS, connection_credits
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker

pytestmark = pytest.mark.integration
READERS = ("fixture.credit-first", "fixture.credit-second")
TWO_SLOTS = (
    SCOPED_WORKER
    + """
    ctx.readers.add("fixture-next-daily", daily=daily, daily_metrics=(OFFERS,),
                    source_code=OWNER, label={"tr": "Örnek", "en": "Fixture"})
"""
)


async def stop_blocker(task):
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


async def prepare_readers(host, stack, tmp_path, owners, monkeypatch, observe, *, source):
    for index, owner in enumerate(owners):
        peer = PluginWorker(tmp_path / f"reader-worker-{index}")
        stack.push_async_callback(peer.close)
        release = await publish_scoped_worker(
            host,
            peer,
            tmp_path / f"reader-project-{index}",
            owner,
            reads="steps",
            offers="resting_bpm",
            source=source,
        )
        request = release.process.request

        async def spy(*args, request=request, owner=owner, **kwargs):
            observe(owner)
            return await request(*args, **kwargs)

        monkeypatch.setattr(release.process, "request", spy)


@pytest.mark.checkout_limit
@pytest.mark.parametrize("case", ["two-readers", "checkout-timeout", "next-slot"])
async def test_health_reader_readiness_uses_pool_credit(
    database_url, migrated, tmp_path, worker, monkeypatch, case
):
    parallel = case == "two-readers"
    occupied = case == "checkout-timeout"
    owners = READERS if parallel else READERS[:1]
    engine = create_async_engine(database_url, pool_size=len(owners), max_overflow=0)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    pool = engine.pool
    credits = connection_credits(sessions)
    assert credits.limit == 1
    samples, dispatches = [], Counter()
    host = make_host(sessions, tmp_path)

    def observe(owner):
        dispatches[owner] += 1
        if not parallel:
            assert pool.checkedout() == 0 and credits._slots._value == 1

    async with AsyncExitStack() as stack:
        stack.push_async_callback(engine.dispose)
        await load_consumer(host, worker, tmp_path / "caller", WINDOW, "resting_bpm")
        await prepare_readers(
            host,
            stack,
            tmp_path,
            owners,
            monkeypatch,
            observe,
            source=TWO_SLOTS if case == "next-slot" else SCOPED_WORKER,
        )
        requested, started = asyncio.Event(), asyncio.Event()

        async def ready(owner):
            if owner in owners:
                if occupied:
                    requested.set()
                    await started.wait()
                async with sessions() as session:
                    assert await session.scalar(text("SELECT 29")) == 29
                    if parallel:
                        await asyncio.sleep(0.055)
                    samples.append((owner, pool.checkedout(), credits._slots._value))
            return host.registry.snapshot().get(owner)

        host.runtime.ready = ready
        host.readers.verify_release = ready

        async def occupy():
            await requested.wait()
            async with engine.connect():
                started.set()
                await asyncio.sleep(CHECKOUT_SECONDS * 1.6)

        if occupied:
            blocker = asyncio.create_task(occupy())
            stack.push_async_callback(stop_blocker, blocker)
        async with http(host) as api:
            reply = await api.get(f"/api/plugins/{CONSUMER}/sample")
        if occupied:
            assert started.is_set()
            await blocker
        assert credits._slots._value == 1 and pool.checkedout() == host.runtime.in_use == 0
        assert worker.loaded.process.returncode is None
        assert reply.status_code == 200, reply.text
        if occupied:
            assert reply.json() == {"error": "read_context_unavailable"}
            assert not samples and not dispatches
        else:
            assert reply.json() == {"bits": "3fa0000000000000"}
            expected = owners if parallel else owners * 2
            assert sorted(samples) == [(owner, 1, 0) for owner in expected]
            assert dispatches == Counter(expected)
