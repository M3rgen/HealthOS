"""Exercise real durable lifecycle transitions with controlled host and plugin callbacks."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from test_plugin_state import (
    PLUGIN,
    disable,
    next_release,
    seed_catalog,
)
from test_plugin_state import (
    storage as storage,
)

from app.core.plugin_validation import PluginValidationError
from app.models.plugins import (
    InstalledPlugin,
    PluginActivationSlot,
    PluginAppliedRevision,
    PluginAudit,
)
from app.services.operations.plugin_lifecycle import PluginLifecycle
from app.services.operations.plugin_loader import PluginLoadError
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_state import PluginStateStore
from scripts.plugin_migration_protocol import HelperError


class Harness:
    def __init__(self, sessions, pointers):
        self.state = PluginStateStore(sessions, pointers)
        self.registry = PluginRegistry()
        self.events = []
        self.fail = set()
        self.secret = True
        self.hold = None
        self.reached = asyncio.Event()

    def service(self, boot, *, safe=False):
        return PluginLifecycle(
            state=self.state,
            boot_generation=boot,
            safe_mode=safe,
            loader=self,
            registry=self.registry,
            configuration=self,
            builder=self.builder,
            migrate=self.migrate,
            drain=self.drain,
            retire_code=self.retire,
        )

    async def read(self, plugin, manifest):
        self.events.append("configuration")
        if "settings" in self.fail:
            raise ValueError("sensitive setup content")
        return {"values": {"days": 2}, "secrets_present": {"receiver_token": self.secret}}

    def builder(self, record, settings):
        self.events.append("builder")
        return RegistrationBuilder(record.manifest, settings=settings, resources=None, work=None)

    async def start(self, record, builder, registry, *, approved):
        async with self.state.sessions() as session:
            plugin = await session.get(InstalledPlugin, record.plugin_id)
            slot = await session.get(PluginActivationSlot, 1)
            assert plugin.state == "starting" and slot.operation_id == plugin.operation_id
        self.events.append("start:" + record.version)

        async def handler(call):
            return None

        receiver = record.manifest["public_receivers"][0]
        builder.context.webhooks.add(
            "daily",
            handler,
            secret="receiver_token",
            max_body_bytes=receiver["max_body_bytes"],
            requests_per_minute=receiver["requests_per_minute"],
        )
        snapshot = builder.seal()
        self.reached.set()
        if self.hold:
            await self.hold.wait()
        if "start" in self.fail:
            raise PluginLoadError("worker_start_failed")
        if "changed_config" in self.fail:
            self.secret = False

        async def stop(*, deadline=None):
            self.events.append("stop")
            return "stop_failed" if "stop" in self.fail else None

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

    async def migrate(self, request):
        self.events.append(("migrate", request))
        if "uncertain" in self.fail:
            raise HelperError("quarantine_required")
        if "migrate" in self.fail:
            raise HelperError("migration_refused")
        return ()

    async def drain(self, plugin, *, cancel=True):
        assert plugin not in self.registry.snapshot()
        self.events.append("drain")
        if "drain" in self.fail:
            raise ValueError("sensitive drain content")

    async def retire(self, lease):
        assert lease.plugin_id not in self.registry.snapshot()
        async with self.state.fenced(lease) as (_, owned):
            assert owned.operation.action == "remove" and owned.operation.stage == "starting"
        self.events.append("retire")
        if "in_use" in self.fail:
            raise HelperError("candidate_in_use")
        if "retire" in self.fail:
            raise ValueError("sensitive retirement content")


async def consent(harness, release_tuple, boot=1):
    request, release, raw = release_tuple
    lease = (await harness.state.admit(request, boot_generation=boot)).lease
    assert lease
    await harness.state.record_release(lease, release, raw, checker_version="fixture")
    return lease


async def installed(harness, release_tuple):
    lease = await consent(harness, release_tuple)
    assert (await harness.service(1).stage(lease)).status == "pending_restart"
    service = harness.service(2)
    [ready] = await service.boot()
    assert ready.status == "active"
    return service


async def test_exact_readiness_holds_descriptors_private_and_mark_precedes_start(storage):
    h = Harness(*storage)
    request = await seed_catalog(storage[0])
    lease = await consent(h, request)
    assert (await h.service(1).stage(lease)).status == "pending_restart"
    migrate = next(e[1] for e in h.events if isinstance(e, tuple))
    assert (
        migrate.operation_id,
        migrate.archive_hash,
        migrate.manifest_hash,
        migrate.fencing_token,
    ) == (
        lease.operation_id,
        request[1]["sha256"],
        request[0].candidate.manifest_digest,
        lease.fencing_token,
    )
    h.hold = asyncio.Event()
    service = h.service(2)
    startup = asyncio.create_task(service.boot())
    await asyncio.wait_for(h.reached.wait(), 5)
    try:
        assert not h.registry.snapshot()
        assert (await h.state.status(lease.operation_id))["stage"] == "starting"
    finally:
        h.hold.set()
    [result] = await startup
    assert (
        result.status == "active"
        and h.registry.snapshot()[PLUGIN].receivers[0]["handler"] == "daily"
    )
    assert (await h.state.status(lease.operation_id))["status"] == "succeeded"
    with pytest.raises(ValueError, match="plugin_boot_already_started"):
        await service.boot()
    await service.shutdown()
    assert h.events[-2:] == ["drain", "stop"] and not h.registry.snapshot()


@pytest.mark.parametrize("fault", ["refused", "partial_publication", "commit"])
async def test_registration_and_durable_success_fail_together(storage, monkeypatch, fault):
    h = Harness(*storage)
    lease = await consent(h, await seed_catalog(storage[0]))
    await h.service(1).stage(lease)
    publish = h.registry.publish
    fenced = h.state.fenced
    observed = []

    def try_publish(registrations):
        observed.append("publish")
        if fault == "refused":
            raise PluginValidationError("registry refused")
        publish(registrations)
        if fault == "partial_publication":
            raise PluginValidationError("registry interrupted")

    @asynccontextmanager
    async def checked_fence(*args):
        async with fenced(*args) as (session, owned):
            yield session, owned
            if fault == "commit" and owned.operation.status == "succeeded":
                assert h.registry.snapshot()[PLUGIN].receivers
                observed.append("commit")
                raise OperationalError(None, None, RuntimeError("transaction interrupted"))

    monkeypatch.setattr(h.registry, "publish", try_publish)
    monkeypatch.setattr(h.state, "fenced", checked_fence)
    [result] = await h.service(2).boot()
    assert observed == (["publish", "commit"] if fault == "commit" else ["publish"])
    assert result.status == "failed" and not h.registry.snapshot()
    assert h.events[-2:] == ["drain", "stop"]
    assert (await h.state.status(lease.operation_id))["status"] == "failed"
    async with h.state.sessions() as session:
        plugin = await session.get(InstalledPlugin, PLUGIN)
        assert not plugin.enabled and plugin.state == "failed"
        assert await session.get(PluginActivationSlot, 1) is None


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("start", "worker_start_failed"),
        ("changed_config", "configuration_unavailable"),
        ("missing_secret", "configuration_unavailable"),
        ("settings", "configuration_unavailable"),
    ],
)
async def test_failure_has_no_descriptors_and_private_diagnostics_stay_private(
    storage, fault, code
):
    h = Harness(*storage)
    lease = await consent(h, await seed_catalog(storage[0]))
    await h.service(1).stage(lease)
    h.fail.add(fault)
    h.secret = fault != "missing_secret"
    [result] = await h.service(2).boot()
    assert result.error_code == code and not h.registry.snapshot()
    assert (await h.state.status(lease.operation_id))["error_code"] == code
    async with h.state.sessions() as session:
        row = await session.get(InstalledPlugin, PLUGIN)
        assert not row.enabled and row.state == "failed"
    if fault in ("settings", "missing_secret"):
        assert not any(isinstance(e, str) and e.startswith("start:") for e in h.events)


@pytest.mark.parametrize("stage_first", [False, True])
async def test_safe_mode_skips_all_loading_and_clears_unfinished_activation(storage, stage_first):
    h = Harness(*storage)
    lease = await consent(h, await seed_catalog(storage[0]))
    if stage_first:
        await h.service(1).stage(lease)
    h.events.clear()
    [result] = await h.service(2, safe=True).boot()
    expected = "failed" if stage_first else "cancelled"
    assert result.status == expected and not h.registry.snapshot() and not h.events
    assert (await h.state.status(lease.operation_id))["status"] == expected


async def test_withdraw_before_drain_and_safe_remove_survives_broken_stop(storage):
    h = Harness(*storage)
    first = await installed(h, await seed_catalog(storage[0]))
    h.fail.add("stop")
    h.events.clear()
    remove = replace(disable(PLUGIN), action="remove")
    lease = (await h.state.admit(remove, boot_generation=2)).lease
    result = await first.stage(lease)
    assert result.status == "pending_restart" and h.events == ["drain", "stop"]
    assert not h.registry.snapshot()
    [result] = await h.service(3, safe=True).boot()
    assert result.status == "removed" and h.events == ["drain", "stop", "retire"]
    async with h.state.sessions() as session:
        warning = await session.scalar(select(PluginAudit).where(PluginAudit.result == "warning"))
        assert warning.error_code == "stop_failed"
        assert (await session.get(InstalledPlugin, PLUGIN)).state == "removed"


async def test_failed_drain_requires_restart_before_maintenance(storage):
    h = Harness(*storage)
    first = await installed(h, await seed_catalog(storage[0]))
    h.fail.add("drain")
    h.events.clear()
    lease = (await h.state.admit(disable(PLUGIN), boot_generation=2)).lease
    result = await first.stage(lease)
    assert result.error_code == "drain_failed" and not h.registry.snapshot()
    assert (await first.stage(lease)).error_code == "drain_failed"
    assert h.events == ["drain", "close"]
    assert (await h.service(3, safe=True).boot())[0].status == "pending_restart"
    assert (await h.service(4, safe=True).boot())[0].status == "disabled"
    assert h.events == ["drain", "close"]


@pytest.mark.parametrize(("committed", "uncertain"), [(False, False), (True, False), (False, True)])
async def test_failed_update_only_restores_proven_previous_on_a_later_boot(
    storage, committed, uncertain
):
    h = Harness(*storage)
    release_tuple = await seed_catalog(storage[0])
    active = await installed(h, release_tuple)
    update = await next_release(storage[0], release_tuple[0], "0.1.1", 30, "6")
    lease = await consent(h, update, 2)
    if committed:
        async with h.state.sessions.begin() as session:
            session.add(
                PluginAppliedRevision(
                    plugin_id=PLUGIN,
                    operation_id=lease.operation_id,
                    revision="later",
                    parents=[],
                    path="revisions/later.py",
                    sha256="7" * 64,
                )
            )
    h.fail.add("uncertain" if uncertain else "migrate")
    h.events.clear()
    result = await active.stage(lease)
    assert not h.registry.snapshot() and all(
        not isinstance(e, str) or not e.startswith("start:") for e in h.events
    )
    status = await h.state.status(lease.operation_id)
    assert status["status"] == "failed"
    if uncertain or committed:
        assert (
            result.status == "failed"
            and result.error_code == status["error_code"] == "incompatible_schema"
        )
        assert not await h.service(3).boot()
    else:
        assert result.status == "pending_restart" and status["error_code"] == "migration_failed"
        [ready] = await h.service(3).boot()
        assert (
            ready.status == "active"
            and h.registry.snapshot()[PLUGIN].version == release_tuple[1]["version"]
        )


async def test_startup_failure_restores_previous_only_after_another_host_boot(storage):
    h = Harness(*storage)
    initial = await seed_catalog(storage[0])
    old = await installed(h, initial)
    newer = await next_release(storage[0], initial[0], "0.1.1", 30, "6")
    lease = await consent(h, newer, 2)
    assert (await old.stage(lease)).status == "pending_restart"
    h.fail.add("start")
    h.events.clear()
    [failed] = await h.service(3).boot()
    assert (failed.status, failed.error_code) == ("pending_restart", "worker_start_failed")
    assert "start:0.1.1" in h.events and not h.registry.snapshot()
    assert f"start:{initial[1]['version']}" not in h.events
    h.fail.clear()
    [former] = await h.service(4).boot()
    assert (
        former.status == "active" and h.registry.snapshot()[PLUGIN].version == initial[1]["version"]
    )


async def test_ordinary_boot_checks_current_revocation_before_plugin_import(storage):
    from test_plugin_state import ORIGIN

    from app.models.plugins import PluginCatalogSnapshot

    h = Harness(*storage)
    initial = await seed_catalog(storage[0])
    service = await installed(h, initial)
    await service.shutdown()
    async with h.state.sessions.begin() as session:
        catalog = await session.get(PluginCatalogSnapshot, ORIGIN)
        catalog.security_notices = [
            {
                "plugin_id": PLUGIN,
                "version": initial[1]["version"],
                "sha256": initial[1]["sha256"],
                "state": "revoked",
            }
        ]
    h.events.clear()
    [result] = await h.service(3).boot()
    assert result.status == "failed" and result.error_code == "candidate_invalidated"
    assert not h.events and not h.registry.snapshot()


async def test_core_retries_interrupted_post_restart_retirement_without_loading(storage):
    h = Harness(*storage)
    running = await installed(h, await seed_catalog(storage[0]))
    remove = replace(disable(PLUGIN), action="remove")
    lease = (await h.state.admit(remove, boot_generation=2)).lease
    await running.stage(lease)
    interrupted = await h.state.recover(boot_generation=3)
    await h.state.begin_start(interrupted)
    await h.retire(interrupted)
    h.events.clear()
    [result] = await h.service(4, safe=True).boot()
    assert result.status == "removed" and h.events == ["retire"]
    assert (await h.state.status(lease.operation_id))["status"] == "succeeded"


async def test_retirement_error_is_distinct_and_never_claims_removal(storage):
    h = Harness(*storage)
    running = await installed(h, await seed_catalog(storage[0]))
    remove = replace(disable(PLUGIN), action="remove")
    lease = (await h.state.admit(remove, boot_generation=2)).lease
    await running.stage(lease)
    h.fail.add("retire")
    [result] = await h.service(3, safe=True).boot()
    assert result.status == "failed" and result.error_code == "retirement_failed"
    assert (await h.state.status(lease.operation_id))["error_code"] == "retirement_failed"


async def test_shared_code_lease_defers_retirement_until_new_host_retry(storage):
    h = Harness(*storage)
    running = await installed(h, await seed_catalog(storage[0]))
    remove = replace(disable(PLUGIN), action="remove")
    lease = (await h.state.admit(remove, boot_generation=2)).lease
    await running.stage(lease)
    h.fail.add("in_use")
    [waiting] = await h.service(3, safe=True).boot()
    assert (waiting.status, waiting.error_code) == ("pending_restart", "candidate_in_use")
    assert (await h.state.status(lease.operation_id))["status"] == "running"
    h.fail.clear()
    [done] = await h.service(4, safe=True).boot()
    assert done.status == "removed" and not h.registry.snapshot()


async def test_privileged_runtime_withdraws_without_hooks_and_skips_helper(storage, monkeypatch):
    from app.services.operations import plugin_lifecycle

    h = Harness(*storage)
    initial = await seed_catalog(storage[0])
    running = await installed(h, initial)
    newer = await next_release(storage[0], initial[0], "0.1.1", 30, "6")
    lease = await consent(h, newer, 2)
    h.events.clear()

    async def privileged(session):
        assert session.in_transaction()
        return "schema_owner"

    monkeypatch.setattr(plugin_lifecycle, "database_role_risk", privileged)
    blocked = await running.stage(lease)
    assert (blocked.status, blocked.error_code) == ("failed", "privileged_runtime")
    assert h.events == ["drain", "close"] and not h.registry.snapshot()


@pytest.mark.parametrize("race", ["plugin_not_active", "stale_boot_generation"])
async def test_enumerated_plugin_changed_does_not_skip_next_ready_plugin(
    storage, monkeypatch, race
):
    from app.core.plugin_types import PluginStateError

    h = Harness(*storage)
    initial = await seed_catalog(storage[0])
    running = await installed(h, initial)
    await running.shutdown()
    original = h.state.begin_boot

    async def ids():
        return ("first.gone", PLUGIN)

    async def claim(plugin_id, *, boot_generation, operator=False):
        if plugin_id == "first.gone":
            raise PluginStateError(race)
        return await original(plugin_id, boot_generation=boot_generation)

    monkeypatch.setattr(h.state, "active_ids", ids)
    monkeypatch.setattr(h.state, "begin_boot", claim)
    [ready] = await h.service(3).boot()
    assert ready.plugin_id == PLUGIN and ready.status == "active"


async def test_other_live_boot_owns_recovery_leave_its_lease_and_core_available(storage):
    h = Harness(*storage)
    lease = await consent(h, await seed_catalog(storage[0]), boot=7)
    assert await h.service(7).boot() == ()
    async with h.state.fenced(lease) as (_, owner):
        assert owner.operation.stage == "staged" and owner.slot.fencing_token == lease.fencing_token
    assert not h.events and not h.registry.snapshot()


async def test_interrupted_removal_refuses_pointer_disagreement_before_helper(storage):
    from app.services.operations.plugin_state import ActivePointer

    h = Harness(*storage)
    initial = await seed_catalog(storage[0])
    running = await installed(h, initial)
    request = replace(disable(PLUGIN), action="remove")
    lease = (await h.state.admit(request, boot_generation=2)).lease
    await running.stage(lease)
    interrupted = await h.state.recover(boot_generation=3)
    await h.state.begin_start(interrupted)
    h.state.pointers.write(PLUGIN, ActivePointer(lease.generation, initial[1]["sha256"]))
    h.events.clear()
    [blocked] = await h.service(4, safe=True).boot()
    assert blocked.error_code == "pointer_conflict" and not h.events
    assert (await h.state.status(lease.operation_id))["status"] == "failed"


async def test_missing_recorded_update_withdraws_old_real_registry_before_quarantine(storage):
    h = Harness(*storage)
    initial = await seed_catalog(storage[0])
    running = await installed(h, initial)
    new, _, _ = await next_release(storage[0], initial[0], "0.1.1", 30, "6")
    lease = (await h.state.admit(new, boot_generation=2)).lease
    assert h.registry.snapshot()[PLUGIN].receivers
    h.events.clear()
    result = await running.stage(lease)
    assert (result.status, result.error_code) == ("failed", "candidate_invalidated")
    assert not h.registry.snapshot() and h.events == ["drain", "close"]
    assert (await h.state.status(lease.operation_id))["status"] == "failed"


async def test_cancellation_after_start_keeps_private_work_owned_and_marker_recoverable(
    storage, monkeypatch
):
    h = Harness(*storage)
    initial = await seed_catalog(storage[0])
    lease = await consent(h, initial)
    await h.service(1).stage(lease)
    ready = asyncio.Event()
    draining = asyncio.Event()
    release = asyncio.Event()

    async def hold_commit(*args, publish):
        publish()
        assert h.registry.snapshot()[PLUGIN].receivers
        ready.set()
        await asyncio.Future()

    async def controlled_drain(plugin):
        assert plugin not in h.registry.snapshot()
        draining.set()
        await release.wait()
        h.events.append("drained private")

    monkeypatch.setattr(h.state, "finish_ready", hold_commit)
    machine = h.service(2)
    monkeypatch.setattr(machine, "drain", controlled_drain)
    startup = asyncio.create_task(machine.boot())
    await asyncio.wait_for(ready.wait(), 5)
    startup.cancel()
    await asyncio.wait_for(draining.wait(), 5)
    startup.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(startup, 5)
    assert h.events[-2:] == ["drained private", "stop"] and not h.registry.snapshot()
    assert (await h.state.status(lease.operation_id))["stage"] == "starting"
    assert await h.service(3, safe=True).boot() == ()
    assert (await h.state.status(lease.operation_id))["error_code"] == "interrupted_start"


async def test_partial_restore_newer_pointer_is_preserved_and_older_slot_released(storage):
    from app.services.operations.plugin_state import ActivePointer

    h = Harness(*storage)
    initial = await seed_catalog(storage[0])
    running = await installed(h, initial)
    first = (
        await h.state.admit(replace(disable(PLUGIN), action="remove"), boot_generation=2)
    ).lease
    await running.stage(first)
    interrupted = await h.state.recover(boot_generation=3)
    await h.state.begin_start(interrupted)
    ahead = ActivePointer(first.generation + 2, initial[1]["sha256"])
    h.state.pointers.write(PLUGIN, ahead)
    h.events.clear()
    [blocked] = await h.service(4, safe=True).boot()
    assert (blocked.status, blocked.error_code) == ("failed", "pointer_conflict")
    assert not h.events and not h.registry.snapshot() and h.state.pointers.read(PLUGIN) == ahead
    async with h.state.sessions() as session:
        assert await session.get(PluginActivationSlot, 1) is None
        plugin = await session.get(InstalledPlugin, PLUGIN)
        assert not plugin.enabled and plugin.state == "failed"
    unrelated = await h.state.admit(disable("example.weekly", "unrelated"), boot_generation=4)
    assert unrelated.lease is not None and unrelated.lease.operation_id != first.operation_id


async def test_safe_restart_cancels_unmigrated_update_and_retains_prior_ready_release(storage):
    h = Harness(*storage)
    initial = await seed_catalog(storage[0])
    running = await installed(h, initial)
    newer = await next_release(storage[0], initial[0], "0.1.1", 30, "6")
    lease = await consent(h, newer, boot=2)
    await running.shutdown()
    h.events.clear()
    [cancelled] = await h.service(3, safe=True).boot()
    assert cancelled.status == "cancelled" and not h.registry.snapshot() and not h.events
    assert (await h.state.status(lease.operation_id))["status"] == "cancelled"
    [ready] = await h.service(4).boot()
    assert ready.status == "active"
    assert h.registry.snapshot()[PLUGIN].version == initial[1]["version"]
    assert "start:0.1.1" not in h.events
