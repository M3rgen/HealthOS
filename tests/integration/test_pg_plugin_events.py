import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.core.plugin_types import ReadWindow, SyncEvent
from app.models.plugins import (
    InstalledPlugin,
    PluginEventCursor,
    PluginEventDelivery,
    PluginEventOutbox,
    PluginRuntimeCapacity,
)
from app.services.operations.plugin_registry import PluginRegistry
from app.services.synchronization.plugin_capacity import DEFAULT_INTAKE, IntakeLimits
from app.services.synchronization.plugin_events import SUBSCRIBER, PluginEvents
from app.services.synchronization.plugin_runtime import PluginRuntime
from app.services.synchronization.scheduler_shutdown import AppScheduler
from tests.test_plugin_registry import builder

pytestmark = pytest.mark.integration
PLUGIN = "example.events"
NOW = datetime(2026, 11, 1, tzinfo=UTC)


def summary():
    return SyncEvent(
        str(uuid4()),
        "google",
        ReadWindow(NOW - timedelta(hours=1), NOW),
        {"inserted": 1, "unchanged": 2},
    )


async def service(sessions, handler, *, limits=DEFAULT_INTAKE):
    setup = builder(["jobs"], plugin_id=PLUGIN)
    setup.context.events.subscribe("sync.completed", handler)
    registry = PluginRegistry()
    registry.publish(setup.seal())
    async with sessions.begin() as session:
        session.add(
            InstalledPlugin(
                id=PLUGIN,
                registry_identity="synthetic",
                state="active",
                enabled=True,
                current_version=registry.snapshot()[PLUGIN].version,
            )
        )
    runtime = PluginRuntime(registry.snapshot)
    events = PluginEvents(sessions, runtime, lambda plugin: plugin, limits=limits)
    await events.subscribe(PLUGIN)
    return events


async def test_committed_only_concurrent_claim_and_durable_duplicate(pg_sessions):
    entered, finish = asyncio.Event(), asyncio.Event()
    received = []

    async def handler(ctx, event):
        received.append((ctx, event))
        entered.set()
        await finish.wait()

    events = await service(pg_sessions, handler)
    cancelled, event = summary(), summary()
    async with pg_sessions() as session:
        async with session.begin():
            assert await events.record(session, cancelled) == "accepted"
            await session.rollback()
    async with pg_sessions.begin() as session:
        assert await events.record(session, event) == "accepted"
        # A different database connection can only observe committed receipts.
        assert await events.dispatch_one(PLUGIN) == "idle"
    async with pg_sessions.begin() as session:
        assert await events.record(session, event) == "duplicate"
        assert (
            await events.record(session, replace(event, counts={"invalid": 1}))
            == "identity_conflict"
        )
        assert await session.get(PluginEventOutbox, cancelled.id) is None
    restarted = PluginEvents(pg_sessions, events.runtime, events.context)
    worker = asyncio.create_task(restarted.dispatch_one(PLUGIN))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert await events.dispatch_one(PLUGIN) == "idle"
    finally:
        finish.set()
    assert await worker == "delivered"
    assert await events.dispatch_one(PLUGIN) == "idle" and received == [(PLUGIN, event)]
    async with pg_sessions() as session:
        receipt = await session.get(PluginEventDelivery, (event.id, PLUGIN, SUBSCRIBER))
        assert (receipt.attempts, receipt.status, receipt.lease_owner) == (1, "delivered", None)


async def test_lease_recovery_callback_failure_and_safe_summary(pg_sessions):
    attempts = []

    async def handler(ctx, event):
        attempts.append(event.id)
        if len(attempts) == 1:
            raise ValueError("private callback details")

    events = await service(pg_sessions, handler)
    event = summary()
    async with pg_sessions.begin() as session:
        assert (
            await events.record(session, replace(event, counts={"private value": 41}))
            == "event_unavailable"
        )
        assert await events.record(session, event) == "accepted"
    claim = await events._claim(PLUGIN)
    assert claim and claim[1] == event
    restarted = PluginEvents(pg_sessions, events.runtime, events.context)
    for expected in ("callback_failed", "delivered"):
        async with pg_sessions.begin() as session:
            row = await session.get(PluginEventDelivery, (event.id, PLUGIN, SUBSCRIBER))
            row.lease_expires_at = NOW - timedelta(days=365)
        assert await restarted.dispatch_one(PLUGIN) == expected
        async with pg_sessions() as session:
            row = await session.get(PluginEventDelivery, (event.id, PLUGIN, SUBSCRIBER))
            assert row.error_code in {None, "callback_failed"}
    assert attempts == [event.id, event.id]
    assert await events.dispatch_one(PLUGIN) == "idle"


async def test_disabled_skip_cursor_saturation_preserves_core_and_receipts(pg_sessions):
    async def handler(ctx, event):
        pytest.fail("disabled handler ran")

    events = await service(pg_sessions, handler, limits=IntakeLimits(rows=3))
    async with pg_sessions.begin() as session:
        owner = await session.get(InstalledPlugin, PLUGIN)
        owner.enabled, owner.state = False, "disabled"
    first, second, third = summary(), summary(), summary()
    async with pg_sessions.begin() as session:
        for event in (first, second):
            assert await events.record(session, event) == "accepted"
        assert await events.record(session, second) == "duplicate"
        assert await events.record(session, third) == "capacity"
        # The application still commits independent core state at saturation.
        owner = await session.get(InstalledPlugin, PLUGIN)
        owner.generation = 7
    async with pg_sessions() as session:
        cursor = await session.get(PluginEventCursor, (PLUGIN, SUBSCRIBER))
        assert (cursor.skipped, cursor.last_skipped_id) == (2, second.id)
        assert await session.scalar(select(func.count()).select_from(PluginEventDelivery)) == 0
        assert await session.scalar(select(func.count()).select_from(PluginEventOutbox)) == 2
        assert (await session.get(InstalledPlugin, PLUGIN)).generation == 7
        assert (await session.get(PluginRuntimeCapacity, 1)).status == "capacity"


async def test_storage_probe_failure_reverts_optional_intake_only(pg_sessions):
    async def handler(ctx, event):
        pass

    events = await service(pg_sessions, handler)

    def unavailable():
        raise OSError("synthetic unavailable volume")

    events.limits = IntakeLimits(available_bytes=unavailable)
    event = summary()
    async with pg_sessions.begin() as session:
        owner = await session.get(InstalledPlugin, PLUGIN)
        owner.generation = 6
        assert await events.record(session, event) == "event_unavailable"
        owner.generation = 7
    async with pg_sessions() as session:
        assert (await session.get(InstalledPlugin, PLUGIN)).generation == 7
        assert await session.get(PluginEventOutbox, event.id) is None
        assert (await session.get(PluginRuntimeCapacity, 1)).used_rows == 1


async def test_restart_at_high_water_keeps_dispatching_accepted_receipts(pg_sessions):
    seen = []

    async def handler(ctx, event):
        seen.append(event.id)

    events = await service(pg_sessions, handler, limits=IntakeLimits(rows=3))
    event = summary()
    async with pg_sessions.begin() as session:
        assert await events.record(session, event) == "accepted"
    next_plugin = "another.events"
    new = builder(["jobs"], plugin_id=next_plugin)
    new.context.events.subscribe("sync.completed", handler)
    registry = PluginRegistry()
    registry.publish(events.runtime.snapshot()[PLUGIN])
    registry.publish(new.seal())
    async with pg_sessions.begin() as session:
        session.add(
            InstalledPlugin(
                id=next_plugin,
                registry_identity="synthetic",
                state="active",
                enabled=True,
                current_version=registry.snapshot()[next_plugin].version,
            )
        )
    restarted = PluginEvents(
        pg_sessions, PluginRuntime(registry.snapshot), lambda plugin: plugin, limits=events.limits
    )
    scheduler = AppScheduler(timezone="UTC")
    assert await restarted.schedule(scheduler) == {
        PLUGIN: "subscribed",
        next_plugin: "intake_capacity",
    }
    pump = scheduler.get_job("plugin-core:event-deliveries")
    assert "delivered" in await pump.func(*pump.args)
    assert seen == [event.id]


async def test_overlapping_outcomes_dedupe_and_cursor_does_not_move_back(pg_sessions):
    async def unused(ctx, event):
        pass

    events = await service(pg_sessions, unused)
    old, new = summary(), summary()
    started = asyncio.Event()

    async def simultaneous():
        async with pg_sessions.begin() as session:
            started.set()
            return await events.record(session, old)

    async with pg_sessions.begin() as session:
        assert await events.record(session, old) == "accepted"
        retry = asyncio.create_task(simultaneous())
        await started.wait()
        await asyncio.sleep(0.04)
    assert await retry == "duplicate"
    async with pg_sessions.begin() as session:
        owner = await session.get(InstalledPlugin, PLUGIN)
        owner.enabled, owner.state = False, "disabled"
    async with pg_sessions.begin() as session:
        assert await events.record(session, new) == "accepted"
    assert await events.dispatch_one(PLUGIN) == "idle"
    async with pg_sessions() as session:
        cursor = await session.get(PluginEventCursor, (PLUGIN, SUBSCRIBER))
        assert (cursor.skipped, cursor.last_skipped_id) == (2, new.id)


async def test_first_core_outcome_does_not_wait_for_uncommitted_subscription_admission(pg_sessions):
    registry = PluginRegistry()
    events = PluginEvents(pg_sessions, PluginRuntime(registry.snapshot), lambda plugin: plugin)
    async with pg_sessions.begin() as setup:
        setup.add(PluginRuntimeCapacity(id=1, used_rows=0, used_bytes=0, status="ready"))
        await setup.flush()
        async with pg_sessions.begin() as producer:
            assert await asyncio.wait_for(events.record(producer, summary()), 1) == "no_subscribers"
