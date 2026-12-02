"""Exercise every consumer against a sealed worker with the app's lifecycle owner."""

import asyncio
import os
import signal
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from support.loop_clock import advance_loop_clock
from support.plugin_http_consumers import SELECTION
from support.plugin_lifecycle_worker import WorkerSignal
from test_plugin_composition import PATH, TOKEN, UI_TOKEN, application, phone, prepare
from test_plugin_state import storage as storage
from test_plugin_worker_managed import client, installed, pid

from app.core.plugin_dispatch_errors import WorkerCapacity, WorkerUnavailable
from app.core.plugin_paths import tool_name
from app.core.plugin_types import ReadWindow, SyncEvent
from app.core.plugin_wire import ROOT_CALL_LIMIT
from app.models.plugins import PluginAudit
from app.services.operations.plugin_sending import ApprovedService
from app.services.umay.plugin_tools import ToolInvocation
from app.services.umay.plugin_transfer import ToolGrants
from scripts.plugin_migration_worker import unseal_directories
from tests.test_plugin_state import PLUGIN

HOST = "receiver.example"
ENDPOINT = "https://" + HOST + PATH
ROOT = "/api/plugins/" + PLUGIN
EXTENSIONS = (
    "routes",
    "imports",
    "exporters",
    "senders",
    "jobs",
    "metrics",
    "umay_tools",
    "sources",
)
WINDOW_START = datetime(2081, 2, 3, tzinfo=UTC)
WINDOW = ReadWindow(WINDOW_START, WINDOW_START + timedelta(days=1))
# Longer than the 10 s wait for the worker's entry signal, so the budget cannot expire first.
TIMEOUT_BUDGET = 11

SOURCE = """
import asyncio
import os

async def fault(call, *args):
    with open(ENTRY, "wb") as pipe:
        pipe.write(b"x")
    if MODE == "timeout":
        while True:
            pass
    await asyncio.Event().wait()

async def hold(call):
    with open(HELD, "wb") as pipe:
        pipe.write(b"x")
    await asyncio.Event().wait()

async def status(call):
    return {"pid": os.getpid(), "heavy_modules": False, "database_environment": False}

def setup(ctx):
    label = {"tr": "Deneme", "en": "Fixture"}
    ctx.routes.add("GET", "/status", status)
    ctx.routes.add("GET", "/fault", fault)
    ctx.routes.add("GET", "/hold", hold)
    ctx.webhooks.add("daily", fault, secret="receiver_token",
                     max_body_bytes=33554432, requests_per_minute=30)
    ctx.imports.add("upload", fault, media_types=["application/octet-stream"],
                    max_upload_bytes=256, max_uncompressed_bytes=256)
    ctx.exporters.add("download", fault)
    ctx.senders.add("ship", fault, hosts=[HOST])
    ctx.jobs.add("check", fault, interval_seconds=600)
    ctx.events.subscribe("sync.completed", fault)
    ctx.metrics.add("shape", fault, unit="triangles", method_version="fixture-a")
    ctx.umay.add("shape", fault, description=label, effect="read", input_schema={
        "type": "object", "properties": {}, "additionalProperties": False
    })
    ctx.readers.add("paper-reader", source_code=ctx.plugin_id, label=label, daily=fault)
"""


def plugin_source(mode, entry, held):
    values = dict(MODE=mode, ENTRY=str(entry.path), HELD=str(held.path), HOST=HOST)
    return "".join(f"{key} = {value!r}\n" for key, value in values.items()) + SOURCE


async def prepare_worker(app, root, mode, entry, held):
    await prepare(
        app,
        root,
        ENDPOINT,
        source=plugin_source(mode, entry, held),
        additional_extensions=EXTENSIONS,
        manifest_transform=lambda raw: raw.replace(
            b"outbound_hosts = []", b'outbound_hosts = ["receiver.example"]'
        ),
    )


@pytest.fixture
def sessions(storage):
    return storage[0]


async def prepare_surface(host, surface):
    if surface == "webhook":
        grant = await host.public_lookup(ENDPOINT)
        assert grant is not None
        await host.grants.grant(grant, actor_category="operator")
    elif surface == "sender":
        await host.sending.enable(PLUGIN, "ship", endpoint=ENDPOINT, local=True)
    elif surface == "job":
        await host.jobs.enqueue(PLUGIN, "check", dedupe_key="paper-shape")
    elif surface == "event":
        notice = SyncEvent(str(uuid4()), "synthetic", WINDOW, {"records": 1})
        async with host.sessions.begin() as session:
            assert await host.events.record(session, notice) == "accepted"


async def consume(host, surface, api, public):
    if surface == "route":
        return await api.get(ROOT + "/fault")
    if surface == "webhook":
        return await public.post(
            PATH,
            content=b"folded paper",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "content-type": "application/octet-stream",
            },
        )
    if surface == "import":
        return await api.post(
            ROOT + "/imports/upload",
            content=b"folded paper",
            headers={"content-type": "application/octet-stream", "X-HealthOS-Request": "1"},
        )
    if surface == "export":
        return await api.post(
            ROOT + "/exports/download", json=SELECTION, headers={"X-HealthOS-Request": "1"}
        )
    if surface == "sender":
        return await api.post(
            ROOT + "/send/ship", json=SELECTION, headers={"X-HealthOS-Request": "1"}
        )
    if surface == "job":
        return await host.jobs.dispatch_one(PLUGIN, "check")
    if surface == "event":
        return await host.events.dispatch_one(PLUGIN)
    if surface == "metric":
        try:
            await host.contexts.metrics.refresh(PLUGIN, "shape", WINDOW)
        except (WorkerCapacity, WorkerUnavailable) as error:
            return error.code.value
        pytest.fail("a failed metric callback returned a value")
    if surface == "umay":

        async def notify(_event):
            pytest.fail("a read-only tool requested approval")

        return await host.tools.dispatch(
            host.tools.snapshot(),
            tool_name(PLUGIN, "shape"),
            {},
            ToolInvocation("fixture-thread", "fixture-session", lambda: True, ToolGrants(), notify),
        )
    assert surface == "reader"
    readers = host.readers.snapshot().plugins
    return await readers.daily(WINDOW), readers.unavailable_readers("daily")


def assert_consumer(surface, mode, result):
    if surface in {"route", "webhook", "import", "export", "sender"}:
        timeout = mode == "timeout" and surface not in {"webhook", "import"}
        assert result.status_code == (504 if timeout else 503), result.text
    elif surface == "job":
        assert result == "pending"
    elif surface in {"event", "metric"}:
        expected = {
            "capacity": "runtime_capacity",
            "death": "worker_crashed",
            "timeout": "worker_timeout",
        }
        assert result == expected[mode]
    elif surface == "umay":
        assert result == ({"error": "plugin_tool_unavailable"}, False)
    else:
        expected = {"capacity": "capacity", "death": "unavailable", "timeout": "timeout"}
        assert result == ([], [{"plugin_id": PLUGIN, "reason": expected[mode]}])


async def saturate(api, held, operation, entry):
    tasks = [asyncio.create_task(api.get(ROOT + "/hold")) for _ in range(ROOT_CALL_LIMIT)]
    try:
        count = 0
        while count < ROOT_CALL_LIMIT:
            count += len(await held.read())
        result = await operation()
        assert all(not task.done() for task in tasks)
        with pytest.raises(BlockingIOError):
            os.read(entry.fd, 1)
        return result
    finally:
        for task in tasks:
            task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            assert isinstance(result, asyncio.CancelledError)


async def assert_reaped(pid):
    with pytest.raises(ChildProcessError):
        await asyncio.to_thread(os.waitpid, pid, os.WNOHANG)


async def fail_worker(worker, entry, operation, mode):
    task = asyncio.create_task(operation())
    entered = asyncio.create_task(entry.read())
    try:
        await asyncio.wait((entered, task), return_when=asyncio.FIRST_COMPLETED)
        if task.done() and not entered.done():
            result = task.result()
            pytest.fail(f"consumer returned before entering the worker: {result!r}")
        assert entered.result() == b"x"
        if mode == "death":
            os.kill(worker.process.pid, signal.SIGKILL)
        if mode == "timeout":
            # The callback spins from here without acknowledging cancellation. Only the host's
            # absolute deadline, set at admission, can end it.
            advance_loop_clock(TIMEOUT_BUDGET)
        return await asyncio.wait_for(task, 8)
    finally:
        if not entered.done():
            entered.cancel()
            with pytest.raises(asyncio.CancelledError):
                await entered
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.parametrize(
    "surface",
    ("route", "webhook", "import", "export", "sender", "job", "event", "metric", "umay", "reader"),
)
@pytest.mark.parametrize("mode", ("capacity", "death", "timeout"))
async def test_consumer_reports_actual_worker_failure_to_lifecycle(
    sessions, tmp_path, monkeypatch, surface, mode
):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, scheduler=surface == "event")
    host = app.state.runtime.plugins
    if surface == "sender":
        host.sending.services = {
            (PLUGIN, "ship"): ApprovedService(
                ENDPOINT, "fixture decision", setting="receiver_endpoint_uri", local=True
            )
        }
    if mode == "timeout":
        # The budget runs from admission, so it also covers the host's own steps and the CALL up
        # to the callback's entry signal. A 2 s budget can run out there on a loaded runner and
        # the consumer returns before the worker is entered. Outlast the entry wait instead; the
        # clock jumps once the callback is spinning.
        host.runtime.budgets = replace(
            host.runtime.budgets, callback_seconds=TIMEOUT_BUDGET, job_seconds=TIMEOUT_BUDGET
        )
    try:
        with WorkerSignal(tmp_path / "entry") as entry, WorkerSignal(tmp_path / "held") as held:
            await prepare_worker(app, tmp_path, mode, entry, held)
            async with (
                app.router.lifespan_context(app),
                client(app) as api,
                phone(app, HOST) as public,
            ):
                worker = await host.active_plugin(PLUGIN)
                assert worker is not None
                original = await pid(api, PLUGIN)
                assert worker.process.pid == original
                run = host.lifecycle._loaded[PLUGIN]
                assert run.worker is worker and run.watch is not None
                if surface == "event":
                    app.state.runtime.scheduler.pause()
                await prepare_surface(host, surface)

                async def operation():
                    return await consume(host, surface, api, public)

                if mode == "capacity":
                    result = await saturate(api, held, operation, entry)
                    assert not run.watch.done()
                    assert await host.active_plugin(PLUGIN) is worker
                    assert await pid(api, PLUGIN) == original
                    state = ("active", True, None)
                else:
                    result = await fail_worker(worker, entry, operation, mode)
                    await asyncio.wait_for(asyncio.shield(run.watch), 8)
                    assert PLUGIN not in host.registry.snapshot()
                    assert worker.process.returncode == -signal.SIGKILL
                    await assert_reaped(original)
                    code = "worker_crashed" if mode == "death" else "worker_timeout"
                    state = ("failed", False, code)
                assert_consumer(surface, mode, result)
                row = await installed(sessions)
                assert (row.state, row.enabled, row.error_code) == state
                assert (row.generation, row.current_version) == (
                    worker.record.generation,
                    worker.record.version,
                )
                async with sessions() as session:
                    audits = await session.scalars(
                        select(PluginAudit.error_code).filter_by(plugin_id=PLUGIN, action="worker")
                    )
                    assert audits.all() == ([] if mode == "capacity" else [state[2]])
                assert host.runtime.in_use == 0
            if mode == "capacity":
                assert worker.process.returncode == 0
                await assert_reaped(original)
    finally:
        unseal_directories(tmp_path / "code")


async def test_worker_readiness_timeout_does_not_quarantine(sessions, tmp_path, monkeypatch):
    app = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN)
    host = app.state.runtime.plugins
    entered = asyncio.Event()

    async def blocked_readiness(_owner):
        entered.set()
        await asyncio.Event().wait()

    try:
        with WorkerSignal(tmp_path / "entry") as entry, WorkerSignal(tmp_path / "held") as held:
            await prepare_worker(app, tmp_path, "timeout", entry, held)
            async with app.router.lifespan_context(app), client(app) as api:
                original = await pid(api, PLUGIN)
                run = host.lifecycle._loaded[PLUGIN]
                with monkeypatch.context() as scoped:
                    scoped.setattr(host.runtime, "ready", blocked_readiness)
                    scoped.setattr(
                        host.runtime, "budgets", replace(host.runtime.budgets, callback_seconds=0.1)
                    )
                    result = await api.get(ROOT + "/fault")
                    assert (result.status_code, result.json()) == (
                        504,
                        {"detail": "plugin_callback_timeout"},
                    )
                assert entered.is_set()
                with pytest.raises(BlockingIOError):
                    os.read(entry.fd, 1)
                assert not run.watch.done()
                assert await pid(api, PLUGIN) == original
                row = await installed(sessions)
                assert (row.state, row.enabled, row.error_code) == ("active", True, None)
            assert run.worker.process.returncode == 0
            await assert_reaped(original)
    finally:
        unseal_directories(tmp_path / "code")
