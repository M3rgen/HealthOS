"""Regression coverage for HTTP consumers at the published dispatch boundary."""

import asyncio
import json
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace

import pytest
from sqlalchemy import event
from support.plugin_dispatch_ingress import ready_pipe
from support.plugin_dispatch_project import project
from support.plugin_http_consumers import ALL, BODY, OWNER, ROOT, SELECTION, SOURCE, request, rows
from test_plugin_dispatch import client
from test_plugin_dispatch_http_consumers import archive_sessions as archive_sessions
from test_plugin_dispatch_http_consumers import asgi_scope
from test_plugin_dispatch_http_consumers import capacity as capacity
from test_plugin_dispatch_http_consumers import consumers as consumers
from test_plugin_dispatch_http_consumers import worker_fixture as worker_fixture
from test_plugin_dispatch_process import in_process

from app.core.plugin_dispatch_errors import WorkerUnavailable
from app.core.plugin_wire import Kind, WorkerCode
from app.db.plugin_connection_credits import connection_credits
from app.models.plugin_archive import (
    PluginImportOperation,
    PluginPayload,
    PluginRecord,
    PluginWebhookDelivery,
)
from app.services.providers.plugin_sources import PluginProjectionWriter


@asynccontextmanager
async def occupy_credits(sessions):
    credit = connection_credits(sessions)
    async with AsyncExitStack() as stack:
        end = asyncio.get_running_loop().time() + 3
        for _ in range(credit.limit):
            await stack.enter_async_context(credit.take(end))
        yield credit


@pytest.mark.checkout_limit
@pytest.mark.parametrize("worker_path", [False, True])
async def test_webhook_credit_gate_follows_publication(consumers, worker, worker_path):
    if not worker_path:
        worker.registry.publish(in_process(worker, SOURCE))
    async with client(consumers.app) as api:
        async with occupy_credits(consumers.sessions):
            response = await asyncio.create_task(request(api, "webhook"))
        if worker_path:
            assert (response.status_code, response.json()) == (
                503,
                {"detail": "runtime_capacity"},
            )
            assert not await rows(consumers.sessions, PluginWebhookDelivery)
            assert not await rows(consumers.sessions, PluginPayload)
            assert not await rows(consumers.sessions, PluginRecord)
            response = await request(api, "webhook")
        assert (response.status_code, response.json()["records"]) == (200, len(BODY))
        [settled] = await rows(consumers.sessions, PluginWebhookDelivery)
        [payload] = await rows(consumers.sessions, PluginPayload)
        assert (settled.payload_id, settled.status, payload.body) == (payload.id, "succeeded", BODY)
        assert len(await rows(consumers.sessions, PluginRecord)) == 1


@pytest.mark.parametrize("worker_path", [False, True])
async def test_webhook_accepts_untimed_admission(consumers, worker, worker_path):
    if not worker_path:
        worker.registry.publish(in_process(worker, SOURCE))
    consumers.runtime.budgets = replace(consumers.runtime.budgets, callback_seconds=0)
    async with client(consumers.app) as api:
        response = await request(api, "webhook")
    assert (response.status_code, response.json().get("records")) == (200, len(BODY))


@pytest.mark.checkout_limit
@pytest.mark.parametrize("committed", [False, True])
async def test_import_checkout_denial_keeps_the_same_operation(
    consumers, worker, tmp_path, committed
):
    await exercise_import_checkout_denial(consumers, worker, tmp_path, committed)


async def exercise_import_checkout_denial(consumers, worker, tmp_path, committed):
    phase = tmp_path / "before-next-write"
    release = tmp_path / "allow-next-write"
    os.mkfifo(release)
    source_dir = tmp_path / "checkout"
    source_dir.mkdir()
    source = SOURCE.replace(
        '    if call.settings["mode"] == "after-import":\n'
        '        await call.archive.append_records([{"kind": "paper", "key": "strip", '
        '"body": {"fold": 6}}])\n'
        "        await blocked(call)\n",
        '    shape = {"key": "shape", "kind": "paper", "body": {}}\n'
        f"    if {committed!r}:\n"
        "        await call.archive.append_records([shape])\n"
        f"    Path({str(phase)!r}).write_bytes(b'x')\n"
        f"    with Path({str(release)!r}).open('rb') as switch:\n"
        "        switch.read(1)\n"
        '    await call.archive.append_records([dict(shape, key="second-shape")])\n',
    )
    with ready_pipe(phase) as entered:
        await worker.load(project(source_dir, source, extensions=ALL, receiver=True))
        worker.registry.publish(worker.loaded.registrations)
        async with client(consumers.app) as api:
            with os.fdopen(os.open(release, os.O_RDWR), "wb", buffering=0) as gate:
                pending = asyncio.create_task(request(api, "import"))
                try:
                    await asyncio.wait_for(entered.wait(), 8)
                    async with occupy_credits(consumers.sessions):
                        gate.write(b"x")
                        result = await asyncio.wait_for(pending, 8)
                finally:
                    if not pending.done():
                        gate.write(b"x")
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
            code = "outcome_unknown" if committed else "runtime_capacity"
            assert (result.status_code, result.json()) == (503, {"detail": code})
    [operation] = await rows(consumers.sessions, PluginImportOperation)
    assert (operation.status, operation.error_code) == ("incomplete", code)
    assert operation.lease_owner is operation.admission_key is None
    records = await rows(consumers.sessions, PluginRecord)
    assert [record.import_id for record in records] == ([operation.id] if committed else [])
    assert worker.loaded.process.returncode is None


@pytest.mark.checkout_limit
async def test_worker_webhook_independent_projection_read_requires_its_own_credit(
    consumers, worker, tmp_path
):
    await exercise_webhook_projection_checkout(consumers, worker, tmp_path)


async def exercise_webhook_projection_checkout(consumers, worker, tmp_path):
    folder = tmp_path / "projection"
    folder.mkdir()
    source = (
        "from datetime import UTC, datetime, timedelta\n"
        "from app.core.plugin_sdk import ReadWindow\n"
        + SOURCE.replace(
            "    return result(len(body))",
            "    start = datetime(2094, 1, 1, tzinfo=UTC)\n"
            "    window = ReadWindow(start, start + timedelta(days=1))\n"
            '    await call.archive.query("steps", window=window)\n'
            "    return result(len(body))",
        )
    )
    await worker.load(project(folder, source, extensions=ALL, receiver=True))
    worker.registry.publish(worker.loaded.registrations)
    webhooks = consumers.app.state.plugin_api.extensions.webhooks
    webhooks.host = replace(
        webhooks.host,
        archive_context=lambda owner: PluginProjectionWriter(owner).archive_context(
            consumers.sessions
        ),
    )
    pool = consumers.sessions.kw["bind"].pool
    active = peak = 0

    def checkout(*args):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)

    def checkin(*args):
        nonlocal active
        active -= 1

    event.listen(pool, "checkout", checkout)
    event.listen(pool, "checkin", checkin)
    try:
        async with client(consumers.app) as api:
            result = await request(api, "webhook")
    finally:
        event.remove(pool, "checkout", checkout)
        event.remove(pool, "checkin", checkin)
    assert (connection_credits(consumers.sessions).limit, peak, active) == (1, 1, 0)
    assert (result.status_code, result.json()) == (503, {"detail": "ingress_failed"})
    [delivery] = await rows(consumers.sessions, PluginWebhookDelivery)
    [payload] = await rows(consumers.sessions, PluginPayload)
    assert (delivery.status, delivery.payload_id, payload.body) == ("pending", payload.id, BODY)
    assert not await rows(consumers.sessions, PluginRecord)


async def test_import_busy_handle_stays_a_callback_failure(consumers, worker, tmp_path):
    source_dir = tmp_path / "busy-handle"
    source_dir.mkdir()
    source = "from app.core.plugin_sdk_protocol import SdkError\n" + SOURCE.replace(
        '    if call.settings["mode"] == "after-import":',
        '    shape = {"key": "shape", "kind": "paper", "body": {}}\n'
        "    try:\n"
        "        async with call.archive.batch():\n"
        "            await call.archive.append_records([shape])\n"
        "    except SdkError as error:\n"
        '        assert error.args == ("transaction_busy",)\n'
        '        await call.secrets.read("observed_busy")\n'
        "        raise\n"
        "    if False:",
    )
    await worker.load(project(source_dir, source, extensions=ALL, receiver=True))
    worker.registry.publish(worker.loaded.registrations)
    async with client(consumers.app) as api:
        result = await request(api, "import")
    await consumers.signals.wait("observed_busy")
    assert (result.status_code, result.json()) == (400, {"detail": "import_failed"})
    [operation] = await rows(consumers.sessions, PluginImportOperation)
    assert (operation.status, operation.error_code) == ("failed", "import_failed")
    assert not await rows(consumers.sessions, PluginRecord)


@pytest.mark.parametrize("surface", ["route", "webhook", "import", "export", "sender"])
async def test_worker_uses_the_exact_admitted_deadline(consumers, worker, monkeypatch, surface):
    original_admit = consumers.runtime.admit
    proc = worker.loaded.process
    original_request = proc.request
    admitted, sent = [], []

    @asynccontextmanager
    async def admit(*args, **kwargs):
        async with original_admit(*args, **kwargs) as admission:
            admitted.append(admission.deadline)
            yield admission

    async def send(kind, payload, *, deadline, **kwargs):
        if kind is Kind.CALL:
            sent.append(deadline)
        return await original_request(kind, payload, deadline=deadline, **kwargs)

    monkeypatch.setattr(consumers.runtime, "admit", admit)
    monkeypatch.setattr(proc, "request", send)
    async with client(consumers.app) as api:
        reply = await request(api, surface)
    assert reply.status_code == 200
    assert len(admitted) == 1 and admitted == sent


async def test_sender_worker_is_reaped_by_parent_job_deadline(
    consumers, worker, monkeypatch, tmp_path
):
    phase = tmp_path / "sender-entered"
    folder = tmp_path / "deadline"
    folder.mkdir()
    source = SOURCE.replace(
        '    if call.settings["mode"] == "hold":\n        await blocked(call)',
        '    if call.settings["mode"] == "hold":\n'
        f"        Path({str(phase)!r}).write_bytes(b'x')\n"
        "        await asyncio.Event().wait()",
    )
    with ready_pipe(phase) as entered:
        await worker.load(project(folder, source, extensions=ALL, receiver=True))
        worker.registry.publish(worker.loaded.registrations)
        consumers.settings["mode"] = "hold"
        proc = worker.loaded.process
        original = proc.request
        wire = []

        async def record(*args, deadline, **kwargs):
            wire.append(deadline)
            return await original(*args, deadline=deadline, **kwargs)

        monkeypatch.setattr(proc, "request", record)
        service = consumers.app.state.plugin_api.extensions.sending
        with pytest.raises(WorkerUnavailable) as failure:
            async with consumers.runtime.admit(OWNER, timeout_seconds=1) as admission:
                with consumers.runtime.delivery(OWNER, "job:weekly", "paper-job"):
                    await service.from_job(OWNER, "ship", SELECTION)
        assert entered.is_set()
        assert failure.value.code is WorkerCode.TIMEOUT
        assert (wire, proc.returncode is not None) == ([admission.deadline], True)


@pytest.mark.parametrize("surface", ["route", "export"])
@pytest.mark.parametrize("worker_path", [False, True])
async def test_asgi_24_disconnect_follows_publication(
    consumers, worker, tmp_path, surface, worker_path
):
    source = SOURCE.replace(
        "    await gate(call)\n    return Download(selected(value).encode(), "
        '"text/plain", "selection.txt")',
        "    return await download(call)",
    )
    if worker_path:
        folder = tmp_path / "stream"
        folder.mkdir()
        await worker.load(project(folder, source, extensions=ALL, receiver=True))
        worker.registry.publish(worker.loaded.registrations)
    else:
        worker.registry.publish(in_process(worker, source))
    consumers.settings["mode"] = "stream-hold"
    receive = asyncio.Queue()
    body = json.dumps(SELECTION).encode() if surface == "export" else b""
    receive.put_nowait({"type": "http.request", "body": body})
    scope = (
        asgi_scope("POST", ROOT + "/exports/data-file")
        | {"headers": [(b"content-type", b"application/json")]}
        if surface == "export"
        else asgi_scope("GET", ROOT + "/attachment")
    )
    sent = []

    async def send(message):
        sent.append((message, consumers.runtime.in_use))

    task = asyncio.create_task(consumers.app(scope, receive.get, send))
    try:
        await consumers.signals.wait("read")
        receive.put_nowait({"type": "http.disconnect"})
        if worker_path:
            with pytest.raises(RuntimeError, match="^plugin_stream_interrupted$"):
                await asyncio.wait_for(task, 8)
        else:
            done, _ = await asyncio.wait((task,), timeout=0.1)
            assert not done
    finally:
        consumers.signals.release.set()
        await asyncio.gather(task, return_exceptions=True)
    if not worker_path:
        task.result()
    expected = [] if worker_path else [b"folded paper", b""]
    assert [message["body"] for message, _ in sent if "body" in message] == expected
    assert all(admission == 1 for _, admission in sent)
    if worker_path:
        async with client(consumers.app) as api:
            assert (await api.get(ROOT + "/closed")).json() == {"closed": 1}
    else:
        await consumers.signals.wait("read")
        await consumers.signals.wait("closed")
    assert consumers.runtime.in_use == 0


@pytest.mark.parametrize(
    ("surface", "declaration", "status", "code"),
    [
        ("route", "route(call)", 500, "route_failed"),
        ("webhook", "webhook(call, body)", 503, "ingress_failed"),
        ("import", "imported(call, chunks, operation)", 400, "import_failed"),
        ("export", "export(call, value)", 502, "export_failed"),
        ("sender", "send(call, value)", 502, "send_failed"),
    ],
)
async def test_worker_failure_mapping_requires_worker_publication(
    consumers, worker, surface, declaration, status, code
):
    header = f"async def {declaration}:"
    source = "from app.core.plugin_dispatch_errors import OutcomeUnknown\n" + SOURCE.replace(
        header, header + "\n    raise OutcomeUnknown()"
    )
    worker.registry.publish(in_process(worker, source))
    async with client(consumers.app) as api:
        result = await request(api, surface)
    assert (result.status_code, result.json()) == (status, {"detail": code})
    if surface == "webhook":
        [delivery] = await rows(consumers.sessions, PluginWebhookDelivery)
        assert (delivery.status, delivery.error_code) == ("pending", None)
