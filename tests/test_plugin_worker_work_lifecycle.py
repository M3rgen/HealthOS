"""A leased worker returns its slots after cancellation and process loss."""

import asyncio
import os
import signal
from contextvars import Context
from unittest.mock import Mock

import pytest
from support.plugin_dispatch_ingress import OWNER, ready_pipe
from support.plugin_dispatch_project import project
from test_plugin_dispatch_process import callback, context, dispatcher
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core.plugin_wire import WorkerCode
from app.plugin_worker_context import WorkerWork
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_registry import RegistrationBuilder
from app.services.operations.plugin_worker_loader import ApprovedRelease
from app.services.synchronization.plugin_runtime import PluginRuntime

SOURCE = """
import asyncio
import os
from contextvars import Context
from pathlib import Path

from app import plugin_sdk_remote
from app.plugin_sdk_remote import _WORK_SLOTS

def gated():
    Path(PID).write_text(str(os.getpid()))
    Path(ENTER).write_bytes(b"x")
    with open(RELEASE, "rb", buffering=0) as gate:
        gate.read(1)

async def job(call):
    if call.settings.get("reject"):
        class RejectingExecutor:
            def submit(self, *args, **kwargs):
                raise RuntimeError("fixture submit rejected")

        original = plugin_sdk_remote._WORKERS
        plugin_sdk_remote._WORKERS = RejectingExecutor()
        try:
            await call.work.run(gated)
        except RuntimeError as error:
            if error.args != ("fixture submit rejected",):
                raise
        finally:
            plugin_sdk_remote._WORKERS = original
        return
    child = asyncio.create_task(call.work.run(gated), context=Context())
    await asyncio.shield(child)

async def status(call):
    return _WORK_SLOTS._value

def setup(ctx):
    ctx.jobs.add("sample", job, interval_seconds=120)
    ctx.routes.add("GET", "/status", status)
"""

START = """
from types import SimpleNamespace

def setup(ctx):
    work = ctx.work

    async def start():
        await work.run(gated)

    async def stop():
        pass

    ctx.routes.add("GET", "/status", status)
    return SimpleNamespace(start=start, stop=stop)
"""


def work_source(tmp_path):
    paths = {name: tmp_path / name.lower() for name in ("ENTER", "RELEASE", "PID")}
    code = "".join(f"{key} = {str(path)!r}\n" for key, path in paths.items())
    return paths, code + SOURCE


@pytest.mark.parametrize("action", ["cancel", "kill", "reject"])
async def test_real_call_work_lease_returns_both_slots(tmp_path, worker, action):
    paths, code = work_source(tmp_path)
    entered, gate = (paths[name] for name in ("ENTER", "RELEASE"))
    await worker.load(project(tmp_path, code, extensions=("routes", "frontend", "jobs")))
    runtime = PluginRuntime(worker.registry.snapshot)
    dispatch = dispatcher(worker)
    registration = worker.loaded.registrations
    worker.registry.publish(registration)

    async def run():
        async with runtime.admit(OWNER):
            await dispatch.job(
                callback(registration, "jobs"),
                context(work=runtime.work(OWNER), settings={"reject": action == "reject"}),
                deadline=deadline(),
            )

    os.mkfifo(gate)
    fd = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
    try:
        with ready_pipe(entered) as ready:
            task = asyncio.create_task(run())
            if action == "reject":
                await task
                assert not ready.is_set()
            else:
                await asyncio.wait_for(ready.wait(), 5)
                assert runtime.in_use == 2 and runtime._remote_workers == 1
            if action == "kill":
                os.kill(worker.loaded.process.pid, signal.SIGKILL)
                with pytest.raises(WorkerUnavailable) as error:
                    await task
                assert error.value.code is WorkerCode.CRASHED
                assert await worker.loaded.wait_closed() is WorkerCode.CRASHED
            elif action == "cancel":
                task.cancel()
                os.write(fd, b"x")
                with pytest.raises(asyncio.CancelledError):
                    await task
            if action != "kill":
                async with dispatch.route(
                    callback(registration, "routes"), context(), deadline=deadline()
                ) as value:
                    assert value == 4
            assert runtime.in_use == runtime._remote_workers == 0
    finally:
        os.close(fd)


@pytest.mark.parametrize("action", ["cancel", "kill"])
async def test_real_startup_lease_returns_global_slot(tmp_path, worker, action):
    paths, code = work_source(tmp_path)
    record = worker.stage(project(tmp_path, code + START))
    runtime = PluginRuntime(worker.registry.snapshot)
    setup = RegistrationBuilder(
        record.manifest, settings={}, resources=Mock(), work=runtime.work(OWNER)
    )

    async def start():
        async with runtime.startup(OWNER):
            worker.loaded = await worker.loader().start(
                record, setup, worker.registry, approved=ApprovedRelease.from_record(record)
            )

    gate = paths["RELEASE"]
    os.mkfifo(gate)
    fd = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
    try:
        with ready_pipe(paths["ENTER"]) as ready:
            task = asyncio.create_task(start())
            await asyncio.wait_for(ready.wait(), 5)
            pid = int(paths["PID"].read_text())
            assert runtime.in_use == 2 and runtime._remote_workers == 1
            if action == "kill":
                os.kill(pid, signal.SIGKILL)
                with pytest.raises(WorkerUnavailable, match="^worker_crashed$"):
                    await task
            else:
                task.cancel()
                os.write(fd, b"x")
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert runtime.in_use == runtime._remote_workers == 0
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        os.close(fd)


async def test_second_cancellation_does_not_interrupt_child_join():
    work = WorkerWork()
    loop = asyncio.get_running_loop()
    factory = loop.get_task_factory()
    entered, closing, release, closed = (asyncio.Event() for _ in range(4))

    async def child():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()
            closed.set()

    async def owner():
        async with work.admit():
            asyncio.create_task(child(), context=Context())
            await entered.wait()
            await asyncio.Event().wait()

    task = asyncio.create_task(owner())
    work.track_tasks()
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        await asyncio.wait_for(closing.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
    finally:
        release.set()
        loop.set_task_factory(factory)
        work.close()
