"""Run the same registered callback on both sides of the process boundary."""

import os
from datetime import UTC, datetime
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock

import pytest
from support.plugin_dispatch_project import project
from test_plugin_worker_registration import (
    ALL_CALLBACKS,
    ALL_EXTENSIONS,
    builder,
    deadline,
)
from test_plugin_worker_registration import (
    worker_fixture as worker_fixture,
)

from app.core import plugin_sdk as sdk
from app.core.plugin_types import PluginId
from app.plugin_dispatch_adapters import ReplayUnit, WorkerDispatcher
from app.plugin_dispatch_streams import collect_download
from app.services.operations.plugin_loader import PluginLoadError
from app.services.operations.plugin_registry import RegistrationBuilder
from app.services.operations.plugin_worker_loader import ApprovedRelease
from app.services.synchronization.plugin_runtime import PluginRuntime

WINDOW = sdk.ReadWindow(datetime(2091, 1, 3, tzinfo=UTC), datetime(2091, 1, 4, tzinfo=UTC))
SOURCE = (
    ALL_CALLBACKS.replace(
        '    ctx.routes.add("GET", "/status", general)',
        """    ctx.routes.add("GET", "/status", status)
    ctx.routes.add("GET", "/crash-proof", crash_proof)""",
    )
    .replace(
        'ctx.imports.add("fixture-import", general', 'ctx.imports.add("fixture-import", imported'
    )
    .replace(
        'ctx.exporters.add("fixture-export", general)',
        'ctx.exporters.add("fixture-export", exported)',
    )
    .replace(
        'ctx.metrics.add("fixture-metric", general', 'ctx.metrics.add("fixture-metric", compute'
    )
    .replace("fixture_hook", "fixture-hook")
    .replace(
        "    return len(page)",
        """    records = await batch.append_records(
        [{"key": item["key"], "kind": item["kind"], "body": None} for item in page]
    )
    return len(records)""",
    )
    + """
import os
import sys
import threading

from app.core.plugin_sdk import Download, HealthReadError, MetricResult

async def status(call):
    return {"id": call.plugin_id, "query": dict(call.query), "flags": sorted(
        name for name in ("health", "http", "archive", "jobs", "metrics") if hasattr(call, name)
    )}

async def crash_proof(call):
    forbidden = ("app.db", "app.models", "app.plugin_context", "app.plugin_runtime",
                 "fastapi", "sqlalchemy", "asyncpg", "apscheduler.schedulers")
    return {"pid": os.getpid(), "thread": threading.current_thread().name,
            "forbidden": [name for name in sys.modules if name.startswith(forbidden)]}

async def health_error(call, window):
    raise HealthReadError("unsupported_metric")

async def imported(call, chunks, operation):
    data = b"".join([chunk async for chunk in chunks])
    return dict(status="complete", records=len(data), new=0, rows=0, skipped=0, invalid=0)

async def exported(call, selected):
    return Download(selected["display"].encode(), "application/octet-stream", "sample.bin")

async def compute(call, window):
    if call.settings.get("fail"):
        return await health_error(call, window)
    return MetricResult(7, "sample", "fixture-v1", ("invented",))
"""
)


def callback(registrations, interface, local_id=None, *, slot=None):
    items = [
        entry
        for entry in registrations.descriptors
        if entry.interface == interface
        and (local_id is None or local_id == entry.registration.local_id)
    ]
    [item] = items
    return item.registration.callback if slot is None else item.options[slot]


def dispatcher(worker):
    return WorkerDispatcher(worker.loaded, worker.loaded.record.generation)


def context(**fields):
    return SimpleNamespace(
        plugin_id=PluginId("fixture.worker"),
        **({"settings": MappingProxyType({}), "query": MappingProxyType({})} | fields),
    )


async def read_chunks(body):
    yield body


def in_process(worker, source):
    namespace = {}
    exec(source, namespace)
    pending = builder(worker.loaded.record)
    namespace["setup"](pending.context)
    return pending.seal()


async def test_all_callback_types_have_matching_results_and_no_host_execution(tmp_path, worker):
    await worker.load(project(tmp_path, SOURCE, extensions=ALL_EXTENSIONS, receiver=True))
    dispatch = dispatcher(worker)
    local = in_process(worker, SOURCE)
    registered = worker.loaded.registrations
    call = context(body=b"fictional", query={"marker": "fixture"}, operation=None)
    when = deadline()
    route_id = next(
        entry.registration.local_id
        for entry in registered.descriptors
        if entry.interface == "routes" and entry.options["path"] == "/status"
    )
    route = callback(registered, "routes", route_id)
    async with dispatch.route(route, call, deadline=when) as actual:
        assert actual == await callback(local, "routes", route_id)(call)
    probe_id = next(
        entry.registration.local_id
        for entry in registered.descriptors
        if entry.interface == "routes" and entry.options["path"] == "/crash-proof"
    )
    async with dispatch.route(
        callback(registered, "routes", probe_id), call, deadline=when
    ) as probe:
        assert probe == {"pid": worker.loaded.process.pid, "thread": "MainThread", "forbidden": []}
        assert probe["pid"] != os.getpid()

    assert await dispatch.source(callback(registered, "sources"), call, deadline=when) == (
        await callback(local, "sources")(call)
    )
    replay = [
        {
            "key": "invented-key",
            "kind": "fixture-record",
            "body": "a" * 250_000,
            "record_id": "invented-id",
            "provider": "invented-provider",
            "source": "fixture.worker",
            "content_hash": "f" * 64,
        }
    ]
    batch = Mock(spec=sdk.ArchiveBatch)
    batch.session = None
    batch.append_records.return_value = [sdk.RecordReceipt("invented", "f" * 64)]
    assert await dispatch.normalize(
        callback(registered, "normalizers"), call, replay, unit=ReplayUnit(batch), deadline=when
    ) == await callback(local, "normalizers")(call, batch, replay)
    assert batch.append_records.await_count == 2
    assert await dispatch.webhook(
        callback(registered, "webhooks"), call, call.body, deadline=when
    ) == (await callback(local, "webhooks")(call, call.body))
    assert await dispatch.import_file(
        callback(registered, "imports"),
        call,
        read_chunks(b"fictional"),
        input_limit=20,
        deadline=when,
    ) == await callback(local, "imports")(call, read_chunks(b"fictional"), None)
    assert await dispatch.metric(callback(registered, "metrics"), call, WINDOW, deadline=when) == (
        await callback(local, "metrics")(call, WINDOW)
    )
    with pytest.raises(sdk.HealthReadError, match="^unsupported_metric$"):
        await dispatch.metric(
            callback(registered, "metrics"), context(settings={"fail": True}), WINDOW, deadline=when
        )
    with pytest.raises(sdk.HealthReadError, match="^unsupported_metric$"):
        await callback(local, "metrics")(context(settings={"fail": True}), WINDOW)
    assert await dispatch.umay(callback(registered, "umay"), call, {}, deadline=when) == (
        await callback(local, "umay")(call, {})
    )
    async with dispatch.export(
        callback(registered, "exporters"),
        call,
        {"display": "fixture"},
        deadline=when,
    ) as attachment:
        assert await collect_download(attachment) == await callback(local, "exporters")(
            call, {"display": "fixture"}
        )
    await dispatch.job(callback(registered, "jobs"), call, deadline=when)
    await dispatch.event(
        callback(registered, "events"),
        call,
        sdk.SyncEvent("invented", "fixture.worker", WINDOW, {}),
        deadline=when,
    )
    await dispatch.sender(callback(registered, "senders"), call, {}, deadline=when)


async def test_worker_and_generation_own_the_callback(tmp_path, worker):
    path = project(tmp_path, SOURCE, extensions=ALL_EXTENSIONS, receiver=True)
    await worker.load(path)
    record = worker.stage(path)
    loader = worker.loader()
    other = await loader.start(
        record, builder(record), worker.registry, approved=ApprovedRelease.from_record(record)
    )
    try:
        own = callback(worker.loaded.registrations, "jobs")
        dispatch = WorkerDispatcher(other, other.record.generation)
        with pytest.raises(PluginLoadError, match="^invalid_callback_owner$"):
            await dispatch.job(own, context(), deadline=deadline())
        stale = WorkerDispatcher(other, worker.loaded.record.generation)
        with pytest.raises(PluginLoadError, match="^invalid_callback_owner$"):
            await stale.job(callback(other.registrations, "jobs"), context(), deadline=deadline())
    finally:
        await other.close()


WORK = """
import asyncio
import os
from pathlib import Path

def setup(ctx):
    work = ctx.work
    started = asyncio.Event()

    async def start():
        assert await work.run(os.getpid) != 0

    async def detached():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            Path(DESTINATION).write_text("closed")

    async def run(call):
        result = await work.run(os.getpid)
        asyncio.create_task(detached())
        await started.wait()
        return {"pid": result, "advertised": hasattr(call, "work")}

    ctx.routes.add("GET", "/status", run)
    async def stop():
        pass

    from types import SimpleNamespace
    return SimpleNamespace(start=start, stop=stop)
"""


async def test_setup_work_uses_runtime_capacity_and_fences_detached_tasks(tmp_path, worker):
    marker = tmp_path / "detached-closed"
    path = project(tmp_path, "DESTINATION = " + repr(str(marker)) + "\n" + WORK)
    record = worker.stage(path)
    runtime = PluginRuntime(worker.registry.snapshot, capacity=1)
    setup = RegistrationBuilder(
        record.manifest, settings={}, resources=Mock(), work=runtime.work(record.plugin_id)
    )
    loader = worker.loader()
    async with runtime.startup(record.plugin_id):
        with pytest.raises(PluginLoadError, match="^startup_failed$"):
            await loader.start(
                record, setup, worker.registry, approved=ApprovedRelease.from_record(record)
            )
    runtime.capacity = 2
    setup = RegistrationBuilder(
        record.manifest, settings={}, resources=Mock(), work=runtime.work(record.plugin_id)
    )
    async with runtime.startup(record.plugin_id):
        worker.loaded = await loader.start(
            record, setup, worker.registry, approved=ApprovedRelease.from_record(record)
        )
        assert runtime.in_use == 1
    worker.registry.publish(worker.loaded.registrations)
    async with runtime.admit(record.plugin_id):
        async with dispatcher(worker).route(
            callback(worker.loaded.registrations, "routes"),
            context(),
            deadline=deadline(),
        ) as result:
            assert result == {"pid": worker.loaded.process.pid, "advertised": False}
        assert marker.read_text() == "closed"
        assert runtime.in_use == 1


READ_ONLY = """
from app.core.plugin_sdk import MetricHistoryError, SqlError

async def inspect(call):
    async with call.db.transaction() as tx:
        value = (await tx.execute("SELECT 91 AS sample", {})).scalar_one()
    denied = [key for key in ("http", "jobs", "metrics") if hasattr(call, key)]
    try:
        async with call.db.transaction() as tx:
            await tx.execute("UPDATE installed_plugins SET enabled = false", {})
    except SqlError as error:
        assert str(error) == "transaction_readonly"
    else:
        raise AssertionError("read-only call accepted a write")
    return {"value": value, "denied": denied}

async def collision(call, window):
    raise MetricHistoryError("invalid_window")

def setup(ctx):
    ctx.routes.add("GET", "/status", inspect)
    ctx.metrics.add("synthetic-metric", collision, unit="sample", method_version="fixture/1")
"""


async def test_narrow_context_and_ambiguous_health_history_code(sessions, tmp_path, worker):
    from app.plugin_context import Database

    await worker.load(project(tmp_path, READ_ONLY, extensions=("routes", "frontend", "metrics")))
    dispatch = dispatcher(worker)
    registered = worker.loaded.registrations
    call = context(db=Database(sessions, "fixture.worker", readonly=True))
    local = in_process(worker, READ_ONLY)
    async with dispatch.route(callback(registered, "routes"), call, deadline=deadline()) as value:
        assert value == await callback(local, "routes")(call) == {"value": 91, "denied": []}
    with pytest.raises(sdk.MetricHistoryError, match="^invalid_window$"):
        await dispatch.metric(callback(registered, "metrics"), call, WINDOW, deadline=deadline())
    with pytest.raises(sdk.MetricHistoryError, match="^invalid_window$"):
        await callback(local, "metrics")(call, WINDOW)
