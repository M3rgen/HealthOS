"""Compare streaming imports under the original ingress and operation owner."""

import asyncio
import os
import signal
import time
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from sqlalchemy import select
from support.plugin_dispatch_ingress import MEDIA, OWNER, ingress_host
from support.plugin_dispatch_project import project
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_archive import seed_plugins
from test_plugin_dispatch_process import context, dispatcher, in_process
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.models.plugin_archive import PluginImportOperation
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.providers.plugin_imports import FileOperation, ImportLease, PluginImports
from app.services.providers.plugin_ingress import IngressError

# The parser's idle budget and the time between its progress steps. Each step leaves
# IDLE_SECONDS - STEP_SECONDS for whatever else the test process does meanwhile, and the eight
# steps together outlast IDLE_SECONDS, so only host-approved progress keeps "advance" alive.
# Under coverage in the full suite on Linux, a test worker's gen-2 garbage collection stops
# the whole process for up to 1.1 s (900 of them above 0.35 s in one run), and 0.45/0.1 left
# only 0.35 s, so "advance" failed now and then. 2.5/0.35 leaves twice the longest pause.
IDLE_SECONDS = 2.5
STEP_SECONDS = 0.35
PAUSE_SECONDS = 0.6
# "repeat" reports the same progress well before and well after the idle deadline, never near
# it: a cancellation that lands inside a progress write leaves the SQLite write lock held and the
# import ends ingress_unavailable/outcome_unknown instead of import_failed (with 8 x 0.35 s the
# last write fell 50 ms before the deadline). Counted wrongly, the 1.5 s write would push the
# deadline past 3.5 s and the import would complete, so the test still catches that.
REPEAT_OFFSETS = (0.0, 0.5, 1.0, 1.5, IDLE_SECONDS + 1.0, IDLE_SECONDS + 1.5)

SOURCE = (
    f"STEP_SECONDS = {STEP_SECONDS!r}\nREPEAT_OFFSETS = {REPEAT_OFFSETS!r}\n"
    + """
import asyncio

async def ingest(call, chunks, operation):
    assert operation is getattr(call, "operation", None)
    if "expected_operation" in call.settings:
        assert operation is call.operation and operation.id == call.settings["expected_operation"]
    mode = call.settings["mode"]
    if mode == "read":
        size = sum([len(chunk) async for chunk in chunks])
    elif mode == "skip":
        size = 0
    else:
        def parse(chunks):
            for chunk in chunks:
                yield {"key": "fixture", "kind": "fixture", "body": {"size": len(chunk)}}

        async def consume(rows):
            if mode == "advance":
                for step in range(8):
                    await operation.progress(stage="processing", completed=step + 1)
                    await asyncio.sleep(STEP_SECONDS)
                return
            loop = asyncio.get_running_loop()
            start = loop.time()
            for offset in REPEAT_OFFSETS:
                await asyncio.sleep(max(0.0, start + offset - loop.time()))
                await operation.progress(stage="processing", completed=0)

        size = await operation.parse(chunks, parse, consume)
    return dict(status="complete", records=size, new=0, rows=0, skipped=0, invalid=0)

def setup(ctx):
    ctx.imports.add("fixture-import", ingest, max_upload_bytes=1024, max_uncompressed_bytes=1024,
                    media_types=["application/octet-stream"])
"""
)


@pytest.fixture
async def import_paths(tmp_path, worker, archive_sessions, capacity):
    await seed_plugins(archive_sessions, OWNER)
    await worker.load(project(tmp_path, SOURCE, extensions=("frontend", "imports")))
    remote = worker.loaded.registrations
    local = in_process(worker, SOURCE)
    dispatch = dispatcher(worker)

    async def upload(mode, chunks, *, remote_path):
        published = remote if remote_path else local
        settings = {"mode": mode}
        host = ingress_host(worker, archive_sessions, capacity(), settings=settings)

        def make_call(entry):
            assert isinstance(entry.operation, FileOperation)
            settings["expected_operation"] = entry.operation.id
            call = host.make_call(entry)
            assert call.operation is entry.operation
            return call

        host.registry.publish(published)
        return await PluginImports(
            replace(host, idle_seconds=IDLE_SECONDS, make_call=make_call)
        ).upload(OWNER, "fixture-import", [(b"content-type", MEDIA)], chunks)

    return upload, dispatch, remote.descriptors[0].registration.callback


async def chunks():
    yield b"sample"


@pytest.mark.parametrize("mode", ["advance", "repeat"])
async def test_b06_parser_observes_only_host_approved_progress(import_paths, mode, monkeypatch):
    upload, *_ = import_paths
    if mode == "advance":
        expected = await upload(mode, chunks(), remote_path=False)
        assert await upload(mode, chunks(), remote_path=True) == expected
    else:

        @asynccontextmanager
        async def no_heartbeat(lease):
            # Observe the parser's timeout independently of the host's own idle watchdog.
            yield

        monkeypatch.setattr("app.services.providers.plugin_imports.renew", no_heartbeat)
        for remote_path in (False, True):
            with pytest.raises(IngressError, match="^import_failed$"):
                await upload(mode, chunks(), remote_path=remote_path)


@pytest.mark.parametrize("remote_path", [False, True])
async def test_b06_advancing_import_outlasts_a_process_pause(
    import_paths, remote_path, monkeypatch
):
    """A pause of the host process between two progress steps, as long as a gen-2 garbage
    collection under coverage, leaves an advancing import running."""
    upload, *_ = import_paths
    progress, paused = ImportLease.progress, []

    async def pausing(self, *, stage, completed, total=None):
        await progress(self, stage=stage, completed=completed, total=total)
        if stage == "processing" and completed == 3 and not paused:
            paused.append(completed)
            time.sleep(PAUSE_SECONDS)  # noqa: ASYNC251 - stops the whole event loop, as a collection does

    monkeypatch.setattr(ImportLease, "progress", pausing)
    result = await upload("advance", chunks(), remote_path=remote_path)
    assert paused == [3]
    assert result == dict(status="complete", records=1, new=0, rows=0, skipped=0, invalid=0)


async def test_b07_host_input_failure_stays_local_and_worker_can_run_again(import_paths):
    upload, dispatch, proxy = import_paths
    failure = OSError("fictional source failure")

    async def failing():
        yield b"sample"
        raise failure

    for remote_path in (False, True):
        with pytest.raises(IngressError, match="^import_failed$"):
            await upload("read", failing(), remote_path=remote_path)
    with pytest.raises(OSError) as error:
        await dispatch.import_file(
            proxy,
            context(settings={"mode": "read"}),
            failing(),
            deadline=deadline(),
            input_limit=1024,
        )
    assert error.value is failure
    assert (await upload("read", chunks(), remote_path=True))["records"] == 6


async def test_zero_reads_are_rejected_by_the_original_import_owner(import_paths, archive_sessions):
    upload, *_ = import_paths

    async def unread():
        pytest.fail("the import callback did not request input")
        yield b"sample"

    for remote_path in (False, True):
        with pytest.raises(IngressError, match="^incomplete_import$"):
            await upload("skip", unread(), remote_path=remote_path)
    async with archive_sessions() as session:
        operations = (await session.scalars(select(PluginImportOperation))).all()
    assert len(operations) == 2
    assert {row.error_code for row in operations} == {"incomplete_import"}
    assert {row.admission_key for row in operations} == {None}


async def test_worker_death_joins_a_pending_host_input(import_paths, worker):
    _, dispatch, proxy = import_paths
    reading = asyncio.Event()
    closed = asyncio.Event()

    async def slow():
        try:
            yield b"sample"
            reading.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    task = asyncio.create_task(
        dispatch.import_file(
            proxy, context(settings={"mode": "read"}), slow(), deadline=deadline(), input_limit=1024
        )
    )
    await asyncio.wait_for(reading.wait(), 5)
    os.kill(worker.loaded.process.pid, signal.SIGKILL)
    with pytest.raises(WorkerUnavailable, match="^worker_crashed$"):
        await task
    assert closed.is_set()
