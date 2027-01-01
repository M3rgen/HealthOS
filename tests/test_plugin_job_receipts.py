"""Regressions for callback admission and durable background receipts."""

import asyncio
import os
import signal
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial

import pytest
from sqlalchemy import select
from support.loop_clock import advance_loop_clock, stopped_loop_clock
from support.plugin_dispatch_background import (
    JOB,
    OWNER,
    SINCE,
    background,
    delivery,
    entered_at,
    job_row,
    marker_keys,
    recorded,
    seed_event,
    seed_replay,
)
from test_plugin_cli import invoke

from app.core.plugin_sdk_schema import Op
from app.db.plugin_connection_credits import connection_credits
from app.models.plugins import PluginJobRun
from app.plugin_sdk_broker import SdkBroker
from app.services.synchronization.plugin_runtime import PluginRuntimeError


@pytest.mark.parametrize("remote", [False, True])
async def test_ready_time_is_charged_only_to_worker(sessions, tmp_path, remote):
    # Readiness outlasts the whole budget. Nothing else spends it: a pause of the machine in the
    # callback's own share would end the local job too.
    async with background(sessions, tmp_path, remote=remote, seconds=0.5) as (host, _, _):
        jobs = host.contexts.jobs
        key = await jobs.enqueue(OWNER, JOB, dedupe_key="readiness-fixture")
        published = host.runtime.snapshot()[OWNER]

        async def slow_ready(owner):
            advance_loop_clock(1)
            if remote:
                await asyncio.Event().wait()  # Only the worker's spent budget ends this.
            return published

        host.runtime.ready = slow_ready
        status = "pending" if remote else "complete"
        with stopped_loop_clock():
            assert await jobs.dispatch_one(OWNER, JOB) == status
        row = await job_row(host, key)
        assert (row.status, row.lease_owner) == (status, None)
        assert len(await marker_keys(host)) == (0 if remote else 1)


@pytest.mark.parametrize(("remote", "seconds"), [(False, 20), (False, 0), (True, 0)])
async def test_replay_uses_the_published_credit_and_deadline(
    sessions, tmp_path, monkeypatch, remote, seconds
):
    async with background(sessions, tmp_path, remote=remote) as (host, _, _):
        host.runtime.budgets = replace(host.runtime.budgets, callback_seconds=seconds)
        await seed_replay(host, monkeypatch)
        credits = connection_credits(sessions)
        async with AsyncExitStack() as stack:
            if not remote:
                end = asyncio.get_running_loop().time() + 10
                for _ in range(credits.limit):
                    await stack.enter_async_context(credits.take(end))
            assert await host.operator.replay(OWNER, SINCE) == {"records": 2, "rows": 2}
        assert [key for key, _ in await recorded(sessions)] == ["first", "second"]


async def background_receipt(host, surface):
    jobs, events = host.contexts.jobs, host.contexts.events
    if surface == "job":
        key = await jobs.enqueue(OWNER, JOB, dedupe_key="cancel-fixture")
        return jobs, partial(jobs.dispatch_one, OWNER, JOB), partial(job_row, host, key)
    notice = await seed_event(host)
    return events, partial(events.dispatch_one, OWNER), partial(delivery, host, notice)


@pytest.mark.parametrize("surface", ["job", "event"])
async def test_external_cancellation_settles_committed_receipt(
    sessions, tmp_path, monkeypatch, surface
):
    async with background(sessions, tmp_path, mode="durable") as (host, _, phase):
        service, invoke, receipt = await background_receipt(host, surface)
        settling, release = asyncio.Event(), asyncio.Event()
        settle = service._settle

        async def hold_settlement(*args):
            settling.set()
            await release.wait()
            return await settle(*args)

        monkeypatch.setattr(service, "_settle", hold_settlement)
        with entered_at(phase) as wait:
            task = asyncio.create_task(invoke())
            try:
                await wait()
                task.cancel("first cancellation")
                await asyncio.wait_for(settling.wait(), 8)
                task.cancel("second cancellation")
                await asyncio.sleep(0)
                assert not task.done()
                assert (await receipt()).status == "running"
            finally:
                release.set()
                if not settling.is_set() and not task.done():
                    task.cancel("first cancellation")
                with pytest.raises(asyncio.CancelledError, match="first cancellation"):
                    await asyncio.wait_for(task, 8)
        row = await receipt()
        assert (row.status, row.lease_owner, row.lease_expires_at) == (
            "outcome_unknown",
            None,
            None,
        )
        assert await invoke() == "idle"
        assert len(await marker_keys(host)) == 1


@pytest.mark.parametrize("surface", ["job", "event"])
async def test_cancellation_before_call_leaves_receipt_retryable(sessions, tmp_path, surface):
    async with background(sessions, tmp_path) as (host, _, _):
        _, invoke, receipt = await background_receipt(host, surface)
        awaiting_readiness = asyncio.Event()

        async def ready(owner):
            awaiting_readiness.set()
            await asyncio.Future()

        host.runtime.ready = ready
        task = asyncio.create_task(invoke())
        try:
            await asyncio.wait_for(awaiting_readiness.wait(), 8)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not await marker_keys(host)
        row = await receipt()
        assert row.status == "running" and row.lease_owner
        row.lease_expires_at = datetime(1998, 1, 1, tzinfo=UTC)
        async with sessions.begin() as session:
            await session.merge(row)
        host.runtime.ready = None
        assert await invoke() == ("complete" if surface == "job" else "delivered")
        assert len(await marker_keys(host)) == 1


@pytest.mark.checkout_limit
async def test_job_defers_when_first_sdk_checkout_is_refused(sessions, tmp_path):
    async with background(sessions, tmp_path) as (host, _, _):
        jobs = host.contexts.jobs
        key = await jobs.enqueue(OWNER, JOB, dedupe_key="checkout-fixture")
        credits = connection_credits(sessions)
        end = asyncio.get_running_loop().time() + 10
        async with AsyncExitStack() as stack:
            for _ in range(credits.limit):
                await stack.enter_async_context(credits.take(end))
            assert await jobs.dispatch_one(OWNER, JOB) == "pending"
            assert await marker_keys(host) == set()
        row = await job_row(host, key)
        assert (row.status, row.lease_owner) == ("pending", None)
        assert await jobs.dispatch_one(OWNER, JOB) == "complete"
        assert len(await marker_keys(host)) == 1


async def test_scheduled_worker_records_durable_identity_before_callback(sessions, tmp_path):
    async with background(sessions, tmp_path, mode="durable") as (host, worker, phase):
        jobs = host.contexts.jobs
        published = host.runtime.snapshot()[OWNER]
        with entered_at(phase) as wait:
            task = asyncio.create_task(jobs.run_scheduled(OWNER, JOB, published))
            try:
                await wait()
                async with sessions() as session:
                    row = await session.scalar(select(PluginJobRun).filter_by(local_id=JOB))
                assert row is not None and row.status == "running" and row.lease_owner
                assert await jobs.dispatch_one(OWNER, JOB) == "busy"
                assert await jobs.run_scheduled(OWNER, JOB, published) == "callback_failed"
                os.kill(worker.loaded.process.pid, signal.SIGKILL)
                assert await asyncio.wait_for(task, 8) == "outcome_unknown"
            finally:
                if not task.done():
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
        settled = await job_row(host, row.id)
        assert (settled.status, settled.lease_owner) == ("outcome_unknown", None)
        assert await jobs.dispatch_one(OWNER, JOB) == "idle"
        assert len(await marker_keys(host)) == 1


async def test_scheduled_worker_does_not_take_an_existing_queue_receipt(sessions, tmp_path):
    async with background(sessions, tmp_path) as (host, _, _):
        jobs = host.contexts.jobs
        queued = await jobs.enqueue(OWNER, JOB, dedupe_key="already-queued")
        published = host.runtime.snapshot()[OWNER]
        assert await jobs.run_scheduled(OWNER, JOB, published) == "complete"
        async with sessions() as session:
            rows = (await session.scalars(select(PluginJobRun).filter_by(local_id=JOB))).all()
        assert [(row.id, row.status) for row in rows if row.id == queued] == [(queued, "pending")]
        assert [row.status for row in rows if row.id != queued] == ["complete"]
        assert await jobs.dispatch_one(OWNER, JOB) == "complete"


def test_local_replay_command_keeps_callback_timeout_diagnostic():
    class LocalOperator:
        async def replay(self, owner, day):
            raise PluginRuntimeError("callback_timeout")

    result = invoke("replay", OWNER, "--since", SINCE, operator=LocalOperator)
    assert (result.exit_code, result.stderr) == (1, "plugin_command_failed\n")


async def test_local_event_builds_context_before_readiness_check(sessions, tmp_path):
    async with background(sessions, tmp_path, remote=False) as (host, _, _):
        events = host.contexts.events
        notice = await seed_event(host)
        order = []

        def context(owner):
            order.append("context")
            return host.contexts.call(owner)

        async def unavailable(owner):
            order.append("ready")
            return None

        events.context = context
        host.runtime.ready = unavailable
        assert await events.dispatch_one(OWNER) == "callback_failed"
        assert order == ["context", "ready"]
        row = await delivery(host, notice)
        assert (row.status, row.error_code, row.attempts) == ("pending", "callback_failed", 1)


@pytest.mark.checkout_limit
async def test_job_does_not_retry_checkout_refusal_after_commit(sessions, tmp_path, monkeypatch):
    async with background(sessions, tmp_path, mode="two-writes") as (host, _, _):
        jobs = host.contexts.jobs
        key = await jobs.enqueue(OWNER, JOB, dedupe_key="after-commit-fixture")
        marker_committed = asyncio.Event()
        credits_taken = asyncio.Event()
        handle = SdkBroker.handle

        async def notify(broker, scope):
            reply = await handle(broker, scope)
            if scope.frame.payload.get("op") == Op.JOBS_ENQUEUE and not marker_committed.is_set():
                marker_committed.set()
                await credits_taken.wait()
            return reply

        monkeypatch.setattr(SdkBroker, "handle", notify)
        task = asyncio.create_task(jobs.dispatch_one(OWNER, JOB))
        try:
            await asyncio.wait_for(marker_committed.wait(), 8)
            credits = connection_credits(sessions)
            end = asyncio.get_running_loop().time() + 10
            async with AsyncExitStack() as stack:
                for _ in range(credits.limit):
                    await stack.enter_async_context(credits.take(end))
                credits_taken.set()
                assert await asyncio.wait_for(task, 8) == "outcome_unknown"
        finally:
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        row = await job_row(host, key)
        assert (row.status, row.lease_owner) == ("outcome_unknown", None)
        assert await jobs.dispatch_one(OWNER, JOB) == "idle"
        assert len(await marker_keys(host)) == 1


async def test_wrong_transaction_use_is_not_retryable(sessions, tmp_path):
    async with background(sessions, tmp_path, mode="wrong-transaction") as (host, _, _):
        jobs = host.contexts.jobs
        key = await jobs.enqueue(OWNER, JOB, dedupe_key="ownership-fixture")
        assert await jobs.dispatch_one(OWNER, JOB) == "failed"
        assert (await job_row(host, key)).status == "failed"
        assert await jobs.dispatch_one(OWNER, JOB) == "idle"
        assert not await marker_keys(host)
