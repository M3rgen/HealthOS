"""Callback exchange state: import bodies, call results, downloads and their stream credits."""

import asyncio

import pytest

from app.core import plugin_byte_stream as byte_stream
from app.core.plugin_byte_stream import ByteSource, StreamFailure
from app.core.plugin_sdk import Download
from app.core.plugin_sdk_protocol import Op, SdkError
from app.core.plugin_sdk_transfer import Transfers, encode_value
from app.core.plugin_wire import Frame, Kind, ReplyCode
from app.core.plugin_wire_values import WireError
from app.plugin_dispatch_streams import (
    CallbackExchange,
    DownloadOutput,
    DownloadRequest,
    collect_download,
)

EPOCH = "0" * 32


async def chunks(*items):
    for item in items:
        yield item


class Failing:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise RuntimeError("provider failure")

    async def aclose(self):
        raise RuntimeError("close failure")


def make_pull(transfers: Transfers):
    async def pull(kind, payload):
        reply_kind, reply = transfers.serve(Frame(kind, 1, None, EPOCH, payload))
        return Frame(reply_kind, 1, None, EPOCH, reply)

    return pull


def test_exchange_without_input_has_no_incoming_source_and_validates_limits():
    assert CallbackExchange("jobs").incoming is None
    with pytest.raises(ValueError, match="invalid import input limit"):
        CallbackExchange("imports", chunks=chunks(b"a"), input_limit=-1)
    with pytest.raises(ValueError):
        CallbackExchange("imports", chunks=chunks(b"a"), input_limit=2**53)


async def test_replay_page_is_normalizer_only_and_marks_the_input_opened():
    exchange = CallbackExchange("normalizers", chunks=chunks(b"a"), input_limit=10)
    page = exchange.replay_page()
    assert page["encoding"] == "records" and exchange.opened_input
    for other in (CallbackExchange("imports", chunks=chunks()), CallbackExchange("normalizers")):
        with pytest.raises(WireError):
            other.replay_page()


async def test_input_requires_an_opened_body_and_serves_chunks_then_releases_the_credit():
    exchange = CallbackExchange("imports", chunks=chunks(b"abc"), input_limit=10)
    with pytest.raises(WireError):
        await exchange.input(Kind.NEXT, {"stream": 2**53 - 1, "offset": 0})
    with pytest.raises(WireError):
        await CallbackExchange("imports").input(Kind.NEXT, {"stream": 1, "offset": 0})
    descriptor = await exchange.handle(Op.IMPORT_BODY, {}, None)  # type: ignore[arg-type]
    assert descriptor["encoding"] == "bytes" and exchange.budget.open_count == 1
    ident = descriptor["stream"]
    first = await exchange.input(Kind.NEXT, {"stream": ident, "offset": 0})
    assert first.kind is Kind.DATA
    end = await exchange.input(Kind.NEXT, {"stream": ident, "offset": 3})
    assert (end.kind, end.payload) == (Kind.END, {"total": 3})
    assert exchange.budget.open_count == 0 and exchange.input_credit is False


async def test_input_reports_producer_failures_without_leaking_their_text():
    exchange = CallbackExchange("imports", chunks=Failing(), input_limit=10)
    descriptor = await exchange.handle(Op.IMPORT_BODY, {}, None)  # type: ignore[arg-type]
    reply = await exchange.input(Kind.NEXT, {"stream": descriptor["stream"], "offset": 0})
    assert (reply.kind, reply.payload) == (Kind.ERR, {"code": ReplyCode.IMPORT_BODY_FAILED.value})
    assert isinstance(exchange.input_error, RuntimeError)
    with pytest.raises(RuntimeError, match="provider failure"):
        exchange.value(None)


async def test_input_reports_limit_overflow_as_a_stream_code():
    exchange = CallbackExchange("imports", chunks=chunks(b"toolong"), input_limit=3)
    descriptor = await exchange.handle(Op.IMPORT_BODY, {}, None)  # type: ignore[arg-type]
    reply = await exchange.input(Kind.NEXT, {"stream": descriptor["stream"], "offset": 0})
    assert reply.payload == {"code": ReplyCode.STREAM_LIMIT.value}


async def test_close_closes_the_body_and_surfaces_close_failures_once():
    exchange = CallbackExchange("imports", chunks=Failing(), input_limit=10)
    await exchange.handle(Op.IMPORT_BODY, {}, None)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="close failure"):
        await exchange.close()
    assert exchange.budget.open_count == 0
    await CallbackExchange("jobs").close()

    already = CallbackExchange("imports", chunks=Failing(), input_limit=10)
    already.input_error = RuntimeError("earlier")
    await already.close()


async def test_import_body_is_only_available_once_to_imports():
    for interface, source in (("jobs", None), ("imports", None)):
        exchange = CallbackExchange(interface, chunks=source)
        with pytest.raises(SdkError, match="sdk_unavailable"):
            await exchange.handle(Op.IMPORT_BODY, {}, None)  # type: ignore[arg-type]
    exchange = CallbackExchange("jobs", chunks=chunks())
    with pytest.raises(SdkError):
        await exchange.handle(Op.IMPORT_BODY, {}, None)  # type: ignore[arg-type]
    exchange = CallbackExchange("imports", chunks=chunks(), input_limit=5)
    await exchange.handle(Op.IMPORT_BODY, {}, None)  # type: ignore[arg-type]
    with pytest.raises(SdkError):
        await exchange.handle(Op.IMPORT_BODY, {}, None)  # type: ignore[arg-type]


async def test_input_credit_comes_from_the_shared_stream_budget():
    exchange = CallbackExchange("imports", chunks=chunks(), input_limit=5)
    exchange.budget.open_count = byte_stream.OPEN_STREAM_LIMIT
    with pytest.raises(SdkError, match="runtime_capacity"):
        await exchange.handle(Op.IMPORT_BODY, {}, None)  # type: ignore[arg-type]


async def test_transfers_share_the_parent_budget_and_reserve_the_opened_input():
    parent = CallbackExchange("jobs")
    child = CallbackExchange("imports", chunks=chunks(), input_limit=5)
    transfers = child.transfers(parent)
    assert child.budget is parent.budget and transfers.budget is parent.budget
    child.opened_input = True
    child.transfers(None)
    assert child.input_credit and child.budget.open_count == 1
    child.budget.open_count = byte_stream.OPEN_STREAM_LIMIT
    other = CallbackExchange("imports", chunks=chunks(), input_limit=5)
    other.opened_input = True
    other.budget = child.budget
    with pytest.raises(SdkError):
        other.transfers(None)


@pytest.mark.parametrize("interface", ["readers", "routes", "umay", "sources", "metrics"])
async def test_call_result_is_pulled_once_and_replaces_the_terminal(interface):
    transfers = Transfers()
    payload = encode_value({"a": [1, 2]}, 1000)
    descriptor = transfers.open(payload)
    exchange = CallbackExchange(interface)
    await exchange.handle(Op.CALL_RESULT, {"transfer": descriptor}, make_pull(transfers))
    assert exchange.result == {"a": [1, 2]}
    assert exchange.value(None) == {"a": [1, 2]}
    with pytest.raises(WireError):
        exchange.value("also returned")
    with pytest.raises(SdkError):
        await exchange.handle(Op.CALL_RESULT, {"transfer": descriptor}, make_pull(transfers))


async def test_call_result_is_refused_for_interfaces_that_return_nothing():
    with pytest.raises(SdkError):
        await CallbackExchange("jobs").handle(Op.CALL_RESULT, {"transfer": {}}, None)  # type: ignore[arg-type]


async def test_unknown_ops_are_refused_and_terminal_is_returned_without_a_result():
    with pytest.raises(SdkError):
        await CallbackExchange("jobs").handle(Op.TX_OPEN, {}, None)  # type: ignore[arg-type]
    assert CallbackExchange("jobs").value("terminal") == "terminal"


# ---- downloads ------------------------------------------------------------------------------


class RemoteBody:
    """The worker side of a download stream, as a ByteReader's pull target."""

    def __init__(self, *parts: bytes, limit: int = 1000):
        self.source = ByteSource(1, chunks(*parts), limit, download=True)

    def descriptor(self):
        return self.source.descriptor()

    async def pull(self, kind, payload):
        try:
            reply_kind, reply = await self.source.serve(kind, payload)
        except StreamFailure as failure:
            return Frame(Kind.ERR, 1, None, EPOCH, {"code": failure.code.value})
        return Frame(reply_kind, 1, None, EPOCH, reply)


async def open_download(interface="routes", op=Op.DOWNLOAD, *parts: bytes, **overrides):
    output = DownloadOutput()
    exchange = CallbackExchange(interface, output=output)
    remote = RemoteBody(*parts)
    args = {
        "stream": remote.descriptor(),
        "media_type": "text/csv",
        "filename": "data.csv",
        **overrides,
    }
    owner = asyncio.create_task(exchange.handle(op, args, remote.pull))
    download = await output.first(owner)
    return exchange, output, owner, download


async def test_download_streams_chunks_to_the_consumer_until_the_end():
    exchange, output, owner, download = await open_download("routes", Op.DOWNLOAD, b"ab", b"cd")
    assert isinstance(download, Download) and download.media_type == "text/csv"
    assert output.length is None
    received = [chunk async for chunk in download.body]
    assert b"".join(received) == b"abcd"
    await owner
    assert exchange.result_ready
    assert isinstance(exchange.value(None), Download)


async def test_exporters_use_the_export_op_and_other_interfaces_are_refused():
    _exchange, _output, owner, download = await open_download("exporters", Op.EXPORT, b"x")
    assert b"".join([c async for c in download.body]) == b"x"
    await owner
    for interface, op in (("exporters", Op.DOWNLOAD), ("routes", Op.EXPORT), ("jobs", Op.DOWNLOAD)):
        exchange = CallbackExchange(interface, output=DownloadOutput())
        with pytest.raises(SdkError, match="sdk_unavailable"):
            await exchange.handle(op, {}, None)  # type: ignore[arg-type]
    with pytest.raises(SdkError):
        await CallbackExchange("routes").handle(Op.DOWNLOAD, {}, None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "override",
    [
        {"media_type": "not a type"},
        {"media_type": "text/"},
        {"filename": "../escape"},
        {"filename": ""},
        {"filename": "x" * 128},
    ],
)
async def test_download_metadata_is_validated_before_any_stream_opens(override):
    exchange = CallbackExchange("routes", output=DownloadOutput())
    args = {"stream": {}, "media_type": "text/csv", "filename": "a.csv", **override}
    with pytest.raises(SdkError, match="invalid_download"):
        await exchange.handle(Op.DOWNLOAD, args, None)  # type: ignore[arg-type]


async def test_consumer_close_stops_a_waiting_producer():
    _exchange, output, owner, download = await open_download("routes", Op.DOWNLOAD, b"ab", b"cd")
    assert await anext(download.body) == b"ab"
    await download.body.aclose()
    await owner
    assert output.end


async def test_closing_before_any_read_ends_the_owner_cleanly():
    _exchange, output, owner, download = await open_download("routes", Op.DOWNLOAD, b"ab")
    await download.body.aclose()
    await owner
    assert output.end


async def test_aclose_without_owner_and_concurrent_reads_are_guarded():
    output = DownloadOutput()
    await output.aclose()
    with pytest.raises(RuntimeError, match="missing download owner"):
        await anext(output)
    _exchange, output, owner, download = await open_download("routes", Op.DOWNLOAD, b"a", b"b")
    first = asyncio.ensure_future(anext(download.body))
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="concurrent download read"):
        await anext(download.body)
    assert await first == b"a"
    await download.body.aclose()
    await owner


async def test_a_failing_producer_surfaces_its_code_to_the_reader():
    output = DownloadOutput()
    exchange = CallbackExchange("routes", output=output)
    remote = RemoteBody(b"ab", b"")  # an empty chunk is invalid for downloads
    args = {"stream": remote.descriptor(), "media_type": "text/csv", "filename": "a.csv"}
    owner = asyncio.create_task(exchange.handle(Op.DOWNLOAD, args, remote.pull))
    download = await output.first(owner)
    assert await anext(download.body) == b"ab"
    with pytest.raises(StreamFailure) as caught:
        await anext(download.body)
    assert caught.value.code is ReplyCode.INVALID_STREAM


async def test_download_output_serve_requires_demand_before_reading():
    output = DownloadOutput()
    remote = RemoteBody(b"a")
    request = DownloadRequest(
        byte_stream.ByteReader(remote.descriptor(), 1000, remote.pull), "text/plain", "a.txt"
    )
    owner = asyncio.create_task(output.serve(request))
    output.owner = owner
    await asyncio.wait_for(output.opened, 1)
    output.ready.set()
    with pytest.raises(RuntimeError, match="missing download demand"):
        await owner


async def test_first_cancellation_cancels_and_joins_the_owner():
    output = DownloadOutput()
    never = asyncio.Event()

    async def hang():
        await never.wait()

    owner = asyncio.create_task(hang())
    waiter = asyncio.create_task(output.first(owner))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert owner.cancelled()


async def test_first_returns_the_owner_result_when_no_download_opens():
    output = DownloadOutput()

    async def finish():
        return "done"

    assert await output.first(asyncio.create_task(finish())) == "done"


async def test_cancelling_a_reader_cancels_its_demand_and_owner():
    _exchange, output, owner, download = await open_download("routes", Op.DOWNLOAD, b"a")
    never = asyncio.Event()

    class Stuck:
        async def pull(self, kind, payload):
            await never.wait()

    stalled = DownloadOutput()
    stalled_owner = asyncio.create_task(asyncio.sleep(10))
    stalled.owner = stalled_owner
    reader = asyncio.create_task(anext(stalled))
    await asyncio.sleep(0)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    await asyncio.sleep(0)
    assert stalled_owner.cancelled() or stalled_owner.cancelling()
    await download.body.aclose()
    await owner


async def test_collect_download_materializes_streams_within_the_limit():
    _exchange, _output, owner, download = await open_download("routes", Op.DOWNLOAD, b"ab", b"cd")
    collected = await collect_download(download)
    await owner
    assert collected == Download(b"abcd", "text/csv", "data.csv")
    already = Download(b"x", "text/plain", "a.txt")
    assert await collect_download(already) is already


async def test_collect_download_enforces_the_download_limit(monkeypatch):
    monkeypatch.setattr("app.plugin_dispatch_streams.DOWNLOAD_LIMIT", 3)
    body = Download(chunks(b"ab", b"cd"), "text/plain", "a.txt")
    with pytest.raises(StreamFailure) as caught:
        await collect_download(body)
    assert caught.value.code is ReplyCode.EXPORT_LIMIT
    fits = Download(chunks(b"ab", b"c"), "text/plain", "a.txt")
    assert (await collect_download(fits)).body == b"abc"
