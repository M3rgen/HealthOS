"""Value-free HTTP envelopes for plugin extensions: error mapping, JSON bodies, responses."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.api import plugin_extension_http as http
from app.core.plugin_dispatch_errors import OutcomeUnknown, WorkerCapacity, WorkerUnavailable
from app.core.plugin_operation_errors import IngressError, SendError
from app.core.plugin_wire import WorkerCode
from app.services.operations.plugin_export import ExportError
from app.services.synchronization.plugin_runtime import PluginRuntimeError


async def _mapped(error):
    with pytest.raises(http.ExtensionError) as raised:
        async with http.errors():
            raise error
    assert raised.value.headers == http.NO_STORE
    return raised.value.status_code, raised.value.detail


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http.InvalidRouteResult(), (502, "invalid_route_result")),
        (IngressError(429, "receiver_rate_limit"), (429, "receiver_rate_limit")),
        (IngressError(500, "body_limit"), (503, "body_limit")),
        (IngressError(400, "synthetic_private_detail"), (400, "ingress_failed")),
        (ExportError("invalid_selection"), (400, "invalid_selection")),
        (ExportError("download_truncated"), (502, "export_failed")),
        (SendError("invalid_delivery_key"), (400, "invalid_send")),
        (SendError("send_busy"), (409, "delivery_conflict")),
        (SendError("service_unapproved"), (403, "send_refused")),
        (SendError("intake_capacity"), (503, "send_unavailable")),
        (SendError("transport_failed"), (502, "send_failed")),
        (OutcomeUnknown(), (503, "outcome_unknown")),
        (WorkerCapacity(), (503, "runtime_capacity")),
        (WorkerUnavailable(WorkerCode.TIMEOUT), (504, "plugin_callback_timeout")),
        (WorkerUnavailable(WorkerCode.CRASHED), (503, "worker_unavailable")),
        (PluginRuntimeError("callback_timeout"), (504, "plugin_callback_timeout")),
        (PluginRuntimeError("plugin_unavailable"), (404, "plugin_unavailable")),
        (PluginRuntimeError("runtime_capacity"), (503, "plugin_unavailable")),
        (LookupError("synthetic 72 bpm"), (503, "extension_unavailable")),
    ],
)
async def test_extension_errors_become_fixed_codes(error, expected):
    assert await _mapped(error) == expected


@pytest.mark.parametrize(
    ("raw", "value"),
    [(b'{"a": [1, 2]}', {"a": [1, 2]}), (b"[]", []), (b"7", 7)],
)
def test_json_bodies_are_parsed_as_bounded_values(raw, value):
    assert http.parse_json(raw) == value


@pytest.mark.parametrize(
    "raw",
    [b'{"a": 1, "a": 2}', b"{", b"\xff", b"[" * 5_000 + b"]" * 5_000, b'{"x": NaN}'],
    ids=["duplicate", "truncated", "utf8", "deep", "nan"],
)
def test_invalid_json_bodies_are_refused(raw):
    with pytest.raises(http.ExtensionError) as raised:
        http.parse_json(raw)
    assert (raised.value.status_code, raised.value.detail) == (400, "invalid_json")


def _request(body_parts, headers=()):
    messages = [
        {"type": "http.request", "body": part, "more_body": index < len(body_parts) - 1}
        for index, part in enumerate(body_parts)
    ]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(name.lower(), value) for name, value in headers],
        "query_string": b"",
    }
    return Request(scope, receive)


async def test_body_is_read_within_its_limit_and_declared_length():
    request = _request([b"ab", b"cd"], [(b"content-length", b"4")])
    assert await http.body(request, 10) == b"abcd"


@pytest.mark.parametrize(
    ("parts", "headers", "status", "code"),
    [
        ([b"abcdef"], [], 413, "body_limit"),
        ([b"ab"], [(b"content-length", b"3")], 400, "invalid_length"),
    ],
)
async def test_bodies_over_the_limit_or_short_of_their_length_are_refused(
    parts, headers, status, code
):
    with pytest.raises(http.ExtensionError) as raised:
        await http.body(_request(parts, headers), 5)
    assert (raised.value.status_code, raised.value.detail) == (status, code)


async def test_selection_needs_one_json_object():
    request = _request([b'{"days": 3}'], [(b"content-type", b"application/json; charset=utf-8")])
    assert await http.selection_request(request) == {"days": 3}
    for parts, headers, status, code in (
        ([b"{}"], [(b"content-type", b"text/plain")], 415, "unsupported_media"),
        ([b"{}"], [], 415, "unsupported_media"),
        ([b"[1]"], [(b"content-type", b"application/json")], 400, "invalid_selection"),
    ):
        with pytest.raises(http.ExtensionError) as raised:
            await http.selection_request(_request(parts, headers))
        assert (raised.value.status_code, raised.value.detail) == (status, code)


class _Sent:
    def __init__(self):
        self.messages = []

    async def __call__(self, message):
        self.messages.append(message)

    @property
    def status(self):
        return self.messages[0]["status"]

    @property
    def body(self):
        return b"".join(m.get("body", b"") for m in self.messages[1:])


async def _receive():
    return {"type": "http.disconnect"}


SCOPE = {"type": "http", "method": "GET", "path": "/", "headers": [], "asgi": {"version": "3.0"}}


async def test_scoped_response_reports_an_error_before_the_response_starts():
    @asynccontextmanager
    async def opening():
        raise PluginRuntimeError("plugin_unavailable")
        yield

    sent = _Sent()
    await http.ScopedResponse(opening)(SCOPE, _receive, sent)
    assert sent.status == 404
    assert json.loads(sent.body) == {"detail": "plugin_unavailable"}
    assert dict(sent.messages[0]["headers"])[b"cache-control"] == b"no-store"


async def test_scoped_response_passes_a_successful_response_through():
    @asynccontextmanager
    async def opening():
        yield http.private_json({"ok": True})

    sent = _Sent()
    await http.ScopedResponse(opening)(SCOPE, _receive, sent)
    assert sent.status == 200
    assert json.loads(sent.body) == {"ok": True}


async def test_scoped_response_failing_after_its_start_interrupts_the_stream():
    class Failing(JSONResponse):
        async def __call__(self, scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            raise LookupError("synthetic")

    @asynccontextmanager
    async def opening():
        yield Failing({})

    with pytest.raises(RuntimeError, match="plugin_stream_interrupted"):
        await http.ScopedResponse(opening)(SCOPE, _receive, _Sent())


async def test_worker_stream_closes_when_the_client_disconnects_first():
    started = asyncio.Event()

    async def chunks():
        started.set()
        yield b"first"
        await asyncio.Event().wait()

    async def receive():
        await started.wait()
        return {"type": "http.disconnect"}

    response = http.WorkerStreamingResponse(chunks(), media_type="text/plain")
    scope = SCOPE | {"asgi": {"version": "3.0", "spec_version": "2.4"}}
    with pytest.raises(http.ExtensionError) as raised:
        await response(scope, receive, _Sent())
    assert raised.value.detail == "extension_unavailable"


async def test_worker_stream_completes_normally():
    async def chunks():
        yield b"a"
        yield b"b"

    async def receive():
        await asyncio.Event().wait()

    sent = _Sent()
    response = http.WorkerStreamingResponse(chunks(), media_type="text/plain")
    await response(SCOPE | {"asgi": {"version": "3.0", "spec_version": "2.4"}}, receive, sent)
    assert sent.status == 200
    assert sent.body == b"ab"
