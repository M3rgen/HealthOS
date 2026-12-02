"""Pull worker streams on demand and fence both directions on cancellation."""

import asyncio
import hashlib
import os
import signal
from dataclasses import replace

import pytest
from support.plugin_dispatch_ingress import ready_pipe
from support.plugin_dispatch_project import project
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_dispatch_process import callback, context, dispatcher
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core.plugin_byte_stream import BODY_LIMIT
from app.core.plugin_wire import WorkerCode
from app.core.plugin_wire_values import MAX_CHUNK
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.providers.plugin_ingress import BodyStream, IngressError

SOURCE = """
import asyncio
import hashlib
from pathlib import Path

async def route(call):
    return {"length": len(call.body), "json": len(call.json["text"]),
            "sha": hashlib.sha256(call.body).hexdigest()}

async def read_import(call, chunks, operation):
    first = 0
    if call.settings["read"]:
        async for chunk in chunks:
            first += len(chunk)
    return dict(status="complete", records=first, new=0, rows=0, skipped=0, invalid=0)

async def exported(call, selected):
    async def generate():
        try:
            first = await call.secrets.read("block")
            yield first.encode() * (2 * 64 * 1024)
            if selected["block"]:
                Path(ENTERED).write_bytes(b"x")
                await asyncio.Event().wait()
            yield b"final"
        finally:
            Path(CLOSED).write_bytes(b"x")
    return call.download(generate(), media_type="application/octet-stream", filename="fixture.bin")

def setup(ctx):
    ctx.routes.add("POST", "/sample", route, max_body_bytes=1048576)
    ctx.imports.add("synthetic-import", read_import, max_upload_bytes=1048576,
                    max_uncompressed_bytes=1048576, media_types=["application/octet-stream"])
    ctx.exporters.add("synthetic-export", exported)
"""


async def load(worker, tmp_path):
    entered = tmp_path / "entered"
    closed = tmp_path / "closed"
    code = "ENTERED = " + repr(str(entered)) + "\nCLOSED = " + repr(str(closed)) + "\n" + SOURCE
    await worker.load(
        project(tmp_path, code, extensions=("routes", "frontend", "imports", "exporters"))
    )
    return entered, closed


@pytest.mark.parametrize("delta", [-1, 0, 1])
async def test_large_route_body_and_import_demand_and_truncation(tmp_path, worker, delta):
    await load(worker, tmp_path)
    d, registered = dispatcher(worker), worker.loaded.registrations
    length = 3 * MAX_CHUNK + delta
    raw = b"z" * length
    route = callback(registered, "routes")
    async with d.route(
        route, context(body=raw, json={"text": raw.decode()}), deadline=deadline()
    ) as value:
        assert value["length"] == value["json"] == length
        assert value["sha"] == hashlib.sha256(raw).hexdigest()
    observed = []

    async def chunks():
        for n in range(3):
            observed.append(n)
            yield b"q" * (MAX_CHUNK + (delta if n == 2 else 0))

    importer = callback(registered, "imports")
    row = await d.import_file(
        importer,
        context(settings={"read": False}),
        chunks(),
        input_limit=BODY_LIMIT,
        deadline=deadline(),
    )
    assert row["records"] == 0 and observed == []
    stream = BodyStream(chunks(), length, length, 5)
    row = await d.import_file(
        importer,
        context(settings={"read": True}),
        stream.read(),
        input_limit=length,
        deadline=deadline(),
    )
    assert row["records"] == length and stream.complete and observed == [0, 1, 2]
    truncated = BodyStream(chunks(), length * 2, length * 2, 5)
    with pytest.raises(IngressError, match="^invalid_length$"):
        await d.import_file(
            importer,
            context(settings={"read": True}),
            truncated.read(),
            input_limit=length * 2,
            deadline=deadline(),
        )
    assert worker.loaded.process.returncode is None
    async with d.route(route, context(body=b"x", json={"text": "x"}), deadline=deadline()) as value:
        assert value["length"] == 1


@pytest.mark.parametrize("action", ["close", "disconnect", "scope-exit", "death"])
async def test_download_backpressure_closes_producer_or_reaps_worker(tmp_path, worker, action):
    entered, closed = await load(worker, tmp_path)
    d = dispatcher(worker)
    exported = callback(worker.loaded.registrations, "exporters")
    reads = []

    async def read(name):
        reads.append(name)
        return "k"

    from types import SimpleNamespace

    call = context(secrets=SimpleNamespace(read=read), download=object)
    with ready_pipe(entered) as waiting, ready_pipe(closed) as finished:
        if action == "death":
            with pytest.raises(WorkerUnavailable) as error:
                async with d.export(exported, call, {"block": True}, deadline=deadline()) as result:
                    assert not reads
                    assert await anext(result.body) == b"k" * MAX_CHUNK
                    assert await anext(result.body) == b"k" * MAX_CHUNK
                    pending = asyncio.create_task(anext(result.body))
                    await asyncio.wait_for(waiting.wait(), 5)
                    os.kill(worker.loaded.process.pid, signal.SIGKILL)
                    await pending
            assert error.value.code is WorkerCode.CRASHED
            assert await worker.loaded.wait_closed() == WorkerCode.CRASHED
        else:
            async with d.export(
                exported, call, {"block": action != "close"}, deadline=deadline()
            ) as result:
                assert not reads
                assert await anext(result.body) == b"k" * MAX_CHUNK
                if action in ("disconnect", "scope-exit"):
                    assert await anext(result.body) == b"k" * MAX_CHUNK
                    pending = asyncio.create_task(anext(result.body))
                    await asyncio.wait_for(waiting.wait(), 5)
                    if action == "disconnect":
                        pending.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await pending
            if action == "scope-exit":
                with pytest.raises(asyncio.CancelledError):
                    await pending
            await asyncio.wait_for(finished.wait(), 5)
            assert worker.loaded.process.returncode is None
    assert reads == ["block"]


async def test_worker_death_rolls_back_webhook_savepoint(
    archive_sessions, capacity, tmp_path, worker
):
    from support.plugin_dispatch_ingress import exercise_delivery

    await exercise_delivery(archive_sessions, capacity, tmp_path, worker)


IMPORT = """
async def ingest(call, body, operation):
    assert operation is call.operation and operation.id == call.settings["expected_operation"]
    if call.settings["archive"]:
        proof = await call.archive.append_stream(body, operation=operation)
        records = proof.size_bytes
    else:
        def parse(chunks):
            for offset, chunk in enumerate(chunks):
                yield {"key": str(offset), "kind": "synthetic", "body": {"size": len(chunk)}}

        async def consume(rows):
            await call.archive.append_records(rows)

        records = await operation.parse(body, parse, consume)
    return dict(status="complete", records=records, new=0, rows=0, skipped=0, invalid=0)

def setup(ctx):
    ctx.imports.add("synthetic-import", ingest, max_upload_bytes=524288,
                    max_uncompressed_bytes=524288, media_types=["application/octet-stream"])
"""


@pytest.mark.parametrize("archive", [True, False])
async def test_import_owner_pulls_reverse_archive_stream_and_local_parser(
    tmp_path,
    worker,
    archive_sessions,
    capacity,
    archive,
):
    from sqlalchemy import func, select
    from support.plugin_dispatch_ingress import OWNER, ingress_host
    from test_plugin_archive import seed_plugins

    from app.models.plugin_archive import PluginImportOperation, PluginPayload, PluginRecord
    from app.services.providers.plugin_imports import FileOperation, PluginImports

    await seed_plugins(archive_sessions, OWNER)
    await worker.load(project(tmp_path, IMPORT, extensions=("imports", "frontend")))
    settings = {"archive": archive}
    ingress = ingress_host(worker, archive_sessions, capacity(), settings=settings)
    ingress.registry.publish(worker.loaded.registrations)

    def make_call(entry):
        assert isinstance(entry.operation, FileOperation)
        settings["expected_operation"] = entry.operation.id
        call = ingress.make_call(entry)
        assert call.operation is entry.operation
        return call

    async def chunks():
        yield b"x" * (MAX_CHUNK * 2)
        yield b"y" * 5

    received = await PluginImports(replace(ingress, make_call=make_call)).upload(
        OWNER, "synthetic-import", [(b"content-type", b"application/octet-stream")], chunks()
    )
    async with archive_sessions() as session:
        payloads = await session.scalar(select(func.count()).select_from(PluginPayload))
        records = await session.scalar(select(func.count()).select_from(PluginRecord))
        operation_id = await session.scalar(select(PluginImportOperation.id))
    assert operation_id == settings["expected_operation"]
    assert (received["records"], payloads, records) == (
        (MAX_CHUNK * 2 + 5, 1, 0) if archive else (3, 0, 3)
    )
