"""Bounded plain data and bidirectional multiplexing over the worker socket."""

import asyncio
import json
import socket
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from support.plugin_process_peer import (
    BOOTSTRAP,
    call_payload,
    identity_for,
    ok,
    recursive_probe,
)

from app.core.plugin_wire import (
    MAX_DEPTH,
    MAX_FRAME,
    MAX_ID,
    MAX_NODES,
    Frame,
    Kind,
    WorkerCode,
    decode_frame,
    encode_frame,
    read_frame,
)
from app.core.plugin_wire_values import (
    MAX_CHUNK,
    WireError,
    decode_bytes,
    decode_date,
    decode_decimal,
    decode_instant,
    encode_bytes,
    encode_date,
    encode_decimal,
    encode_instant,
)
from app.services.operations import plugin_process
from app.services.operations.plugin_process_watch import Response, WorkerCapacity, WorkerUnavailable

EPOCH = "0" * 32


def deadline(seconds=8):
    return asyncio.get_running_loop().time() + seconds


@pytest.fixture
async def start_peer(monkeypatch):
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", BOOTSTRAP)
    workers = []

    async def start(mode="worker"):
        worker = await plugin_process.PluginProcess.start(identity_for(mode))
        workers.append(worker)
        return worker

    yield start
    await plugin_process.close_workers(workers, deadline=deadline(2))


def _ok(value=None, *, ident=1):
    return Frame(Kind.OK, ident, None, EPOCH, {"value": value})


def _encoded_json(value):
    return json.dumps(
        {
            "v": 1,
            "t": "OK",
            "id": 1,
            "parent": None,
            "epoch": EPOCH,
            "p": {"value": value},
        }
    ).encode()


def test_codecs_are_explicit_and_canonical():
    day = date(2097, 2, 7)
    instant = datetime(2097, 2, 7, 1, 0, 0, 28, tzinfo=timezone(timedelta(hours=3)))
    assert decode_date(encode_date(day)) == day
    assert encode_instant(instant) == "2097-02-06T22:00:00.000028Z"
    assert decode_instant(encode_instant(instant)) == instant.astimezone(UTC)
    assert decode_decimal(encode_decimal(Decimal("1.0200"))).as_tuple() == (
        Decimal("1.0200").as_tuple()
    )
    chunk = bytes(range(256)) * (MAX_CHUNK // 256)
    assert decode_bytes(encode_bytes(chunk)) == chunk
    with pytest.raises(WireError):
        encode_bytes(chunk + b"x")


@pytest.mark.parametrize(
    ("codec", "value"),
    [
        (decode_bytes, {"base64": "AB==", "raw_len": 1}),
        (decode_bytes, {"base64": "AA==", "raw_len": 0}),
        (decode_bytes, {"base64": "!!==", "raw_len": 1}),
        (decode_bytes, {"base64": "AA==", "raw_len": True}),
        (decode_date, "2097-02-31"),
        (decode_date, "20970207"),
        (decode_instant, "2097-02-06T22:00:00.000028"),
        (decode_instant, "2097-02-06T22:00:00.000028+00:00"),
        (encode_instant, datetime(2097, 2, 6)),
        (encode_decimal, Decimal("1E+99999999")),
        (decode_decimal, "1e2"),
    ],
)
def test_codec_rejections(codec, value):
    with pytest.raises(WireError, match="^worker_protocol$"):
        codec(value)


@pytest.mark.parametrize(
    "body",
    [
        b"\xff",
        b"{}",
        b"{} {}",
        b'{"open":}',
        _encoded_json({"synthetic": "nul\0"}),
        _encoded_json({"\ud800": "unpaired key"}),
        _encoded_json("\udfff"),
        _encoded_json(float("nan")),
        _encoded_json(float("inf")),
        _encoded_json(2**256),
        _encoded_json(0).replace(b'"value": 0', b'"value": 1e9999'),
        _encoded_json(0).replace(b'"value": 0', b'"value": 0, "value": 1'),
        _encoded_json(0).replace(b'"id": 1', b'"id": true'),
        _encoded_json(0).replace(b'"id": 1', b'"id": 0'),
        _encoded_json(0).replace(b'"id": 1', f'"id": {MAX_ID + 1}'.encode()),
        _encoded_json(0).replace(b'"v": 1', b'"v": 2'),
        _encoded_json(0).replace(b'"id": 1', b'"id": 1, "unknown": 1'),
        _encoded_json(0).replace(b'"OK"', b'"INVALID"'),
        _encoded_json([0] * MAX_NODES),
        _encoded_json(0).replace(b'"value": 0', b'"value": ' + b"[" * MAX_DEPTH + b"]" * MAX_DEPTH),
    ],
    ids=[
        "utf8",
        "missing-envelope",
        "two-documents",
        "json",
        "nul",
        "surrogate-key",
        "surrogate",
        "nan",
        "infinity",
        "integer",
        "float-overflow",
        "duplicate-key",
        "bool-id",
        "zero-id",
        "huge-id",
        "version",
        "unknown-key",
        "unknown-kind",
        "nodes",
        "depth",
    ],
)
def test_invalid_json_frame_is_redacted(body):
    with pytest.raises(WireError, match="^worker_protocol$"):
        decode_frame(body)


def test_bounded_values_round_trip_without_type_resolution():
    value = {"[[[": '\\"}}}', "__class__": {"module": "synthetic"}, "n": -(2**256 - 1)}
    frame = _ok(value, ident=MAX_ID)
    assert decode_frame(encode_frame(frame)[4:]) == frame
    assert "synthetic" not in repr(frame)
    cyclic = []
    cyclic.append(cyclic)
    with pytest.raises(WireError):
        encode_frame(_ok(cyclic))
    with pytest.raises(WireError):
        encode_frame(_ok("x" * MAX_FRAME))


async def test_reader_waits_for_complete_prefix_and_body():
    reader, writer = socket.socketpair()
    with reader, writer:
        reader.setblocking(False)
        writer.setblocking(False)
        loop = asyncio.get_running_loop()
        first, second = _ok(1), _ok(2, ident=3)
        packet = encode_frame(first)
        async with asyncio.timeout(5):
            reading = asyncio.create_task(read_frame(reader))
            await loop.sock_sendall(writer, packet[:2])
            await asyncio.sleep(0)
            assert not reading.done()
            await loop.sock_sendall(writer, packet[2:-1])
            await asyncio.sleep(0)
            assert not reading.done()
            await loop.sock_sendall(writer, packet[-1:] + encode_frame(second))
            assert await reading == first
            assert await read_frame(reader) == second


@pytest.mark.parametrize(
    "mode", ["prefix", "zero-prefix", "utf8", "json", "truncated", "unsolicited-data"]
)
async def test_bad_frame_terminates_child(start_peer, mode):
    worker = await start_peer(mode)
    with pytest.raises(WorkerUnavailable, match="^worker_protocol$"):
        await worker.request(Kind.CALL, call_payload("echo"), deadline=deadline())
    assert await worker.wait_closed() == WorkerCode.PROTOCOL
    assert worker.returncode is not None


async def test_combined_out_of_order_replies_from_real_child(start_peer):
    worker = await start_peer("split-joined")
    first = asyncio.create_task(
        worker.request(Kind.CALL, call_payload("echo"), deadline=deadline())
    )
    await asyncio.sleep(0)
    second = asyncio.create_task(
        worker.request(Kind.CALL, call_payload("echo"), deadline=deadline())
    )
    assert (await second).payload == {"value": "second"}
    assert (await first).payload == {"value": "first"}


async def test_second_terminal_is_rejected(start_peer):
    worker = await start_peer("duplicate")
    try:
        reply = await worker.request(Kind.CALL, call_payload("echo"), deadline=deadline())
    except WorkerUnavailable as error:
        assert error.code == WorkerCode.PROTOCOL
    else:
        assert reply.kind == Kind.OK
    async with asyncio.timeout(8):
        assert await worker.wait_closed() == WorkerCode.PROTOCOL


async def test_sdk_inbox_rejects_ninth_pending_request(start_peer):
    worker = await start_peer("sdk-overflow")
    clean = asyncio.Event()

    async def blocked(_scope):
        try:
            await asyncio.Event().wait()
        finally:
            clean.set()

    with pytest.raises(WorkerUnavailable, match="^worker_protocol$"):
        await worker.request(Kind.CALL, call_payload("echo"), deadline=deadline(), handler=blocked)
    assert clean.is_set()


async def test_host_pumps_sdk_on_same_task_and_allows_an_inner_callback(start_peer):
    worker = await start_peer()
    owner = asyncio.current_task()
    context = ContextVar("synthetic-scope")

    async def reverse(scope):
        assert asyncio.current_task() is owner
        assert context.get() is owner
        assert scope.frame.parent == 3
        reply = await scope.request(
            Kind.CALL, call_payload("echo", callback=2, args=["nested"]), deadline=deadline()
        )
        assert reply.parent == scope.frame.id
        return ok(reply.payload["value"])

    token = context.set(owner)
    try:
        reply = await worker.request(
            Kind.CALL, call_payload("reverse"), deadline=deadline(), handler=reverse
        )
    finally:
        context.reset(token)
    assert reply.payload == {"value": ["nested"]}


@pytest.mark.parametrize("first_offset", [0, 1])
async def test_next_credit_carries_one_data_or_end_at_requested_offset(start_peer, first_offset):
    worker = await start_peer()

    async def pull(scope):
        assert scope.frame.kind == Kind.NEXT
        if scope.frame.payload["offset"] == 0:
            return Response(Kind.DATA, {"offset": first_offset, **encode_bytes(b"piece")})
        return Response(Kind.END, {"total": 5})

    result = worker.request(Kind.CALL, call_payload("pull"), deadline=deadline(), handler=pull)
    if first_offset:
        with pytest.raises(WorkerUnavailable, match="^worker_protocol$"):
            await result
    else:
        assert (await result).payload == {"value": ["piece", 5]}


async def test_recursive_callback_uses_fixed_code(start_peer):
    worker = await start_peer()
    reply = await worker.request(
        Kind.CALL, call_payload("reverse"), deadline=deadline(), handler=recursive_probe
    )
    assert reply.payload == {"value": "recursive_call"}


async def test_root_capacity_does_not_queue_or_block_independent_control(start_peer):
    worker = await start_peer()
    ready = asyncio.Queue()

    async def entered(scope):
        ready.put_nowait(scope.frame.parent)
        return ok()

    calls = [
        asyncio.create_task(
            worker.request(Kind.CALL, call_payload("barrier"), deadline=deadline(), handler=entered)
        )
        for _ in range(4)
    ]
    try:
        async with asyncio.timeout(5):
            assert len({await ready.get() for _ in range(4)}) == 4
        with pytest.raises(WorkerCapacity, match="^runtime_capacity$"):
            await worker.request(Kind.CALL, call_payload("echo"), deadline=deadline())
        # The cancellation acknowledgment frees one root credit.
        cancelled = calls.pop()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        released = await worker.request(Kind.CALL, call_payload("release"), deadline=deadline())
        assert released.payload == {"value": "done"}
        assert [reply.payload for reply in await asyncio.gather(*calls)] == [
            {"value": "released"}
        ] * 3
    finally:
        for task in calls:
            task.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
