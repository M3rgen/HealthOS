"""Exercise both published registrations through the actual HTTP consumers."""

import ast
import asyncio
import json
import os
import signal
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest
from support.loop_clock import advance_loop_clock
from support.plugin_dispatch_ingress import MEDIA, OWNER, ready_pipe
from support.plugin_dispatch_project import project
from support.plugin_http_consumers import (
    BODY,
    OTHER,
    PEER,
    ROOT,
    SELECTION,
    SOURCE,
    request,
    rows,
    setup_consumers,
    verify_success,
)
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_dispatch import client
from test_plugin_dispatch_process import in_process
from test_plugin_http import Transport
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core.plugin_dispatch_errors import OutcomeUnknown
from app.core.plugin_dispatch_port import InProcessDispatch
from app.core.plugin_types import DEFAULT_BUDGETS
from app.core.plugin_wire import ROOT_CALL_LIMIT
from app.models.plugin_archive import (
    PluginImportOperation,
    PluginPayload,
    PluginRecord,
    PluginWebhookDelivery,
)
from app.models.plugins import PluginSendDelivery
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker

# Longer than the 8 s wait for the plugin to reach its gate, so the budget cannot expire first.
TIMEOUT_BUDGET = 9


@pytest.fixture
async def consumers(archive_sessions, capacity, worker, tmp_path):
    return await setup_consumers(archive_sessions, capacity, worker, tmp_path)


@pytest.mark.parametrize("surface", ["route", "webhook", "import", "export", "sender"])
async def test_http_consumer_uses_matching_published_path(consumers, worker, surface):
    worker_snapshot = worker.loaded.registrations
    results = []
    async with client(consumers.app) as api:
        for index, snapshot in enumerate((worker_snapshot, in_process(worker, SOURCE))):
            worker.registry.publish(snapshot)
            if surface == "sender" and index:
                consumers.transport.responses.extend(Transport().responses)
            result = await request(api, surface, key=f"receipt-{index}")
            verify_success(result, surface)
            results.append(result.content)
    if surface != "sender":
        assert results[0] == results[1]
    if surface == "sender":
        first, second = consumers.transport.requests
        assert (first.method, first.target, first.body) == (
            second.method,
            second.target,
            second.body,
        )
        assert first.body == b'{"demo":"paper triangles"}'
    if surface == "webhook":
        assert {item.status for item in await rows(consumers.sessions, PluginWebhookDelivery)} == {
            "succeeded"
        }
    if surface == "import":
        assert {item.status for item in await rows(consumers.sessions, PluginImportOperation)} == {
            "succeeded"
        }


async def assert_isolated(api):
    assert (await api.get(f"/api/plugins/{OTHER}/live")).json() == {"neighbor": True}
    assert (await api.get("/health/live")).json()["status"] == "ok"


async def assert_failed_state(consumers, surface, mode):
    if surface == "webhook":
        [delivery] = await rows(consumers.sessions, PluginWebhookDelivery)
        [payload] = await rows(consumers.sessions, PluginPayload)
        assert (delivery.status, delivery.error_code, payload.body) == ("pending", None, BODY)
        assert not await rows(consumers.sessions, PluginRecord)
    elif surface == "import":
        [operation] = await rows(consumers.sessions, PluginImportOperation)
        code = {
            "capacity": "runtime_capacity",
            "death": "worker_unavailable",
            "timeout": "callback_timeout",
        }[mode]
        assert (operation.status, operation.error_code, operation.lease_owner) == (
            "incomplete",
            code,
            None,
        )
    elif surface == "sender":
        assert not await rows(consumers.sessions, PluginSendDelivery)
        assert consumers.transport.requests == []


async def saturate(api, signals):
    tasks = [asyncio.create_task(api.get(ROOT + "/hold")) for _ in range(ROOT_CALL_LIMIT)]
    for _ in tasks:
        await signals.wait("sample_token")
    return tasks


async def broken_call(api, consumers, worker, surface, mode, tmp_path):
    if mode == "capacity":
        held = await saturate(api, consumers.signals)
        try:
            result = await request(api, surface)
            assert all(not task.done() for task in held)
            await assert_isolated(api)
            return result
        finally:
            consumers.signals.release.set()
            assert all(item.json() == {"state": "released"} for item in await asyncio.gather(*held))

    consumers.settings["mode"] = "hold" if mode == "death" else "timeout"
    if mode == "timeout":
        # The budget runs from admission, so it also covers the import lease, the CALL and the
        # plugin's steps up to its gate. A 2 s budget ran out there on a loaded CI runner and the
        # gate was never reached. Outlast the gate wait; the clock jumps once the plugin is there.
        consumers.runtime.budgets = replace(
            DEFAULT_BUDGETS, callback_seconds=TIMEOUT_BUDGET, job_seconds=TIMEOUT_BUDGET
        )
    with ExitStack() as stack:
        if surface == "webhook":
            # Signal from the worker without asking the locked delivery to borrow another credit.
            pipe = tmp_path / "webhook-entered"
            consumers.settings["webhook_phase"] = str(pipe)
            entered = asyncio.wait_for(stack.enter_context(ready_pipe(pipe)).wait(), 8)
        else:
            entered = consumers.signals.wait("sample_token" if mode == "death" else "begin_timeout")
        call = asyncio.create_task(request(api, surface))
        gate = asyncio.ensure_future(entered)
        try:
            await asyncio.wait((gate, call), return_when=asyncio.FIRST_COMPLETED)
            if not gate.done():
                early = call.result()
                pytest.fail(f"returned before the plugin's gate: {early.status_code} {early.text}")
            await gate
            if mode == "death":
                await assert_isolated(api)
                os.kill(worker.loaded.process.pid, signal.SIGKILL)
            if mode == "timeout":
                # The plugin is at its gate and spins from here without acknowledging
                # cancellation. Only the host's absolute deadline, set at admission, can end it.
                advance_loop_clock(TIMEOUT_BUDGET)
            return await asyncio.wait_for(call, 8)
        finally:
            consumers.settings.pop("webhook_phase", None)
            for task in (gate, call):
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("surface", ["route", "webhook", "import", "export", "sender"])
@pytest.mark.parametrize("mode", ["capacity", "death", "timeout"])
async def test_worker_failure_decision_is_local_to_one_consumer(
    consumers, worker, tmp_path, surface, mode
):
    peer_dir = tmp_path / "peer"
    peer_dir.mkdir()
    peer = PluginWorker(tmp_path / "peer-worker")
    try:
        await peer.load(project(peer_dir, PEER, plugin_id=OTHER))
        worker.registry.publish(peer.loaded.registrations)
        async with client(consumers.app) as api:
            failed = await broken_call(api, consumers, worker, surface, mode, tmp_path)
            if mode == "timeout" and surface not in {"import", "webhook"}:
                assert (failed.status_code, failed.json()) == (
                    504,
                    {"detail": "plugin_callback_timeout"},
                )
            else:
                assert failed.status_code == 503, failed.text
                detail = failed.json()["detail"]
                if surface != "webhook":
                    assert (
                        detail
                        == {
                            "capacity": "runtime_capacity",
                            "death": "worker_unavailable",
                            "timeout": "callback_timeout",
                        }[mode]
                    )
            await assert_failed_state(consumers, surface, mode)
            await assert_isolated(api)
            assert consumers.runtime.in_use == 0
            if mode == "timeout":
                # The answer does not wait for the kill to be reaped; the host still has to do it.
                await asyncio.wait_for(worker.loaded.process.wait_closed(), 8)
                assert worker.loaded.process.returncode is not None
            if mode != "capacity":
                await worker.load(consumers.source)
                worker.registry.publish(worker.loaded.registrations)
            consumers.settings["mode"] = "normal"
            consumers.runtime.budgets = DEFAULT_BUDGETS
            verify_success(await request(api, surface), surface)
            if surface == "webhook":
                [delivery] = await rows(consumers.sessions, PluginWebhookDelivery)
                assert delivery.status == "succeeded"
                assert len(await rows(consumers.sessions, PluginRecord)) == 1
            if surface == "sender":
                assert len(consumers.transport.requests) == 1
    finally:
        await peer.close()


async def test_sender_death_after_delivery_resolves_same_receipt(consumers, worker):
    consumers.settings["mode"] = "after-send"
    async with client(consumers.app) as api:
        task = asyncio.create_task(request(api, "sender"))
        try:
            await consumers.signals.wait("sample_token")
            [delivery] = await rows(consumers.sessions, PluginSendDelivery)
            assert delivery.status == "delivered"
            os.kill(worker.loaded.process.pid, signal.SIGKILL)
            delivered = await asyncio.wait_for(task, 8)
            assert delivered.status_code == 200
            assert delivered.json()["id"] == delivery.id
            assert (await request(api, "sender")).json() == delivered.json()
            assert len(consumers.transport.requests) == 1
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_webhook_invalid_summary_rolls_back_both_paths(consumers, worker):
    consumers.settings["mode"] = "invalid"
    async with client(consumers.app) as api:
        for snapshot, body in (
            (worker.loaded.registrations, BODY),
            (in_process(worker, SOURCE), b"cardboard circles"),
        ):
            worker.registry.publish(snapshot)
            invalid = await request(api, "webhook", key=body.decode(), body=body)
            assert (invalid.status_code, invalid.json()) == (400, {"detail": "invalid_delivery"})
    assert not await rows(consumers.sessions, PluginRecord)
    assert len(await rows(consumers.sessions, PluginPayload)) == 2
    assert {item.status for item in await rows(consumers.sessions, PluginWebhookDelivery)} == {
        "failed"
    }


async def test_import_file_can_exceed_http_input_cap(consumers, worker, tmp_path):
    imports = consumers.app.state.plugin_api.extensions.imports
    file_path = tmp_path / "geometry.bin"
    data = BODY * 6
    file_path.write_bytes(data)
    async with client(consumers.app) as api:
        for snapshot in (worker.loaded.registrations, in_process(worker, SOURCE)):
            worker.registry.publish(snapshot)
            too_large = await request(api, "import", body=data)
            assert (too_large.status_code, too_large.json()) == (413, {"detail": "body_limit"})
            result = await imports.file(OWNER, "upload", file_path)
            assert result["records"] == len(data)


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("raise", (500, "route_failed")), ("invalid", (502, "invalid_route_result"))],
)
async def test_route_retains_callback_and_invalid_result_status(consumers, worker, mode, expected):
    consumers.settings["mode"] = mode
    async with client(consumers.app) as api:
        for snapshot in (worker.loaded.registrations, in_process(worker, SOURCE)):
            worker.registry.publish(snapshot)
            result = await request(api, "route")
            assert (result.status_code, result.json()["detail"]) == expected


def asgi_scope(method, path):
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "scheme": "http",
        "method": method,
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [],
    }


@pytest.mark.parametrize("surface", ["head", "export"])
async def test_attachment_holds_admission_through_final_send(consumers, surface):
    consumers.settings["mode"] = "stream-hold"
    request_messages = asyncio.Queue()
    method, path, body = "HEAD", ROOT + "/attachment", b""
    headers = []
    if surface == "export":
        method, path = "POST", ROOT + "/exports/data-file"
        body = json.dumps(SELECTION).encode()
        headers = [(b"content-type", b"application/json")]
    request_messages.put_nowait({"type": "http.request", "body": body})
    last_send, complete = asyncio.Event(), asyncio.Event()
    messages = []

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            last_send.set()
            await complete.wait()

    task = asyncio.create_task(
        consumers.app(asgi_scope(method, path) | {"headers": headers}, request_messages.get, send)
    )
    try:
        await asyncio.wait_for(last_send.wait(), 8)
        assert consumers.runtime.in_use == 1
        assert consumers.signals.calls.empty()
        assert messages[-1]["body"] == b""
    finally:
        complete.set()
        await asyncio.wait_for(task, 8)
    if surface == "head":
        await consumers.signals.wait("closed")
    else:
        assert [item["body"] for item in messages if item.get("more_body")] == [b"paper triangles"]
    assert consumers.runtime.in_use == 0


async def test_disconnect_releases_blocked_route_producer(consumers):
    consumers.settings["mode"] = "stream-hold"
    receive = asyncio.Queue()
    receive.put_nowait({"type": "http.request", "body": b""})
    sent = []

    async def send(message):
        sent.append(message)

    task = asyncio.create_task(
        consumers.app(asgi_scope("GET", ROOT + "/attachment"), receive.get, send)
    )
    try:
        await consumers.signals.wait("read")
        assert consumers.runtime.in_use == 1
        receive.put_nowait({"type": "http.disconnect"})
        with pytest.raises(RuntimeError, match="^plugin_stream_interrupted$"):
            await asyncio.wait_for(task, 8)
        assert [item["type"] for item in sent] == ["http.response.start"]
        assert consumers.runtime.in_use == 0
        async with client(consumers.app) as api:
            assert (await api.get(ROOT + "/closed")).json() == {"closed": 1}
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    ("module", "method"),
    [
        ("api/plugin_dispatch", "route"),
        ("services/providers/plugin_webhooks", "webhook"),
        ("services/providers/plugin_imports", "import_file"),
        ("services/operations/plugin_export", "export"),
        ("services/operations/plugin_sending", "sender"),
        ("api/plugin_extension_http", None),
        ("api/plugin_webhooks", None),
        ("api/plugin_imports", None),
        ("services/providers/plugin_ingress", None),
        ("services/providers/plugin_import_parsing", None),
    ],
)
def test_extension_does_not_call_a_registered_callback_directly(module, method):
    path = Path(__file__).resolve().parents[1] / "app" / (module + ".py")
    tree = ast.parse(path.read_text())
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    registrations = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "callback"
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "registration"
    ]
    proxy = [
        node
        for node in calls
        if isinstance(node.func, ast.Attribute)
        and node.func.attr == method
        and isinstance(node.func.value, ast.Call)
        and isinstance(node.func.value.func, ast.Name)
        and node.func.value.func.id == "dispatch_for"
    ]
    if method is not None:
        [invocation] = proxy
        assert registrations == [invocation.args[0]]
    else:
        assert not registrations
    for node in calls:
        assert not (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "callback"
            or isinstance(node.func, ast.Name)
            and node.func.id == "callback"
        ), ast.unparse(node)


async def test_import_has_independent_declared_length_and_input_cap(consumers, worker):
    async with client(consumers.app) as api:
        for snapshot in (worker.loaded.registrations, in_process(worker, SOURCE)):
            worker.registry.publish(snapshot)
            result = await api.post(
                ROOT + "/imports/upload",
                content=BODY,
                headers={"content-type": MEDIA.decode(), "content-length": str(len(BODY) + 1)},
            )
            assert (result.status_code, result.json()) == (400, {"detail": "invalid_length"})
    operations = await rows(consumers.sessions, PluginImportOperation)
    assert len(operations) == 2
    assert {(item.status, item.error_code) for item in operations} == {("failed", "invalid_length")}


async def test_unknown_webhook_outcome_fences_the_original_delivery(consumers, worker):
    class DispatchWithUnknownOutcome(InProcessDispatch):
        calls = 0

        async def webhook(self, proxy, call, body, *, deadline):
            self.calls += 1
            await super().webhook(proxy, call, body, deadline=deadline)
            raise OutcomeUnknown()

    dispatch = DispatchWithUnknownOutcome()
    worker.registry.publish(replace(in_process(worker, SOURCE), dispatch=dispatch))
    async with client(consumers.app) as api:
        for _ in range(2):
            result = await request(api, "webhook")
            assert (result.status_code, result.json()) == (503, {"detail": "outcome_unknown"})
    [delivery] = await rows(consumers.sessions, PluginWebhookDelivery)
    assert (delivery.status, delivery.error_code, dispatch.calls) == (
        "pending",
        "outcome_unknown",
        1,
    )
    assert not await rows(consumers.sessions, PluginRecord)
    assert len(await rows(consumers.sessions, PluginPayload)) == 1


async def test_sender_retains_the_job_origin_and_reuses_its_receipt(consumers, worker):
    service = consumers.app.state.plugin_api.extensions.sending
    key = "invented-job-run"
    async with consumers.runtime.admit(OWNER, expected=worker.loaded.registrations):
        with consumers.runtime.delivery(OWNER, "job:weekly", key):
            sent = await service.from_job(OWNER, "ship", SELECTION)
            duplicate = await service.from_job(OWNER, "ship", SELECTION)
    assert duplicate == sent
    assert (sent.status, sent.attempts) == ("delivered", 1)
    assert len(consumers.transport.requests) == 1
