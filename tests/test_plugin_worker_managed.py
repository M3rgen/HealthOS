"""Exercise lifecycle failures through the production application and real workers."""

import asyncio
import os
import sys
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from support.loop_clock import advance_loop_clock
from support.plugin_lifecycle_worker import WorkerSignal
from support.plugin_managed_releases import (
    OTHER,
    PRIVATE,
    install_pair,
    manifest,
    request_for,
    source,
    write_release,
)
from test_plugin_composition import UI_TOKEN, application
from test_plugin_state import (
    ACTOR,
    PLUGIN,
    snapshot_for,
)
from test_plugin_state import storage as storage

from app.core.plugin_sdk import ReadWindow, SyncEvent
from app.core.plugin_types import (
    PluginStateError,
)
from app.models.plugins import InstalledPlugin, PluginAudit, PluginEventCursor, PluginEventDelivery
from app.plugin_dispatch_adapters import WorkerDispatcher
from app.plugin_runtime import build_plugin_host
from app.services.operations.plugin_process import SHUTDOWN_SECONDS, PluginProcess
from app.services.operations.plugin_state import (
    ActivationRequest,
    ActivePointer,
    DatabaseCatalogStore,
)
from app.services.operations.plugin_worker_loader import WorkerLoader
from scripts.plugin_migration_worker import unseal_directories

# Longer than the 10 s wait for the callback's entry signal, so the budget cannot expire first.
TIMEOUT_BUDGET = 11


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://localhost",
        headers={"Authorization": f"Bearer {UI_TOKEN}"},
    )


async def pid(browser, owner):
    response = await browser.get(f"/api/plugins/{owner}/status")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {"pid": body["pid"], "heavy_modules": False, "database_environment": False}
    assert body["pid"] != os.getpid()
    return body["pid"]


async def installed(sessions, owner=PLUGIN):
    async with sessions() as session:
        return await session.get(InstalledPlugin, owner)


@pytest.fixture
def sessions(spawns, storage):
    return storage[0]


@pytest.fixture
def spawns(monkeypatch):
    workers = []
    baseline = len(os.listdir("/dev/fd"))
    start = PluginProcess.start

    async def track(*args, **kwargs):
        worker = await start(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(PluginProcess, "start", track)
    yield workers
    assert all(worker.returncode is not None for worker in workers)
    for worker in workers:
        with pytest.raises(ChildProcessError):
            os.waitpid(worker.pid, os.WNOHANG)
    assert len(os.listdir("/dev/fd")) == baseline


@pytest.mark.parametrize(
    ("action", "code"),
    [
        ("exit", "worker_crashed"),
        ("cpu", "worker_timeout"),
        ("work", "worker_timeout"),
        pytest.param(
            "memory",
            "worker_limit",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_AS applies on Linux"),
        ),
    ],
)
async def test_worker_failure_isolated_until_verified_reenable(
    sessions, tmp_path, monkeypatch, spawns, caplog, action, code
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, scheduler=True)
    host = app.state.runtime.plugins
    # The budget runs from admission, so it also covers the CALL up to the callback's entry
    # signal and, for memory, the allocation up to the address-space limit. Outlast the 10 s
    # entry wait; a deadline that should end the call is run out by the loop clock below.
    host.runtime.budgets = replace(host.runtime.budgets, callback_seconds=TIMEOUT_BUDGET)
    failed = asyncio.Event()
    persist = host.lifecycle.state.fail_worker

    async def observe(*args):
        await persist(*args)
        failed.set()

    monkeypatch.setattr(host.lifecycle.state, "fail_worker", observe)
    try:
        with WorkerSignal(tmp_path / "entry") as entry:
            snapshot, doc = await install_pair(
                app,
                tmp_path,
                first=source(ENTERED=str(entry.path)),
                second=source(),
            )
            async with app.router.lifespan_context(app), client(app) as browser:
                broken = await pid(browser, PLUGIN)
                other = await pid(browser, OTHER)
                assert broken != other and len(spawns) == 2
                for owner in (PLUGIN, OTHER):
                    worker = await host.active_plugin(owner)
                    dispatcher = worker.registrations.dispatch
                    assert isinstance(dispatcher, WorkerDispatcher)
                    assert (
                        dispatcher.worker is worker
                        and dispatcher.generation == worker.record.generation
                    )
                private = await browser.get(f"/api/plugins/{PLUGIN}/fault/ordinary")
                assert private.status_code == 500 and PRIVATE not in private.text
                assert await pid(browser, PLUGIN) == broken
                async with asyncio.TaskGroup() as tasks:
                    started = asyncio.get_running_loop().time()
                    fault = tasks.create_task(browser.get(f"/api/plugins/{PLUGIN}/fault/{action}"))
                    assert await entry.read() == b"call"
                    assert await pid(browser, OTHER) == other
                    assert (await browser.get("/health/live")).status_code == 200
                    if code == "worker_timeout":
                        # Only the host's deadline ends a spinning or blocked callback.
                        loop = asyncio.get_running_loop()
                        advance_loop_clock(max(0.0, started + TIMEOUT_BUDGET - loop.time()))
                assert fault.result().status_code in (503, 504)
                await asyncio.wait_for(failed.wait(), 10)
                row = await installed(sessions)
                assert (row.state, row.enabled, row.error_code) == ("failed", False, code)
                assert PLUGIN not in host.registry.snapshot() and len(spawns) == 2
                assert await pid(browser, OTHER) == other
                assert (await browser.get("/health/live")).status_code == 200
                assert PRIVATE not in caplog.text
                scheduler = app.state.runtime.scheduler
                assert scheduler.get_job(f"plugin:{PLUGIN}:refresh") is None
                assert scheduler.get_job(f"plugin:{OTHER}:refresh") is not None
                release = doc["plugins"][0]["releases"][0]
                raw = manifest(release, PLUGIN)
                request = request_for(snapshot, PLUGIN, release, raw, action="enable", key="retry")
                lease = (await host.lifecycle.state.admit(request, boot_generation=3)).lease
                await host.lifecycle.state.record_release(lease, release, raw, checker_version="1")
                host.lifecycle.migrate = AsyncMock(return_value=())
                assert (await host.lifecycle.stage(lease)).status == "pending_restart"
            next_app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, generation=4)
            async with next_app.router.lifespan_context(next_app), client(next_app) as browser:
                assert await pid(browser, PLUGIN) != broken
                assert (await installed(sessions)).error_code is None
                async with sessions() as session:
                    audits = list(
                        await session.scalars(
                            select(PluginAudit).where(
                                PluginAudit.plugin_id == PLUGIN,
                                PluginAudit.action == "worker",
                            )
                        )
                    )
                    assert [(audit.result, audit.error_code) for audit in audits] == [
                        ("failed", code)
                    ]
    finally:
        unseal_directories(tmp_path / "code")


async def test_start_hard_deadline_keeps_serial_boot_moving(
    sessions, tmp_path, monkeypatch, spawns
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    assert host.runtime.budgets.startup_seconds == 30
    host.runtime.budgets = replace(host.runtime.budgets, startup_seconds=2)
    try:
        with WorkerSignal(tmp_path / "order") as order:
            await install_pair(
                app,
                tmp_path,
                first=source(STARTED=str(order.path), BLOCKED_START=True),
                second=source(STARTED=str(order.path)),
            )
            loop = asyncio.get_running_loop()
            began = loop.time()
            async with app.router.lifespan_context(app), client(app) as browser:
                assert await order.read() == b"startstart"
                assert loop.time() - began < 6
                assert spawns[0].returncode is not None and spawns[1].returncode is None
                row = await installed(sessions)
                assert (row.state, row.error_code) == ("failed", "worker_timeout")
                assert await pid(browser, OTHER) == spawns[1].pid
    finally:
        unseal_directories(tmp_path / "code")


async def test_cooperative_cancel_and_cli_use_the_same_worker_ownership(
    sessions,
    tmp_path,
    monkeypatch,
    spawns,
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    try:
        with (
            WorkerSignal(tmp_path / "entered") as entry,
            WorkerSignal(tmp_path / "cancelled") as end,
        ):
            await install_pair(
                app,
                tmp_path,
                first=source(ENTERED=str(entry.path), CANCELLED=str(end.path)),
                second=source(),
            )
            async with app.router.lifespan_context(app), client(app) as browser:
                original = await pid(browser, PLUGIN)
                rpc = asyncio.create_task(browser.get(f"/api/plugins/{PLUGIN}/fault/cancel"))
                assert await entry.read() == b"call"
                rpc.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await rpc
                assert await end.read() == b"cancelled"
                assert await pid(browser, PLUGIN) == original
                cli = build_plugin_host(app.state.settings, sessions)
                try:
                    with pytest.raises(PluginStateError, match="^worker_in_use$"):
                        await cli.load_operator(PLUGIN)
                    assert len(spawns) == 2
                finally:
                    await cli.shutdown()
            cli = build_plugin_host(app.state.settings, sessions)
            await cli.load_operator(PLUGIN)
            try:
                local = await cli.active_plugin(PLUGIN)
                assert local.process.pid != original and len(spawns) == 3
            finally:
                await cli.shutdown()
    finally:
        unseal_directories(tmp_path / "code")


@pytest.mark.parametrize("outer_budget", [2.5, None], ids=["outer", "ten-seconds"])
async def test_parallel_stop_shares_outer_budget_and_records_unacknowledged_stop(
    sessions,
    tmp_path,
    monkeypatch,
    spawns,
    outer_budget,
):
    assert SHUTDOWN_SECONDS == 10
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    monkeypatch.setattr(host.supervisor, "shutdown_remaining", lambda: outer_budget)
    try:
        with WorkerSignal(tmp_path / "first") as first, WorkerSignal(tmp_path / "second") as second:
            await install_pair(
                app,
                tmp_path,
                first=source(STOPPED=str(first.path), BLOCKED_STOP=True),
                second=source(STOPPED=str(second.path), BLOCKED_STOP=True),
            )
            async with app.router.lifespan_context(app), client(app) as browser:
                assert await pid(browser, PLUGIN) != await pid(browser, OTHER)
                began = asyncio.get_running_loop().time()
                async with asyncio.TaskGroup() as group:
                    one = group.create_task(first.read())
                    two = group.create_task(second.read())
                    group.create_task(host.shutdown())
                    assert await one == b"stop"
                    assert await two == b"stop"
                    assert all(worker.returncode is None for worker in spawns)
                assert asyncio.get_running_loop().time() - began < (
                    outer_budget or SHUTDOWN_SECONDS
                )
                assert all(worker.returncode is not None for worker in spawns)
            async with sessions() as session:
                warnings = list(
                    await session.scalars(
                        select(PluginAudit.error_code).where(PluginAudit.result == "warning")
                    )
                )
                assert warnings == ["stop_failed", "stop_failed"]
    finally:
        unseal_directories(tmp_path / "code")


def test_production_has_one_loader_and_no_worker_mode_setting():
    app = Path(__file__).resolve().parents[1] / "app"
    composition = [
        app / name
        for name in (
            "main.py",
            "plugin_runtime.py",
            "plugin_context.py",
            "plugin_development_runtime.py",
            "cli/plugin_host.py",
            "services/operations/plugin_lifecycle.py",
        )
    ]
    for path in composition:
        code = path.read_text()
        assert "InProcessDispatch" not in code
        assert "PluginLoader" not in code
        assert "setup_plugin(" not in code
    settings = (app / "core/config.py").read_text().casefold()
    assert "plugin_worker" not in settings and "in_process" not in settings
    assert not hasattr(WorkerLoader, "verified_modules")


async def stage_same_release(host, snapshot, release, *, action, key):
    raw = manifest(release, PLUGIN)
    request = request_for(snapshot, PLUGIN, release, raw, action=action, key=key)
    lease = (await host.lifecycle.state.admit(request, boot_generation=3)).lease
    await host.lifecycle.state.record_release(lease, release, raw, checker_version="1")
    host.lifecycle.migrate = AsyncMock(return_value=())
    assert (await host.lifecycle.stage(lease)).status == "pending_restart"


async def test_delayed_fault_cas_cannot_disable_a_new_worker_for_the_same_digest(
    sessions,
    tmp_path,
    monkeypatch,
    spawns,
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    entered, release_failure, persisted = (asyncio.Event() for _ in range(3))
    persist = host.lifecycle.state.fail_worker

    async def delayed(*args):
        entered.set()
        await release_failure.wait()
        await persist(*args)
        persisted.set()

    monkeypatch.setattr(host.lifecycle.state, "fail_worker", delayed)
    try:
        snapshot, doc = await install_pair(app, tmp_path, first=source(), second=source())
        release = doc["plugins"][0]["releases"][0]
        async with app.router.lifespan_context(app), client(app) as browser:
            old_pid = await pid(browser, PLUGIN)
            response = await asyncio.create_task(browser.get(f"/api/plugins/{PLUGIN}/fault/exit"))
            assert response.status_code == 503
            await asyncio.wait_for(entered.wait(), 5)
            try:
                # The old process is fully collected while only its durable write is held.
                assert spawns[0].returncode is not None and PLUGIN not in host.registry.snapshot()
                await stage_same_release(host, snapshot, release, action="enable", key="new-owner")
                next_app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, generation=4)
                async with next_app.router.lifespan_context(next_app), client(next_app) as new:
                    assert await pid(new, PLUGIN) != old_pid
                    release_failure.set()
                    await asyncio.wait_for(persisted.wait(), 5)
                    row = await installed(sessions)
                    assert row.state == "active" and row.enabled and row.error_code is None
                    assert row.generation == 2
            finally:
                release_failure.set()
    finally:
        unseal_directories(tmp_path / "code")


async def test_transient_worker_failure_write_is_retried_without_running_the_callback_again(
    sessions,
    tmp_path,
    monkeypatch,
    spawns,
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, scheduler=True)
    host = app.state.runtime.plugins
    persist = host.lifecycle.state.fail_worker
    attempts = []
    reconciled = asyncio.Event()

    async def transient(lease, record, code):
        attempts.append((lease, record, code))
        if len(attempts) <= 4:
            raise OperationalError(None, None, RuntimeError(PRIVATE))
        await persist(lease, record, code)
        reconciled.set()

    monkeypatch.setattr(host.lifecycle.state, "fail_worker", transient)
    try:
        await install_pair(app, tmp_path, first=source(), second=source())
        async with app.router.lifespan_context(app), client(app) as browser:
            assert await pid(browser, PLUGIN) == spawns[0].pid
            response = await asyncio.create_task(browser.get(f"/api/plugins/{PLUGIN}/fault/exit"))
            assert response.status_code == 503
            (watcher,) = host.lifecycle.failures.tasks - {
                run.watch for run in host.lifecycle._loaded.values()
            }
            await asyncio.wait_for(asyncio.shield(watcher), 5)
            assert len(attempts) == 4
            assert PLUGIN not in host.registry.snapshot() and len(spawns) == 2
            assert (await installed(sessions)).state == "active"
            maintenance = app.state.runtime.scheduler.get_job("plugin-core:maintenance")
            await maintenance.func()
            assert reconciled.is_set() and all(attempt == attempts[0] for attempt in attempts)
            assert (await installed(sessions)).error_code == "worker_crashed"
    finally:
        unseal_directories(tmp_path / "code")


async def consent_update(host, app, root, snapshot, doc, text):
    doc = deepcopy(doc)
    doc["generation"] += 1
    rel = deepcopy(doc["plugins"][0]["releases"][0])
    rel.update(version="0.1.1", tag="v0.1.1", sha256="d" * 64, commit="d" * 40)
    doc["plugins"][0]["releases"].insert(0, rel)
    next_snapshot, data = snapshot_for(doc, snapshot.verified_at)
    await DatabaseCatalogStore(host.sessions).accept(next_snapshot, data, previous=snapshot)
    raw = manifest(rel, PLUGIN)
    write_release(app, root, rel, raw, text)
    request = request_for(next_snapshot, PLUGIN, rel, raw, action="update", key="update-release")
    lease = (await host.lifecycle.state.admit(request, boot_generation=3)).lease
    await host.lifecycle.state.record_release(lease, rel, raw, checker_version="1")
    host.lifecycle.migrate = AsyncMock(return_value=())
    return lease


@pytest.mark.parametrize("action", ["disable", "update"])
async def test_maintenance_withdraws_then_cancels_a_live_call(
    sessions,
    tmp_path,
    monkeypatch,
    spawns,
    action,
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    try:
        with (
            WorkerSignal(tmp_path / "entered") as entry,
            WorkerSignal(tmp_path / "cancelled") as cancelled,
            WorkerSignal(tmp_path / "stopped") as stopped,
        ):
            snapshot, doc = await install_pair(
                app,
                tmp_path,
                first=source(
                    ENTERED=str(entry.path),
                    CANCELLED=str(cancelled.path),
                    STOPPED=str(stopped.path),
                ),
                second=source(),
            )
            async with app.router.lifespan_context(app), client(app) as browser:
                original = await pid(browser, PLUGIN)
                other = await pid(browser, OTHER)
                call = asyncio.create_task(browser.get(f"/api/plugins/{PLUGIN}/fault/cancel"))
                try:
                    assert await entry.read() == b"call"
                    if action == "disable":
                        request = ActivationRequest(
                            PLUGIN,
                            "disable",
                            ACTOR,
                            "operator",
                            "disable",
                            "e" * 64,
                        )
                        lease = (await host.lifecycle.state.admit(request, boot_generation=3)).lease
                    else:
                        lease = await consent_update(host, app, tmp_path, snapshot, doc, source())
                    assert (await host.lifecycle.stage(lease)).status == "pending_restart"
                    assert await cancelled.read() == b"cancelled"
                    assert await stopped.read() == b"stop"
                    assert spawns[0].pid == original and spawns[0].returncode == 0
                    assert (await browser.get(f"/api/plugins/{PLUGIN}/status")).status_code == 404
                    assert await pid(browser, OTHER) == other
                finally:
                    if not call.done():
                        call.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await call
            next_app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, generation=4)
            async with next_app.router.lifespan_context(next_app), client(next_app) as browser:
                if action == "update":
                    assert await pid(browser, PLUGIN) != original
                    assert (await installed(sessions)).current_version == "0.1.1"
                else:
                    assert (await installed(sessions)).state == "disabled"
                    assert (await browser.get(f"/api/plugins/{PLUGIN}/status")).status_code == 404
    finally:
        unseal_directories(tmp_path / "code")


@pytest.mark.parametrize("compatible", [False, True])
async def test_failed_update_is_collected_before_a_verified_previous_worker_can_start(
    sessions,
    tmp_path,
    monkeypatch,
    spawns,
    compatible,
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    try:
        with (
            WorkerSignal(tmp_path / "starts") as started,
            WorkerSignal(tmp_path / "resume") as resume,
        ):
            snapshot, doc = await install_pair(app, tmp_path, first=source(), second=source())
            async with app.router.lifespan_context(app), client(app) as browser:
                original = await pid(browser, PLUGIN)
                candidate = source(
                    REFUSE_START=True, STARTED=str(started.path), RESUME=str(resume.path)
                )
                lease = await consent_update(host, app, tmp_path, snapshot, doc, candidate)
                assert (await host.lifecycle.stage(lease)).status == "pending_restart"
            next_app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, generation=4)
            next_host = next_app.state.runtime.plugins
            async with asyncio.TaskGroup() as tasks:
                boot = tasks.create_task(next_host.boot())
                assert await started.read() == b"start"
                foreign = ActivePointer(10, None)
                if not compatible:
                    next_host.lifecycle.state.pointers.write(PLUGIN, foreign)
                os.write(resume.fd, b"x")
            try:
                assert spawns[2].returncode is not None
                assert PLUGIN not in next_host.registry.snapshot()
                result = boot.result()[0]
                if compatible:
                    assert (result.status, result.error_code) == (
                        "pending_restart",
                        "worker_start_failed",
                    )
                else:
                    assert (result.status, result.error_code) == ("failed", "pointer_conflict")
                    assert next_host.lifecycle.state.pointers.read(PLUGIN) == foreign
            finally:
                await next_host.shutdown()
            fresh_app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, generation=5)
            async with fresh_app.router.lifespan_context(fresh_app), client(fresh_app) as browser:
                if compatible:
                    assert await pid(browser, PLUGIN) not in {original, spawns[2].pid}
                    assert (await installed(sessions)).current_version == "0.1.0"
                else:
                    assert (await installed(sessions)).state == "failed"
                    assert (await browser.get(f"/api/plugins/{PLUGIN}/status")).status_code == 404
    finally:
        unseal_directories(tmp_path / "code")


async def test_disabled_event_receipts_are_settled_without_dispatching_plugin_code(
    sessions,
    tmp_path,
    monkeypatch,
    spawns,
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, scheduler=True)
    host = app.state.runtime.plugins
    begin = datetime(2006, 1, 7, tzinfo=UTC)
    notice = SyncEvent(
        str(uuid4()), "synthetic", ReadWindow(begin, begin + timedelta(days=1)), {"records": 1}
    )
    try:
        await install_pair(app, tmp_path, first=source(), second=source())
        async with app.router.lifespan_context(app), client(app) as browser:
            scheduler = app.state.runtime.scheduler
            scheduler.pause()
            async with sessions.begin() as session:
                assert await host.events.record(session, notice) == "accepted"
            watcher = host.lifecycle._loaded[PLUGIN].watch
            response = await asyncio.create_task(browser.get(f"/api/plugins/{PLUGIN}/fault/exit"))
            assert response.status_code == 503
            await asyncio.wait_for(asyncio.shield(watcher), 5)
            await scheduler.get_job("plugin-core:maintenance").func()
            async with sessions() as session:
                broken = await session.get(
                    PluginEventDelivery, (notice.id, PLUGIN, "sync-completed")
                )
                healthy = await session.get(
                    PluginEventDelivery, (notice.id, OTHER, "sync-completed")
                )
                cursor = await session.get(PluginEventCursor, (PLUGIN, "sync-completed"))
                assert (broken.status, healthy.status) == ("skipped", "pending")
                assert cursor.last_skipped_id == notice.id and cursor.skipped == 1
            assert len(spawns) == 2
    finally:
        unseal_directories(tmp_path / "code")
