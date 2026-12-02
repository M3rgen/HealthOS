"""Verify managed shutdown with real serving and worker processes."""

import asyncio
import os
import signal
import sys
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.plugin_lifecycle_worker import WorkerSignal
from support.plugin_managed_releases import OTHER, install_pair, source
from test_plugin_composition import UI_TOKEN, application
from test_plugin_state import PLUGIN
from test_plugin_state import storage as storage
from test_plugin_worker_managed import client, consent_update, installed, pid

from app.cli.plugin_supervisor import locked_ledger, supervise
from app.models.plugins import PluginActivationSlot, PluginAudit
from app.services.operations.plugin_process import PluginProcess
from app.services.operations.plugin_restart import CHANNEL_ENV, ManagedSupervisor
from scripts.plugin_migration_worker import unseal_directories

_TEST_DIRECTORY = str(Path(__file__).resolve().parent)


@pytest.fixture
def sessions(storage):
    return storage[0]


@pytest.fixture
def spawns(monkeypatch):
    workers = []
    start = PluginProcess.start

    async def track(*args, **kwargs):
        worker = await start(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(PluginProcess, "start", track)
    return workers


async def _wait_file(path, process=None):
    async with asyncio.timeout(30):
        while not path.exists():
            if process:
                assert process.returncode is None
            await asyncio.sleep(0.025)


async def _serve(root):
    from support.sqlite_database import install

    install()
    engine = create_async_engine(f"sqlite+aiosqlite:///{root / 'state.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with pytest.MonkeyPatch.context() as patch:
            app = application(patch, sessions, root, ui=UI_TOKEN)
            host = app.state.runtime.plugins
            host.supervisor = ManagedSupervisor(int(os.environ[CHANNEL_ENV]))
            server = uvicorn.Server(
                uvicorn.Config(
                    app, host="localhost", port=0, log_level="critical", timeout_graceful_shutdown=5
                )
            )
            async with asyncio.TaskGroup() as group:
                running = group.create_task(server.serve())
                while not server.started:
                    assert not running.done()
                    await asyncio.sleep(0.025)
                generation = host.boot_info.generation
                async with client(app) as browser:
                    published = [
                        owner
                        for owner in (PLUGIN, OTHER)
                        if (await browser.get(f"/api/plugins/{owner}/status")).status_code == 200
                    ]
                (root / f"ready-{generation}").write_text("\n".join(published))
                if generation == 3 and (root / "planned").exists():
                    await _wait_file(root / "restart")
                    await asyncio.to_thread(host.supervisor.restart, uuid4(), generation)
    finally:
        await engine.dispose()


def _command(mode, root):
    return (sys.executable, "-m", "tests.test_plugin_worker_shutdown", mode, str(root))


async def _start_supervisor(root):
    return await asyncio.create_subprocess_exec(
        *_command("supervise", root),
        env={**os.environ, "PYTHONPATH": _TEST_DIRECTORY},
    )


async def _stop_supervisor(process):
    if process.returncode is None:
        process.send_signal(signal.SIGTERM)
    try:
        assert await asyncio.wait_for(process.wait(), 20) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.parametrize("planned", [False, True], ids=["term", "restart"])
async def test_supervisor_drains_workers_and_next_boot_publishes_both(
    sessions,
    monkeypatch,
    tmp_path,
    planned,
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    markers = [tmp_path / name for name in ("first-stop", "second-stop")]
    try:
        await install_pair(
            app,
            tmp_path,
            first=source(STOPPED=str(markers[0])),
            second=source(STOPPED=str(markers[1])),
        )
        with locked_ledger(tmp_path / "state") as ledger:
            ledger.begin()
            ledger.begin()
        if planned:
            (tmp_path / "planned").touch()
        supervisor = await _start_supervisor(tmp_path)
        try:
            ready = tmp_path / "ready-3"
            await _wait_file(ready, supervisor)
            assert ready.read_text().splitlines() == [PLUGIN, OTHER]
            if planned:
                (tmp_path / "restart").touch()
                await _wait_file(tmp_path / "ready-4", supervisor)
            else:
                await _stop_supervisor(supervisor)
            assert all(marker.exists() for marker in markers)
            for owner in (PLUGIN, OTHER):
                row = await installed(sessions, owner)
                assert (row.state, row.enabled, row.error_code) == ("active", True, None)
        finally:
            await _stop_supervisor(supervisor)
        if not planned:
            supervisor = await _start_supervisor(tmp_path)
        try:
            ready = tmp_path / "ready-4"
            await _wait_file(ready, supervisor)
            assert ready.read_text().splitlines() == [PLUGIN, OTHER]
        finally:
            await _stop_supervisor(supervisor)
    finally:
        unseal_directories(tmp_path / "code")


async def test_shutdown_stops_sibling_before_migration_returns(sessions, monkeypatch, tmp_path):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    entered, finish = asyncio.Event(), asyncio.Event()

    async def migration(_request):
        entered.set()
        await finish.wait()
        return ()

    try:
        snapshot, doc = await install_pair(
            app,
            tmp_path,
            first=source(),
            second=source(STOPPED=str(tmp_path / "sibling-stop")),
        )
        async with app.router.lifespan_context(app), client(app) as browser:
            sibling_pid = await pid(browser, OTHER)
            sibling = await host.active_plugin(OTHER)
            lease = await consent_update(host, app, tmp_path, snapshot, doc, source())
            host.lifecycle.migrate = migration
            monkeypatch.setattr(host.supervisor, "shutdown_remaining", lambda: 2.5)
            operation = asyncio.create_task(host.lifecycle.stage(lease))
            closing = None
            try:
                await asyncio.wait_for(entered.wait(), 10)
                closing = asyncio.create_task(host.shutdown())
                await asyncio.wait_for(asyncio.shield(closing), 2.5)
                assert not operation.done()
                assert not host.registry.snapshot()
                assert (tmp_path / "sibling-stop").exists()
                assert sibling.process.returncode == 0
                with pytest.raises(ProcessLookupError):
                    os.kill(sibling_pid, 0)
            finally:
                finish.set()
                assert (await operation).status == "pending_restart"
                if closing is not None:
                    await closing
    finally:
        unseal_directories(tmp_path / "code")


async def test_shutdown_collects_worker_already_in_maintenance_drain(
    sessions, monkeypatch, tmp_path
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    entered, finish = asyncio.Event(), asyncio.Event()
    original_drain = host.lifecycle.drain

    async def drain(owner, *, cancel=True):
        if owner == PLUGIN:
            entered.set()
            await finish.wait()
        await original_drain(owner, cancel=cancel)

    try:
        snapshot, doc = await install_pair(app, tmp_path, first=source(), second=source())
        async with app.router.lifespan_context(app):
            worker = await host.active_plugin(PLUGIN)
            assert worker is not None
            lease = await consent_update(host, app, tmp_path, snapshot, doc, source())
            host.lifecycle.drain = drain
            monkeypatch.setattr(host.supervisor, "shutdown_remaining", lambda: 2.5)
            operation = asyncio.create_task(host.lifecycle.stage(lease))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                await asyncio.wait_for(host.shutdown(), 2.5)
                assert worker.process.returncode is not None
                with pytest.raises(ProcessLookupError):
                    os.kill(worker.process.pid, 0)
            finally:
                finish.set()
                await asyncio.gather(operation, return_exceptions=True)
    finally:
        unseal_directories(tmp_path / "code")


async def test_interrupted_start_cannot_publish_after_shutdown(
    sessions, monkeypatch, tmp_path, spawns
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    with WorkerSignal(tmp_path / "entered") as entered, WorkerSignal(tmp_path / "resume") as resume:
        try:
            await install_pair(
                app,
                tmp_path,
                first=source(STARTED=str(entered.path), RESUME=str(resume.path)),
                second=source(),
            )
            published = []
            publish = host.registry.publish

            def observe(registrations):
                published.append(registrations.plugin_id)
                publish(registrations)

            monkeypatch.setattr(host.registry, "publish", observe)
            monkeypatch.setattr(host.supervisor, "shutdown_remaining", lambda: 2.5)
            boot = asyncio.create_task(host.boot())
            closing = None
            try:
                assert await entered.read() == b"start"
                closing = asyncio.create_task(host.shutdown())
                await asyncio.wait_for(asyncio.shield(closing), 2.5)
                assert not published
                (worker,) = spawns
                assert worker.returncode == -signal.SIGKILL
                with pytest.raises(ProcessLookupError):
                    os.kill(worker.pid, 0)
            finally:
                os.write(resume.fd, b"x")
                await asyncio.gather(boot, return_exceptions=True)
                if closing is not None:
                    await closing
            assert not published
            assert not host.registry.snapshot()
        finally:
            unseal_directories(tmp_path / "code")


async def test_shutdown_finishes_when_stop_warning_runs_out_of_budget(
    sessions, monkeypatch, tmp_path, spawns
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    entered = asyncio.Event()

    async def blocked_audit(*args, **kwargs):
        entered.set()
        await asyncio.Future()

    try:
        await install_pair(
            app,
            tmp_path,
            first=source(BLOCKED_STOP=True),
            second=source(),
        )
        async with app.router.lifespan_context(app):
            monkeypatch.setattr(host.supervisor, "shutdown_remaining", lambda: 2.5)
            monkeypatch.setattr(host.lifecycle.state, "record_warning", blocked_audit)
            await asyncio.wait_for(host.shutdown(), 3)
            assert entered.is_set()
            assert not host.lifecycle.failures.tasks
        assert len(spawns) == 2
        assert all(worker.returncode is not None for worker in spawns)
    finally:
        unseal_directories(tmp_path / "code")


async def test_failed_start_records_its_secondary_stop_failure(sessions, monkeypatch, tmp_path):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    stopped = tmp_path / "candidate-stop"
    fault = source(REFUSE_START=True, STOPPED=str(stopped)).replace(
        "if BLOCKED_STOP:",
        "if True:\n                raise ValueError('synthetic')\n            if BLOCKED_STOP:",
    )
    try:
        await install_pair(app, tmp_path, first=fault, second=source())
        async with app.router.lifespan_context(app), client(app) as browser:
            assert stopped.exists()
            await pid(browser, OTHER)
            row = await installed(sessions)
            assert (row.state, row.enabled, row.error_code) == (
                "failed",
                False,
                "worker_start_failed",
            )
            async with sessions() as session:
                audits = (
                    await session.scalars(select(PluginAudit).filter_by(plugin_id=PLUGIN))
                ).all()
            failed = [entry for entry in audits if entry.error_code == "worker_start_failed"]
            warnings = [entry for entry in audits if entry.result == "warning"]
            assert len(failed) == 1
            assert [(entry.operation_id, entry.error_code) for entry in warnings] == [
                (failed[0].operation_id, "stop_failed")
            ]
    finally:
        unseal_directories(tmp_path / "code")


async def test_failed_start_finishes_when_stop_warning_write_fails(
    sessions, monkeypatch, tmp_path, capsys
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    state = app.state.runtime.plugins.lifecycle.state
    stopped = tmp_path / "candidate-stop"
    fault = source(REFUSE_START=True, STOPPED=str(stopped)).replace(
        "if BLOCKED_STOP:",
        "if True:\n                raise ValueError('synthetic')\n            if BLOCKED_STOP:",
    )

    async def unavailable(lease, code):
        assert (lease.plugin_id, code) == (PLUGIN, "stop_failed")
        raise OperationalError(None, None, OSError())

    monkeypatch.setattr(state, "record_warning", unavailable)
    try:
        await install_pair(app, tmp_path, first=fault, second=source())
        async with app.router.lifespan_context(app), client(app) as browser:
            assert stopped.exists()
            await pid(browser, OTHER)
            row = await installed(sessions)
            assert (row.state, row.enabled, row.error_code) == (
                "failed",
                False,
                "worker_start_failed",
            )
            status = await state.status(row.operation_id)
            assert (status["status"], status["error_code"]) == ("failed", "worker_start_failed")
            async with sessions() as session:
                assert await session.get(PluginActivationSlot, 1) is None
            assert "PLUGIN_STOP_WARNING_UNRECORDED" in capsys.readouterr().out
    finally:
        unseal_directories(tmp_path / "code")


if __name__ == "__main__":
    mode, directory = sys.argv[1:]
    root = Path(directory)
    if mode == "supervise":
        raise SystemExit(
            supervise(_command("serve", root), root / "state", compose=False, healthy=lambda: True)
        )
    asyncio.run(_serve(root))
