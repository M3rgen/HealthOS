"""Exercise the host composition paths that cross the CLI, process and DB lifetimes."""

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, select

from app.cli.plugin_operator import CoreRecovery
from app.core.config import Settings
from app.core.plugin_dispatch_errors import WorkerUnavailable
from app.core.plugin_sdk import SqlError
from app.core.plugin_types import DEFAULT_BUDGETS, PluginStateError
from app.models.plugins import InstalledPlugin, PluginActivationSlot, PluginOperation
from app.plugin_context import Database, HostLoader
from app.plugin_dispatch_adapters import worker_dispatch
from app.plugin_runtime import build_plugin_host
from app.services.operations.plugin_restart import ManagedSupervisor
from app.services.operations.plugin_state import ActivePointer, PluginStateStore
from app.services.operations.plugin_worker_loader import WorkerLoader
from app.services.synchronization.plugin_runtime import PluginRuntimeError
from tests.test_plugin_state import PLUGIN, activate_release, seed_catalog
from tests.test_plugin_state import storage as storage


def host_settings(tmp_path):
    return Settings(
        _env_file=None,
        app_env="test",
        healthos_plugin_registry="off",
        healthos_plugin_state_dir=tmp_path / "state",
        healthos_plugin_secrets_dir=tmp_path / "secrets",
        healthos_plugin_code_dir=tmp_path / "code",
    )


async def test_unmanaged_web_start_does_not_claim_or_import_installed_release(storage, tmp_path):
    sessions, pointers = storage
    state = PluginStateStore(sessions, pointers)
    await activate_release(state, *await seed_catalog(sessions), boot=8)
    host = build_plugin_host(host_settings(tmp_path), sessions, supervisor=ManagedSupervisor(None))
    host.lifecycle.state = state
    host.lifecycle.loader.start = AsyncMock(side_effect=AssertionError("unexpected import"))
    async with sessions() as db:
        before = await db.scalar(select(func.count()).select_from(PluginOperation))
    assert await host.boot() == ()
    host.lifecycle.loader.start.assert_not_awaited()
    assert not host.registry.snapshot()
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(PluginOperation)) == before
        assert (await db.get(InstalledPlugin, PLUGIN)).state == "active"


async def test_offline_repair_uses_recorded_boot_without_stealing_newer_slot(storage, tmp_path):
    sessions, pointers = storage
    host = build_plugin_host(host_settings(tmp_path), sessions, safe_mode=True)
    host.lifecycle.state = PluginStateStore(sessions, pointers)
    await activate_release(host.lifecycle.state, *await seed_catalog(sessions), boot=8)
    before = await host.lifecycle.state.ready_release(PLUGIN)
    assert before is not None
    recovery = CoreRecovery(host.lifecycle)
    result = await recovery.apply(PLUGIN, "disable")
    assert result["status"] == "pending_restart"
    assert await host.lifecycle.state.ready_release(PLUGIN) is None
    with pytest.raises(PluginStateError, match="activation_busy"):
        await recovery.apply(PLUGIN, "remove")
    async with sessions() as db:
        slot = await db.get(PluginActivationSlot, 1)
        assert slot.operation_id == result["operation_id"]
        assert slot.boot_generation == 9


async def test_local_operator_cross_checks_current_pointer_before_any_import(storage):
    sessions, pointers = storage
    state = PluginStateStore(sessions, pointers)
    await activate_release(state, *await seed_catalog(sessions), boot=4)
    record = await state.ready_release(PLUGIN)
    assert record is not None and record.receiver_owner
    pointers.write(PLUGIN, ActivePointer(record.generation + 1, record.archive_sha256))
    with pytest.raises(PluginStateError, match="pointer_conflict"):
        await state.ready_release(PLUGIN)


async def test_readonly_transaction_refuses_mutation_then_releases_connection(storage):
    sessions, _ = storage
    db = Database(sessions, PLUGIN, readonly=True)
    async with db.transaction() as tx:
        result = await tx.execute("SELECT 42 AS fixture", {})
        assert result.scalar_one() == 42
        assert result.columns == ("fixture",) and result.rows == ((42,),)
        copied = result.all()
        copied.clear()
        assert result.all() == [(42,)]
        for statement in ("SELECT 1 AS a, 2 AS b", "SELECT 1 AS a WHERE 1=0"):
            with pytest.raises(SqlError, match="^sql_expected_one_scalar$"):
                (await tx.execute(statement, {})).scalar_one()
    with pytest.raises(ValueError, match="transaction_closed"):
        await tx.execute("SELECT 1", {})
    async with sessions.begin() as session:
        await session.connection()
    with pytest.raises(SqlError, match="^transaction_readonly$"):
        async with db.transaction() as readonly:
            await readonly.execute("UPDATE installed_plugins SET enabled = false", {})
    async with replace(db, readonly=False).transaction() as writable:
        await writable.execute("UPDATE installed_plugins SET enabled = false", {})


async def test_session_and_supervisor_capability_precede_admission(storage, tmp_path):
    sessions, _ = storage
    supervisor = Mock()
    restart_sessions = Mock()
    host = build_plugin_host(
        host_settings(tmp_path), sessions, supervisor=supervisor, restart_sessions=restart_sessions
    )
    host.lifecycle.state.admit = AsyncMock(side_effect=AssertionError("unexpected admission"))
    restart_sessions.sessions.remaining_for_digest.return_value = 0
    for operation in ("disable", "install"):
        with pytest.raises(ValueError, match="unsupported_runtime"):
            await host.management.activate(PLUGIN, operation, "bearer-actor", "click", None)
    host.lifecycle.state.admit.assert_not_awaited()
    supervisor.activation_supported.assert_not_called()


async def test_expired_startup_closes_release_and_registered_resources(tmp_path, monkeypatch):
    @asynccontextmanager
    async def expires(owner):
        yield SimpleNamespace(deadline=1)
        raise PluginRuntimeError("callback_timeout")

    aborted = AsyncMock()
    loaded = SimpleNamespace(abort=aborted)
    monkeypatch.setattr(WorkerLoader, "start", AsyncMock(return_value=loaded))
    runtime = SimpleNamespace(startup=expires, budgets=DEFAULT_BUDGETS)
    loader = HostLoader(tmp_path, 10002, "1.2.3", runtime=runtime, dispatch_factory=worker_dispatch)
    with pytest.raises(WorkerUnavailable, match="^worker_timeout$"):
        await loader.start(SimpleNamespace(plugin_id=PLUGIN), None, None, approved=None)
    aborted.assert_awaited_once()
