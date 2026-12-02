import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from threading import Event

import pytest
from alembic import command
from sqlalchemy import inspect, text
from support.migration_chain import MANAGED_WORK, PROJECTION_WIDTH
from test_plugin_migration import migration_database as migration_database
from test_plugin_registry import builder
from test_plugin_state import storage as storage

from app.core.plugin_types import DEFAULT_BUDGETS
from app.models.plugins import InstalledPlugin, PluginJobRun, PluginRuntimeCapacity
from app.services.operations.plugin_registry import PluginRegistry
from app.services.synchronization.plugin_capacity import IntakeLimits
from app.services.synchronization.plugin_jobs import PluginJobs
from app.services.synchronization.plugin_runtime import PluginRuntime, PluginRuntimeError
from app.services.synchronization.scheduler_shutdown import AppScheduler

PLUGIN = "example.jobs"


def jobs_registry(callback):
    setup = builder(["jobs"], plugin_id=PLUGIN)
    setup.context.jobs.add("refresh", callback, interval_seconds=60)
    setup.context.jobs.add("weekly", callback, cron={"day_of_week": "mon", "hour": "3"})
    registry = PluginRegistry()
    registry.publish(setup.seal())
    return registry


async def test_managed_worker_remains_owned_after_cancellation_and_refuses_new_calls():
    async def noop(ctx):
        pass

    registry = jobs_registry(noop)
    runtime = PluginRuntime(
        registry.snapshot, budgets=replace(DEFAULT_BUDGETS, shutdown_seconds=0.02)
    )
    entered = Event()
    release = Event()

    def cpu():
        entered.set()
        release.wait(5)

    original = registry.snapshot()[PLUGIN]

    async def work():
        await runtime.work(PLUGIN).run(cpu)

    caller = asyncio.create_task(runtime.call(PLUGIN, work, expected=original))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        registry.withdraw(PLUGIN)
        with pytest.raises(PluginRuntimeError, match="drain_failed"):
            await runtime.drain(PLUGIN)
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert runtime.in_use == 1
        with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
            await runtime.call(PLUGIN, work, expected=original)
    finally:
        release.set()
        await runtime.drain(PLUGIN)
    assert runtime.in_use == 0
    async with runtime.startup(PLUGIN):
        assert await runtime.work(PLUGIN).run(sum, [1, 2]) == 3


async def test_runtime_deadline_queue_and_generation_checks():
    async def noop(ctx):
        pass

    registry = jobs_registry(noop)
    original = registry.snapshot()[PLUGIN]
    runtime = PluginRuntime(registry.snapshot, capacity=1)
    entered = asyncio.Event()

    async def wait():
        entered.set()
        await asyncio.Future()

    waiting = asyncio.create_task(runtime.call(PLUGIN, wait, timeout_seconds=0.05))
    await entered.wait()
    with pytest.raises(PluginRuntimeError, match="runtime_capacity"):
        await runtime.call(PLUGIN, wait)
    with pytest.raises(PluginRuntimeError, match="callback_timeout"):
        await waiting
    registry.publish(jobs_registry(noop).snapshot()[PLUGIN])
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        await runtime.call(PLUGIN, wait, expected=original)


async def test_scheduler_and_durable_scoped_enqueue(storage):
    sessions, _ = storage
    calls = []

    async def refresh(ctx):
        calls.append(ctx)

    registry = jobs_registry(refresh)
    async with sessions.begin() as session:
        session.add(
            InstalledPlugin(id=PLUGIN, registry_identity="test", state="active", enabled=True)
        )
    jobs = PluginJobs(
        sessions,
        PluginRuntime(registry.snapshot),
        lambda plugin: plugin,
        limits=IntakeLimits(rows=1),
    )
    scheduler = AppScheduler(timezone="UTC")
    jobs.schedule(scheduler)
    jobs.schedule(scheduler)
    assert {j.id for j in scheduler.get_jobs()} == {
        f"plugin:{PLUGIN}:refresh",
        f"plugin:{PLUGIN}:weekly",
        "plugin-core:job-queue",
    }
    refresh_job = scheduler.get_job(f"plugin:{PLUGIN}:refresh")
    assert (
        refresh_job.max_instances == 1
        and refresh_job.coalesce
        and refresh_job.misfire_grace_time == 3600
    )
    await refresh_job.func(*refresh_job.args)
    first = await jobs.bind(PLUGIN).enqueue("refresh", dedupe_key="receipt")
    restarted = PluginJobs(sessions, jobs.runtime, lambda plugin: plugin, limits=jobs.limits)
    assert await restarted.enqueue(PLUGIN, "refresh", dedupe_key="receipt") == first
    with pytest.raises(PluginRuntimeError, match="intake_capacity"):
        await restarted.enqueue(PLUGIN, "refresh", dedupe_key="next")
    assert await restarted.dispatch_one(PLUGIN, "refresh") == "complete"
    assert await restarted.dispatch_one(PLUGIN, "refresh") == "idle"
    assert calls == [PLUGIN, PLUGIN]
    async with sessions() as session:
        assert (await session.get(PluginJobRun, first)).dedupe_sha256 != "receipt"
        assert (await session.get(PluginRuntimeCapacity, 1)).status == "capacity"
    registry.withdraw(PLUGIN)
    jobs.schedule(scheduler)
    assert scheduler.get_jobs() == []


async def test_child_task_can_join_owned_work_but_cannot_reuse_a_closed_admission():
    async def noop(ctx):
        pass

    registry = jobs_registry(noop)
    runtime = PluginRuntime(registry.snapshot)
    later = asyncio.Event()
    work = runtime.work(PLUGIN)

    async def deferred():
        await later.wait()
        return await work.run(sum, [1, 2])

    async with runtime.admit(PLUGIN):
        assert await asyncio.create_task(work.run(sum, [1, 2])) == 3
        stale = asyncio.create_task(deferred())
    later.set()
    with pytest.raises(PluginRuntimeError, match="plugin_unavailable"):
        await stale


def test_work_migration_reserves_existing_receipts_and_preserves_them_across_downgrade(
    migration_database,
):
    config, engine = migration_database
    command.upgrade(config, PROJECTION_WIDTH)
    event = "00000000-0000-0000-0000-000000000001"
    with engine.begin() as conn:
        now = datetime.now(UTC).isoformat()
        conn.execute(
            text(
                "INSERT INTO plugin_event_outbox(id,source,window_start,window_stop,counts) "
                "VALUES (:id,'google',:now,:now,'{}')"
            ),
            {"id": event, "now": now},
        )
    command.upgrade(config, MANAGED_WORK)
    with engine.begin() as conn:
        assert conn.execute(
            text("SELECT used_rows,used_bytes,status FROM plugin_runtime_capacity")
        ).one() == (1, 4096, "ready")
        conn.execute(text("UPDATE plugin_runtime_capacity SET status='capacity'"))
    with pytest.raises(RuntimeError, match="plugin_runtime_capacity holds rows"):
        command.downgrade(config, PROJECTION_WIDTH)
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == MANAGED_WORK
        assert inspect(conn).has_table("plugin_job_runs")
        conn.execute(text("UPDATE plugin_runtime_capacity SET status='ready'"))
    command.downgrade(config, PROJECTION_WIDTH)
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT id FROM plugin_event_outbox")) == event
        assert not inspect(conn).has_table("plugin_runtime_capacity")
