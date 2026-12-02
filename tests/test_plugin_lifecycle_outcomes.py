"""Lifecycle outcomes for stale owners, helper faults, operator loading and shutdown."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_plugin_lifecycle import Harness, consent, installed
from test_plugin_state import PLUGIN, disable, seed_catalog
from test_plugin_state import storage as storage

from app.core.plugin_types import PluginStateError
from app.models.plugins import InstalledPlugin
from scripts.plugin_migration_protocol import HelperError


class ConfiguredHarness(Harness):
    """Adds the read-only configuration view used by operator loading."""

    def __init__(self, sessions, pointers):
        super().__init__(sessions, pointers)
        self.migration_error = None
        self.retire_error = None
        self.operator = False

    async def start(self, record, builder, registry, *, approved):
        if not self.operator:
            return await super().start(record, builder, registry, approved=approved)
        # Operator loading borrows an active release; there is no starting operation.
        self.events.append("start:" + record.version)
        receiver = record.manifest["public_receivers"][0]

        async def handler(call):
            return None

        builder.context.webhooks.add(
            "daily",
            handler,
            secret="receiver_token",
            max_body_bytes=receiver["max_body_bytes"],
            requests_per_minute=receiver["requests_per_minute"],
        )
        snapshot = builder.seal()
        if "changed_config" in self.fail:
            self.secret = False

        async def stop(*, deadline=None):
            self.events.append("stop")

        async def abort():
            self.events.append("close")

        async def wait_unavailable():
            await asyncio.Event().wait()

        return SimpleNamespace(
            record=record,
            registrations=snapshot,
            close=stop,
            abort=abort,
            available=True,
            wait_unavailable=wait_unavailable,
        )

    async def scope(self, plugin_id, manifest):
        self.events.append("scope")
        return (plugin_id, manifest)

    async def inspect(self, scope):
        return await self.read(*scope)

    async def migrate(self, request):
        if self.migration_error is not None:
            self.events.append("migrate-error")
            raise self.migration_error
        return await super().migrate(request)

    async def retire(self, lease):
        if self.retire_error is not None:
            self.events.append("retire-error")
            raise self.retire_error
        return await super().retire(lease)


async def test_stage_refuses_lease_from_another_boot(storage):
    h = ConfiguredHarness(*storage)
    lease = await consent(h, await seed_catalog(storage[0]))
    with pytest.raises(PluginStateError, match="^stale_activation_owner$"):
        await h.service(2).stage(lease)
    assert (await h.state.status(lease.operation_id))["stage"] == "staged"


async def test_unacknowledged_migration_transport_quarantines_as_incompatible(storage):
    h = ConfiguredHarness(*storage)
    lease = await consent(h, await seed_catalog(storage[0]))
    h.migration_error = ConnectionResetError("synthetic transport loss")
    result = await h.service(1).stage(lease)
    assert (result.status, result.error_code) == ("failed", "incompatible_schema")
    assert "migrate-error" in h.events
    status = await h.state.status(lease.operation_id)
    assert (status["status"], status["error_code"]) == ("failed", "incompatible_schema")


async def test_migration_state_conflict_is_reported_as_invalidated_candidate(storage):
    h = ConfiguredHarness(*storage)
    lease = await consent(h, await seed_catalog(storage[0]))
    h.migration_error = PluginStateError("candidate_unavailable")
    result = await h.service(1).stage(lease)
    assert (result.status, result.error_code) == ("failed", "candidate_invalidated")
    assert not h.registry.snapshot()


async def test_migration_schema_conflict_is_reported_as_incompatible(storage):
    h = ConfiguredHarness(*storage)
    lease = await consent(h, await seed_catalog(storage[0]))
    h.migration_error = PluginStateError("applied_revision_mismatch")
    result = await h.service(1).stage(lease)
    assert (result.status, result.error_code) == ("failed", "incompatible_schema")


async def test_unexpected_retirement_helper_error_fails_removal(storage):
    h = ConfiguredHarness(*storage)
    running = await installed(h, await seed_catalog(storage[0]))
    remove = replace(disable(PLUGIN), action="remove")
    lease = (await h.state.admit(remove, boot_generation=2)).lease
    await running.stage(lease)
    h.retire_error = HelperError("retirement_refused")
    [result] = await h.service(3, safe=True).boot()
    assert (result.status, result.error_code) == ("failed", "retirement_failed")
    async with h.state.sessions() as session:
        assert (await session.get(InstalledPlugin, PLUGIN)).state != "removed"


async def test_operator_loads_ready_release_without_taking_its_operation(storage):
    h = ConfiguredHarness(*storage)
    running = await installed(h, await seed_catalog(storage[0]))
    await running.shutdown()
    assert not h.registry.snapshot()
    h.events.clear()
    h.operator = True
    operator = h.service(3)
    await operator.load_operator(PLUGIN)
    assert "scope" in h.events and "start:0.1.0" in h.events
    assert h.registry.snapshot()[PLUGIN].receivers[0]["handler"] == "daily"
    loaded = await operator.active_plugin(PLUGIN)
    assert loaded is not None and loaded.record.plugin_id == PLUGIN
    starts = h.events.count("start:0.1.0")
    await operator.load_operator(PLUGIN)
    assert h.events.count("start:0.1.0") == starts
    await operator.shutdown()
    assert not h.registry.snapshot()


async def test_operator_load_withdraws_release_whose_configuration_changed(storage):
    h = ConfiguredHarness(*storage)
    running = await installed(h, await seed_catalog(storage[0]))
    await running.shutdown()
    h.fail.add("changed_config")
    h.operator = True
    operator = h.service(3)
    with pytest.raises(PluginStateError, match="configuration_unavailable|candidate_invalidated"):
        await operator.load_operator(PLUGIN)
    assert not h.registry.snapshot()
    assert await operator.active_plugin(PLUGIN) is None
    assert "stop" in h.events


async def test_operator_load_is_skipped_in_safe_mode_and_for_disabled_plugins(storage):
    h = ConfiguredHarness(*storage)
    await h.service(1, safe=True).load_operator(PLUGIN)
    await h.service(1).load_operator(PLUGIN)
    assert not h.registry.snapshot() and "scope" not in h.events


async def test_active_plugin_hides_worker_once_durable_state_moves(storage):
    h = ConfiguredHarness(*storage)
    running = await installed(h, await seed_catalog(storage[0]))
    assert await running.active_plugin(PLUGIN) is not None
    async with h.state.sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).generation += 1
    assert await running.active_plugin(PLUGIN) is None
    await running.shutdown()


async def test_shutdown_cancels_candidate_still_starting(storage):
    h = ConfiguredHarness(*storage)
    lease = await consent(h, await seed_catalog(storage[0]))
    await h.service(1).stage(lease)
    h.hold = asyncio.Event()
    service = h.service(2)
    startup = asyncio.create_task(service.boot())
    await asyncio.wait_for(h.reached.wait(), 5)
    assert service.needs_reconciliation
    await asyncio.wait_for(service.shutdown(), 5)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(startup, 5)
    assert service.closing and not h.registry.snapshot()
    assert (await h.state.status(lease.operation_id))["stage"] == "starting"
    assert await service.active_plugin(PLUGIN) is None
