"""Check background dispatch against real PostgreSQL leases, cursors and pool credits."""

import asyncio
import os
import signal
from contextlib import AsyncExitStack
from dataclasses import replace
from functools import partial

import pytest
from asyncpg import InterfaceError
from asyncpg.transaction import Transaction as DriverTransaction
from sqlalchemy import event, select
from support.plugin_adoption import ADAPTER, META, RECORD
from support.plugin_dispatch_background import (
    JOB,
    METRIC,
    OWNER,
    SINCE,
    START,
    background,
    delivery,
    entered_at,
    job_row,
    marker_keys,
    recorded,
    seed_event,
    seed_replay,
)

from app.cli.plugin_development import PluginCommandError
from app.core.plugin_sdk_protocol import SdkError
from app.models.plugin_metric_history import PluginMetricResult
from app.models.plugins import PluginJobRun
from app.services.archive.plugin_adoption import adopt_legacy_archive, content_hash
from app.services.operations.plugin_process_watch import OutcomeUnknown, WorkerUnavailable
from app.services.operations.plugin_transaction_handles import connection_credits

pytestmark = pytest.mark.integration


@pytest.mark.checkout_limit
@pytest.mark.parametrize("mode", ["ok", "bad-count", "hold"])
async def test_worker_replay_keeps_one_credited_unit_across_pages(
    pg_sessions, tmp_path, monkeypatch, mode
):
    async with background(pg_sessions, tmp_path, mode=mode) as (host, worker, phase):
        await seed_replay(host, monkeypatch)
        credits = connection_credits(pg_sessions)
        pool = pg_sessions.kw["bind"].sync_engine.pool
        checkouts = []

        def checked_out(*args):
            checkouts.append(1)

        async def replay():
            return await host.operator.replay(OWNER, SINCE)

        event.listen(pool, "checkout", checked_out)
        try:
            end = asyncio.get_running_loop().time() + 10
            async with AsyncExitStack() as stack:
                for _ in range(credits.limit):
                    await stack.enter_async_context(credits.take(end))
                with pytest.raises(SdkError, match="^transaction_busy$"):
                    await replay()
                assert checkouts == []
            if mode == "ok":
                assert await replay() == {"records": 2, "rows": 2}
            elif mode == "bad-count":
                with pytest.raises(PluginCommandError, match="^invalid_replay_result$"):
                    await replay()
            else:
                with entered_at(phase) as wait:
                    task = asyncio.create_task(replay())
                    try:
                        await wait()
                        os.kill(worker.loaded.process.pid, signal.SIGKILL)
                        with pytest.raises(WorkerUnavailable, match="^worker_crashed$"):
                            await asyncio.wait_for(task, 8)
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
            assert checkouts == [1]
            assert pool.checkedout() == 0
        finally:
            event.remove(pool, "checkout", checked_out)
        assert await recorded(pg_sessions) == (
            [("first", {"derived": 701}), ("second", {"derived": 907})] if mode == "ok" else []
        )


@pytest.mark.parametrize("surface", ["job", "event", "scheduled"])
@pytest.mark.parametrize("interruption", ["death", "cancel"])
async def test_worker_interruption_marks_postgres_delivery_uncertain_once(
    pg_sessions, tmp_path, surface, interruption
):
    async with background(pg_sessions, tmp_path, mode="durable") as (host, worker, phase):
        jobs, events = host.contexts.jobs, host.contexts.events
        if surface == "job":
            key = await jobs.enqueue(OWNER, JOB, dedupe_key="pg-queued")
            action = partial(jobs.dispatch_one, OWNER, JOB)
            receipt = partial(job_row, host, key)
        elif surface == "event":
            notice = await seed_event(host)
            action = partial(events.dispatch_one, OWNER)
            receipt = partial(delivery, host, notice)
        else:
            action = partial(jobs.dispatch_one, OWNER, JOB)
        with entered_at(phase) as wait:
            if surface == "scheduled":
                published = host.runtime.snapshot()[OWNER]
                task = asyncio.create_task(jobs.run_scheduled(OWNER, JOB, published))
            else:
                task = asyncio.create_task(action())
            try:
                await wait()
                if surface == "scheduled":
                    async with pg_sessions() as session:
                        row = await session.scalar(select(PluginJobRun).filter_by(local_id=JOB))
                    assert row is not None and row.status == "running" and row.lease_owner
                    receipt = partial(job_row, host, row.id)
                    assert await action() == "busy"
                if interruption == "death":
                    os.kill(worker.loaded.process.pid, signal.SIGKILL)
                    assert await asyncio.wait_for(task, 8) == "outcome_unknown"
                else:
                    task.cancel("fixture cancellation")
                    with pytest.raises(asyncio.CancelledError, match="fixture cancellation"):
                        await asyncio.wait_for(task, 8)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        row = await receipt()
        assert row.status == "outcome_unknown" and row.lease_owner is None
        assert await action() == "idle"
        assert len(await marker_keys(host)) == 1
        assert pg_sessions.kw["bind"].pool.checkedout() == 0


async def test_worker_refresh_from_restricted_context_reuses_postgres_credit(pg_sessions, tmp_path):
    async with background(pg_sessions, tmp_path, mode="nested", capacity=1) as (host, _, _):
        async with host.runtime.admit(OWNER):
            await host.contexts.call(OWNER).metrics.refresh(METRIC)
        async with pg_sessions() as session:
            assert set(await session.scalars(select(PluginMetricResult.local_id))) == {
                "inner",
                METRIC,
            }
        assert pg_sessions.kw["bind"].pool.checkedout() == 0


async def test_worker_replay_preserves_records_when_outer_commit_ack_is_lost(
    pg_sessions, tmp_path, monkeypatch
):
    async with background(pg_sessions, tmp_path) as (host, _, _):
        await seed_replay(host, monkeypatch)
        commit = DriverTransaction.commit

        async def lose_ack(transaction):
            await commit(transaction)
            raise InterfaceError("synthetic commit acknowledgement loss")

        with monkeypatch.context() as patch:
            patch.setattr(DriverTransaction, "commit", lose_ack)
            with pytest.raises(OutcomeUnknown, match="^outcome_unknown$"):
                await host.operator.replay(OWNER, SINCE)
        assert await recorded(pg_sessions) == [
            ("first", {"derived": 701}),
            ("second", {"derived": 907}),
        ]
        assert pg_sessions.kw["bind"].pool.checkedout() == 0


async def test_worker_cli_replays_large_verified_legacy_envelope(
    pg_sessions, tmp_path, monkeypatch
):
    async with background(pg_sessions, tmp_path) as (host, _, _):
        archive = host.contexts.archive(OWNER)
        body = {"n": 809, "padding": "v" * (2 * 1024 * 1024)}
        digest = content_hash(body)
        async with pg_sessions.begin() as session:
            connection = await session.connection()
            await connection.run_sync(META.create_all)
            await session.execute(
                RECORD.insert().values(
                    id=1,
                    channel="retained",
                    kind="quantity",
                    key="large-retained",
                    body=body,
                    body_sha256=digest,
                    start_time=START,
                    first_seen_at=START,
                )
            )
            archive.legacy = await adopt_legacy_archive(
                session, archive.binding, replace(ADAPTER, binding=archive.binding)
            )
        monkeypatch.setattr(host.contexts, "archive", lambda owner: archive)
        assert await host.operator.replay(OWNER, SINCE) == {"records": 1, "rows": 1}
        assert await recorded(pg_sessions) == [("large-retained", {"derived": 809})]
        async with pg_sessions() as session:
            retained = await session.scalar(select(RECORD.c.body))
            assert content_hash(retained) == digest
