"""Check connection, task and descriptor recovery after interrupted reverse streams."""

import asyncio
import os
import signal
from dataclasses import replace

import pytest
from sqlalchemy import select
from support.plugin_dispatch_ingress import MEDIA, OWNER, ingress_host
from support.plugin_dispatch_project import project
from test_plugin_archive import capacity as capacity
from test_plugin_archive import seed_plugins
from test_plugin_dispatch_process import dispatcher
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.models.plugin_archive import PluginImportOperation
from app.services.operations.plugin_transaction_handles import connection_credits
from app.services.providers.plugin_imports import PluginImports
from app.services.providers.plugin_ingress import IngressError

pytestmark = pytest.mark.integration

SOURCE = """
async def consume(call, chunks, operation):
    receipt = await call.archive.append_stream(chunks, operation=operation)
    return dict(status="complete", records=receipt.size_bytes, new=0, rows=0, skipped=0, invalid=0)

def setup(ctx):
    ctx.imports.add("worker-import", consume, max_upload_bytes=262144,
                    max_uncompressed_bytes=262144, media_types=["application/octet-stream"])
"""


async def interrupt(worker, host, action):
    dispatch = dispatcher(worker)
    registered = worker.loaded.registrations
    [entry] = registered.descriptors
    reached, closed = asyncio.Event(), asyncio.Event()

    async def bind(call, chunks, operation):
        assert operation is call.operation
        return await dispatch.import_file(
            entry.registration.callback, call, chunks, input_limit=262144, deadline=deadline()
        )

    # This legacy Python callback owns a direct call to the worker protocol.
    host.registry.publish(
        replace(
            registered,
            dispatch=None,
            descriptors=(replace(entry, registration=replace(entry.registration, callback=bind)),),
        )
    )

    async def slow():
        try:
            yield b"synthetic" * 8192
            reached.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    admission = host.admission
    database = host.sessions.kw["bind"]
    credits = connection_credits(host.sessions)
    baseline = credits._slots._value
    task = asyncio.create_task(
        PluginImports(host).upload(OWNER, "worker-import", [(b"content-type", MEDIA)], slow())
    )
    try:
        await asyncio.wait_for(reached.wait(), 5)
        assert host.runtime.in_use == 1 and credits._slots._value == baseline - 1
        if action == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            os.kill(worker.loaded.process.pid, signal.SIGKILL)
            with pytest.raises(IngressError, match="^import_failed$"):
                await task
        assert closed.is_set()
        assert credits._slots._value == baseline
        assert database.pool.checkedout() == host.runtime.in_use == 0
        assert not admission._active
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_pg_repeated_stream_interruptions_return_credits(
    pg_sessions, capacity, tmp_path, worker
):
    await seed_plugins(pg_sessions, OWNER)
    engine = pg_sessions.kw["bind"]
    await engine.dispose()
    descriptors = len(os.listdir("/dev/fd"))
    tasks = asyncio.all_tasks()
    path = project(tmp_path, SOURCE, extensions=("frontend", "imports"))
    for action in ("cancel", "kill", "cancel", "kill"):
        await worker.load(path)
        host = ingress_host(worker, pg_sessions, capacity(), settings={})
        await interrupt(worker, host, action)
        await worker.stop()
    async with pg_sessions() as session:
        outcomes = (await session.scalars(select(PluginImportOperation.status))).all()
    await engine.dispose()
    assert sorted(outcomes) == ["failed", "failed", "incomplete", "incomplete"]
    assert asyncio.all_tasks() <= tasks
    assert len(os.listdir("/dev/fd")) == descriptors
