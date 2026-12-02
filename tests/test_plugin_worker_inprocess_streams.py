"""Worker-side downloads, import bodies and large callback results, driven in-process."""

import asyncio
from datetime import UTC, datetime

import pytest
from support.plugin_inprocess_worker_peer import Fail, FakeHost, StreamRefused

from app import plugin_worker_calls
from app.core import plugin_sdk as sdk
from app.core.plugin_byte_stream import ByteStreamProtocolError
from app.core.plugin_callback_readers import reader_out
from app.core.plugin_sdk_protocol import CheckoutUnavailable
from app.core.plugin_sdk_schema import Op
from app.core.plugin_sdk_values import window_out
from app.core.plugin_types import ArchiveBounds, CandidateKey, DeviceCandidate, ReadWindow
from app.core.plugin_wire import Kind, ReplyCode
from app.plugin_sdk_remote import remote_call
from app.plugin_sdk_remote_transport import Remote
from app.plugin_worker_calls import dispatch
from app.services.operations.plugin_registry import CallbackAddress

WINDOW = ReadWindow(datetime(2099, 1, 1, tzinfo=UTC), datetime(2099, 1, 2, tzinfo=UTC))
SUMMARY = dict(status="complete", records=1, new=1, rows=1, skipped=0, invalid=0)
CONTEXT = {
    "plugin_id": "fixture.worker",
    "caps": [],
    "handles": {},
    "metrics_result": None,
    "metrics_window": None,
}


async def chunks(*parts):
    for part in parts:
        yield part


class ClosingBody:
    """An author byte iterator that records, or fails, its close."""

    def __init__(self, *parts, fail_close=False):
        self.parts = list(parts)
        self.fail_close = fail_close
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.parts:
            raise StopAsyncIteration
        return self.parts.pop(0)

    async def aclose(self):
        self.closed = True
        if self.fail_close:
            raise RuntimeError("synthetic close failure")


def returning(value):
    seen = []

    async def callback(*args):
        seen.append(args)
        return value

    callback.seen = seen
    return callback


async def call(host, interface, callback, *, args=(), context=CONTEXT, slot="callback"):
    scope = host.call_scope(interface, slot, list(args), context)
    remote = Remote(scope)

    def factory(scope, fields):
        return remote_call(scope, fields, transport=remote)

    response = await dispatch(scope, CallbackAddress(interface, slot, 1), callback, factory, remote)
    return response, remote


def stream_reader(answer=None):
    received = {}

    async def responder(request):
        received["op"] = request.op
        received["args"] = request.args
        received["body"] = await request.read_stream()
        return answer

    return responder, received


async def test_route_download_streams_a_buffered_body_through_the_host():
    responder, received = stream_reader()
    host = FakeHost(responder)
    body = b"synthetic,row\n" * 10_000
    download = sdk.Download(body, "text/csv", "fixture.csv")
    response, remote = await call(host, "routes", returning(download))
    assert response.kind is Kind.OK
    assert response.payload == {"value": None}
    assert received["op"] is Op.DOWNLOAD
    assert received["body"] == body
    args = received["args"]
    assert (args["media_type"], args["filename"], args["buffered"]) == (
        "text/csv",
        "fixture.csv",
        True,
    )
    assert args["stream"]["length"] == len(body)
    assert remote.source is None
    assert remote.budget.open_count == 0


async def test_empty_buffered_download_ends_without_data():
    responder, received = stream_reader()
    host = FakeHost(responder)
    response, _ = await call(host, "routes", returning(sdk.Download(b"", "text/csv", "e.csv")))
    assert response.payload == {"value": None}
    assert received["body"] == b""
    assert received["args"]["stream"]["length"] == 0


async def test_exporter_download_streams_an_unbuffered_iterator():
    responder, received = stream_reader()
    host = FakeHost(responder)
    body = ClosingBody(b"first,", b"second")
    download = sdk.Download(body, "text/csv", "fixture.csv")
    response, _ = await call(host, "exporters", returning(download), args=[{}])
    assert response.payload == {"value": None}
    assert received["op"] is Op.EXPORT
    assert received["body"] == b"first,second"
    assert received["args"]["buffered"] is False
    assert "length" not in received["args"]["stream"]
    assert body.closed


@pytest.mark.parametrize(
    "download",
    [
        sdk.Download(b"x", None, "fixture.csv"),
        sdk.Download(b"x", "text/csv", 7),
        sdk.Download("not bytes", "text/csv", "fixture.csv"),
    ],
)
async def test_download_with_invalid_fields_is_an_invalid_download(download):
    host = FakeHost()
    response, _ = await call(host, "routes", returning(download))
    assert response.payload == {"code": ReplyCode.INVALID_DOWNLOAD.value}
    assert host.sent == []


async def test_invalid_download_still_closes_its_author_iterator():
    body = ClosingBody(b"never sent")
    host = FakeHost()
    response, _ = await call(host, "routes", returning(sdk.Download(body, None, "x.csv")))
    assert response.payload == {"code": ReplyCode.INVALID_DOWNLOAD.value}
    assert body.closed


async def test_buffered_download_over_the_limit_is_refused_before_streaming(monkeypatch):
    monkeypatch.setattr(plugin_worker_calls, "DOWNLOAD_LIMIT", 4)
    host = FakeHost()
    response, _ = await call(host, "routes", returning(sdk.Download(b"12345", "a/b", "x")))
    assert response.payload == {"code": ReplyCode.EXPORT_LIMIT.value}
    assert host.sent == []


@pytest.mark.parametrize(
    ("interface", "host_code", "expected"),
    [
        ("routes", "stream_limit", "export_limit"),
        ("routes", "invalid_stream", "invalid_download"),
        ("routes", "sdk_payload_budget", "invalid_download"),
        ("routes", "export_failed", "route_failed"),
        ("exporters", "export_failed", "export_failed"),
        ("exporters", "runtime_capacity", "runtime_capacity"),
    ],
)
async def test_host_download_refusals_map_to_the_download_vocabulary(
    interface, host_code, expected
):
    host = FakeHost(lambda request: Fail(host_code))
    download = sdk.Download(b"data", "text/plain", "fixture.txt")
    args = [{}] if interface == "exporters" else []
    response, remote = await call(host, interface, returning(download), args=args)
    assert response.payload == {"code": expected}
    assert remote.budget.open_count == 0


@pytest.mark.parametrize(
    ("interface", "expected"), [("routes", "route_failed"), ("exporters", "export_failed")]
)
async def test_failing_author_close_is_reported_as_the_callback_failure(interface, expected):
    body = ClosingBody(b"data", fail_close=True)
    host = FakeHost(lambda request: Fail("runtime_capacity"))
    args = [{}] if interface == "exporters" else []
    download = sdk.Download(body, "text/plain", "fixture.txt")
    response, _ = await call(host, interface, returning(download), args=args)
    assert response.payload == {"code": expected}
    assert body.closed


async def test_author_iterator_failure_reaches_the_host_as_export_failed():
    async def broken():
        yield b"first"
        raise RuntimeError("synthetic producer failure")

    refused = []

    async def responder(request):
        try:
            await request.read_stream()
        except StreamRefused as exc:
            refused.append(exc.frame.payload)
            return Fail(exc.frame.payload["code"])
        return None

    host = FakeHost(responder)
    response, _ = await call(host, "routes", returning(sdk.Download(broken(), "a/b", "x")))
    assert refused == [{"code": "export_failed"}]
    assert response.payload == {"code": "route_failed"}


async def test_author_chunk_that_is_not_bytes_is_an_invalid_stream():
    refused = []

    async def responder(request):
        try:
            await request.read_stream()
        except StreamRefused as exc:
            refused.append(exc.frame.payload)
            return Fail("invalid_stream")

    host = FakeHost(responder)
    body = ClosingBody("text chunk")
    response, _ = await call(
        host, "exporters", returning(sdk.Download(body, "a/b", "x")), args=[{}]
    )
    assert refused == [{"code": "invalid_stream"}]
    assert response.payload == {"code": "invalid_download"}


LARGE_DEVICES = [DeviceCandidate(CandidateKey("sample", "fixture", "x" * 2000), "Fixture")] * 80


async def test_large_reader_result_is_sent_as_a_callback_result_transfer():
    values = []

    async def responder(request):
        assert request.op is Op.CALL_RESULT
        values.append(await request.read_value(request.args["transfer"]))

    host = FakeHost(responder)
    response, remote = await call(
        host, "readers", returning(LARGE_DEVICES), args=[window_out(WINDOW)], slot="devices"
    )
    assert response.payload == {"value": None}
    assert values == [reader_out("devices", LARGE_DEVICES)]
    assert remote.streams.pending == {}
    assert remote.budget.open_count == 0


async def test_remote_route_result_reserves_the_http_json_tag():
    host = FakeHost()
    response, _ = await call(host, "routes", returning({"http_json": 1}))
    assert response.payload == {"value": {"http_json": '{"http_json":1}'}}


async def test_reader_result_over_the_call_value_limit_reports_payload_budget(monkeypatch):
    monkeypatch.setattr(plugin_worker_calls, "CALL_VALUE_LIMIT", 1024)
    host = FakeHost()
    response, _ = await call(
        host, "readers", returning(LARGE_DEVICES), args=[window_out(WINDOW)], slot="devices"
    )
    assert response.payload == {"code": ReplyCode.SDK_PAYLOAD_BUDGET.value}
    assert host.sent == []


async def test_route_result_over_the_json_output_budget_is_an_invalid_route_result():
    host = FakeHost()
    response, _ = await call(host, "routes", returning({"rows": ["x" * 1000] * 200}))
    assert response.payload == {"code": ReplyCode.INVALID_ROUTE_RESULT.value}
    assert host.sent == []


async def test_host_refusing_a_large_result_fails_the_callback():
    host = FakeHost(lambda request: Fail("sdk_payload_budget"))
    response, remote = await call(
        host, "readers", returning(LARGE_DEVICES), args=[window_out(WINDOW)], slot="devices"
    )
    assert response.payload == {"code": "sdk_payload_budget"}
    assert host.ops == [Op.CALL_RESULT]
    assert remote.budget.open_count == 0


async def test_import_callback_reads_its_body_from_the_host_stream():
    host = FakeHost(lambda request: host.byte_source(chunks(b"first ", b"second"), 64))
    seen = []

    async def importer(call, reader, operation):
        seen.append((operation, b"".join([chunk async for chunk in reader])))
        return SUMMARY

    response, _ = await call(host, "imports", importer)
    assert response.payload == {"value": SUMMARY}
    assert seen == [(None, b"first second")]
    assert host.ops == [Op.IMPORT_BODY]


async def test_unread_import_body_is_closed_after_the_callback():
    body = ClosingBody(b"unread")
    host = FakeHost(lambda request: host.byte_source(body, 64))
    response, _ = await call(host, "imports", returning(SUMMARY))
    assert response.payload == {"value": SUMMARY}
    assert host.pulls == [(Kind.CLOSE, {"stream": 1000})]
    assert body.closed


class FailingClose:
    """A host stream whose close reports the retained source failure."""

    def __init__(self, code):
        self.code = code

    async def serve(self, kind, payload):
        assert kind is Kind.CLOSE
        return Kind.ERR, {"code": self.code}


async def test_import_body_failure_on_close_is_left_for_the_host_to_report():
    host = FakeHost(lambda request: {"stream": 5, "encoding": "bytes", "limit": 8})
    host.sources[5] = FailingClose("import_body_failed")
    response, _ = await call(host, "imports", returning(SUMMARY))
    assert response.payload == {"value": SUMMARY}


async def test_malformed_import_body_descriptor_is_a_protocol_error():
    host = FakeHost(lambda request: {"stream": 0, "encoding": "bytes", "limit": 8})
    with pytest.raises(ByteStreamProtocolError):
        await call(host, "imports", returning(SUMMARY))


async def test_import_body_request_refused_by_the_host_fails_the_call():
    host = FakeHost(lambda request: Fail("sdk_unavailable"))
    callback = returning(SUMMARY)
    response, _ = await call(host, "imports", callback)
    assert response.payload == {"code": "sdk_unavailable"}
    assert callback.seen == []


async def test_factory_checkout_failure_maps_to_checkout_unavailable():
    host = FakeHost()
    scope = host.call_scope("routes", "callback", [], {})

    def factory(scope, fields):
        raise CheckoutUnavailable()

    response = await dispatch(
        scope, CallbackAddress("routes", "callback", 1), returning({}), factory
    )
    assert response.payload == {"code": "checkout_unavailable"}


@pytest.mark.parametrize(
    ("interface", "expected"), [("routes", "route_failed"), ("jobs", "callback_failed")]
)
async def test_callback_cancelled_by_author_code_is_a_callback_failure(interface, expected):
    host = FakeHost()

    async def cancelled(*args):
        raise asyncio.CancelledError()

    response, _ = await call(host, interface, cancelled)
    assert response.payload == {"code": expected}


async def test_callback_cancellation_propagates_once_the_channel_is_done():
    host = FakeHost()
    host.channel.done.set_result(None)

    async def cancelled(*args):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await call(host, "routes", cancelled)


@pytest.mark.parametrize("exc", [ByteStreamProtocolError(), MemoryError()])
async def test_protocol_and_memory_errors_are_not_converted(exc):
    host = FakeHost()

    async def failing(*args):
        raise exc

    with pytest.raises(type(exc)):
        await call(host, "routes", failing)


async def test_reader_archive_bounds_result_uses_the_remote_inline_path():
    host = FakeHost()
    response, _ = await call(
        host,
        "readers",
        returning(ArchiveBounds()),
        args=[window_out(WINDOW)],
        slot="archive_bounds",
    )
    assert response.payload == {"value": {"earliest": None, "latest": None}}
