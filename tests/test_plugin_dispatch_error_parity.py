"""An extension can recover from the same port errors in either execution mode."""

from types import SimpleNamespace

import pytest
from support.plugin_dispatch_project import lookup, project
from test_plugin_dispatch_process import context, in_process
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core.plugin_dispatch_port import dispatch_for
from app.services.operations.plugin_sending import DeliveryAttempt, DeliveryHttp
from app.services.providers.plugin_imports import FileOperation, ImportLease
from app.services.synchronization.plugin_runtime import PluginRuntime

SOURCE = """
from app.core.plugin_operation_errors import IngressError, SendError
from app.services.providers.plugin_import_limits import ImportParseError

async def send(call, selected):
    try:
        await call.http.post("https://refused.invalid", json={"sample": True})
    except SendError as error:
        assert isinstance(error, ValueError)
        assert str(error) == "destination_refused"
    else:
        raise AssertionError("missing delivery rejection")

async def ingest(call, chunks, operation):
    try:
        await operation.progress(stage="fixture-invalid-phase", completed=0)
    except IngressError as error:
        assert error.status_code == 400
        assert str(error) == "invalid_progress"
    else:
        raise AssertionError("missing progress rejection")

    def parse(stream):
        return ()

    async def consume(records):
        raise AssertionError("unexpected records")

    try:
        await operation.parse(chunks, parse, consume)
    except ImportParseError as error:
        assert str(error) == "parser_left_input"
    else:
        raise AssertionError("missing parse rejection")

    return dict(status="complete", records=0, new=0, rows=0, skipped=0, invalid=0)

def setup(ctx):
    ctx.senders.add("fixture-send", send, hosts=["fixture.invalid"])
    ctx.imports.add("fixture-import", ingest, media_types=["text/plain"], max_upload_bytes=128,
                    max_uncompressed_bytes=128)
"""


@pytest.fixture
async def paths(tmp_path, worker):
    await worker.load(
        project(tmp_path, SOURCE, extensions=("frontend", "senders", "imports"), receiver=True)
    )
    return in_process(worker, SOURCE), worker.loaded.registrations


async def test_sender_recovers_from_delivery_rejection(paths):
    intent = SimpleNamespace(service=SimpleNamespace(endpoint="https://fixture.invalid"))
    for registrations in paths:
        attempt = DeliveryAttempt(None, intent)
        call = context(http=DeliveryHttp(attempt.issue))
        await dispatch_for(registrations).sender(
            lookup(registrations, "senders"), call, {}, deadline=deadline()
        )
        assert attempt.failure == "destination_refused"


async def test_import_recovers_from_progress_and_parser_errors(paths):
    async def progress(**kwargs):
        await ImportLease.progress(None, **kwargs)

    async def body():
        yield b"fixture"

    summaries = []
    for registrations in paths:
        owner = registrations.plugin_id
        runtime = PluginRuntime({owner: registrations}.copy)
        lease = SimpleNamespace(
            id="fixture-operation",
            plugin_id=owner,
            cancelled=False,
            progress=progress,
            check_cancelled=lambda: None,
            output_limit=128,
            input_limit=128,
            host=SimpleNamespace(idle_seconds=2, runtime=runtime),
            last_progress=0.0,
        )
        call = context(operation=FileOperation(lease), work=runtime.work(owner))
        async with runtime.admit(owner):
            summaries.append(
                await dispatch_for(registrations).import_file(
                    lookup(registrations, "imports"),
                    call,
                    body(),
                    deadline=deadline(),
                    input_limit=128,
                )
            )
    assert summaries[0] == summaries[1]
