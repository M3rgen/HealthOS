"""In-process worker channel: frame validation, credits, cancellation and closure.

Each test drives one ``Channel`` over a local socket pair against a raw peer that writes
and reads frames itself, so no worker interpreter is started.
"""

import asyncio
import socket

import pytest

from app.core.plugin_byte_stream import OPEN_STREAM_LIMIT
from app.core.plugin_sdk_schema import Op
from app.core.plugin_wire import (
    INNER_CALL_DEPTH,
    MAX_ID,
    QUEUE_SIZE,
    ROOT_CALL_LIMIT,
    CancelReason,
    Frame,
    Kind,
    ReplyCode,
    WorkerCode,
    encode_frame,
    read_frame,
)
from app.core.plugin_wire_values import WireError
from app.services.operations import plugin_process_watch as watch
from app.services.operations.plugin_process_watch import (
    Channel,
    ChannelClosed,
    RequestScope,
    Response,
    WorkerCapacity,
)

EPOCH = "c" * 32
OTHER_EPOCH = "d" * 32
WAIT = 2.0


def _call(callback=1, interface="synthetic"):
    return {
        "interface": interface,
        "slot": "on_event",
        "callback": callback,
        "args": [],
        "context": None,
    }


def _remote_call(callback=1, interface="synthetic"):
    return {**_call(callback, interface), "remaining_ms": 5_000}


def _sdk(op="metrics.refresh"):
    return {"op": op, "args": {}}


class Peer:
    def __init__(self, sock):
        self.sock = sock

    async def send(self, kind, ident, parent=None, payload=None, *, epoch=EPOCH):
        frame = Frame(kind, ident, parent, epoch, {} if payload is None else payload)
        await asyncio.get_running_loop().sock_sendall(self.sock, encode_frame(frame))

    async def recv(self):
        return await asyncio.wait_for(read_frame(self.sock), WAIT)


def _deadline(seconds=5.0):
    return asyncio.get_running_loop().time() + seconds


async def _outcome(channel):
    return await asyncio.wait_for(asyncio.shield(channel.done), WAIT)


@pytest.fixture
async def pair():
    channels = []
    peers = []

    async def make(*, host):
        left, right = socket.socketpair()
        left.setblocking(False)
        right.setblocking(False)
        channel = Channel(left, EPOCH, host=host)
        channels.append(channel)
        peers.append(right)
        return channel, Peer(right)

    yield make
    for channel in channels:
        await channel.close()
    for sock in peers:
        sock.close()


async def _serve(channel, handler):
    task = asyncio.create_task(channel.serve_roots(handler))
    return task


async def _stop(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _ok(value=None):
    return Response(Kind.OK, {"value": value})


# Inbound validation on the host side.


async def test_frame_from_another_epoch_ends_the_channel_as_protocol(pair):
    channel, peer = await pair(host=True)
    await peer.send(Kind.SDK, 2, None, _sdk(), epoch=OTHER_EPOCH)
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_terminal_for_an_unknown_request_is_a_protocol_error(pair):
    channel, peer = await pair(host=True)
    await peer.send(Kind.OK, 9, None, {"value": None})
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_host_refuses_a_root_request_from_the_worker(pair):
    channel, peer = await pair(host=True)
    await peer.send(Kind.SDK, 2, None, _sdk())
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_request_ids_must_increase_with_the_peer_parity(pair):
    channel, peer = await pair(host=True)
    # Odd ids belong to the host itself.
    await peer.send(Kind.SDK, 3, 1, _sdk())
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_nested_request_for_an_unknown_parent_is_a_protocol_error(pair):
    channel, peer = await pair(host=True)
    await peer.send(Kind.SDK, 2, 41, _sdk())
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_closed_peer_finishes_the_channel_without_a_diagnosis(pair):
    channel, peer = await pair(host=True)
    peer.sock.close()
    assert await _outcome(channel) is None
    with pytest.raises(ChannelClosed):
        await channel.request(Kind.CALL, _call(), deadline=_deadline())


async def test_host_reply_after_a_cancelled_request_is_accepted_once(pair, monkeypatch):
    monkeypatch.setattr(watch, "CANCEL_GRACE", 1.0)
    channel, peer = await pair(host=True)
    request = asyncio.create_task(channel.request(Kind.CALL, _call(), deadline=_deadline()))
    call = await peer.recv()
    request.cancel()
    cancel = await peer.recv()
    assert cancel.kind == Kind.CANCEL
    assert cancel.payload == {"target": call.id, "reason": CancelReason.CLIENT.value}
    assert cancel.parent == call.id
    # The original terminal may still cross the CANCEL once.
    await peer.send(Kind.OK, call.id, None, {"value": "late"})
    await peer.send(Kind.CANCELLED, cancel.id, cancel.parent, {})
    with pytest.raises(asyncio.CancelledError):
        await request
    await channel.quiesce()
    assert not channel.done.done()
    # A second terminal for the same request is not.
    await peer.send(Kind.OK, call.id, None, {"value": "again"})
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_unanswered_cancel_times_the_worker_out(pair, monkeypatch):
    monkeypatch.setattr(watch, "CANCEL_GRACE", 0.01)
    channel, peer = await pair(host=True)
    request = asyncio.create_task(channel.request(Kind.CALL, _call(), deadline=_deadline()))
    await peer.recv()
    request.cancel(CancelReason.SHUTDOWN)
    cancel = await peer.recv()
    assert cancel.payload["reason"] == CancelReason.SHUTDOWN.value
    with pytest.raises(asyncio.CancelledError):
        await request
    assert await _outcome(channel) == WorkerCode.TIMEOUT


async def test_nested_request_for_a_recently_cancelled_parent_is_dropped(pair, monkeypatch):
    monkeypatch.setattr(watch, "CANCEL_GRACE", 1.0)
    channel, peer = await pair(host=True)
    request = asyncio.create_task(channel.request(Kind.CALL, _call(), deadline=_deadline()))
    call = await peer.recv()
    request.cancel()
    cancel = await peer.recv()
    # The worker had already sent an SDK request under the cancelled CALL.
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    await peer.send(Kind.CANCELLED, cancel.id, cancel.parent, {})
    with pytest.raises(asyncio.CancelledError):
        await request
    await channel.quiesce()
    assert not channel.done.done()


async def test_data_terminal_must_match_the_requested_offset(pair):
    channel, peer = await pair(host=True)

    async def handler(scope):
        await scope.request(Kind.NEXT, {"stream": 1, "offset": 4}, deadline=_deadline())
        return _ok()

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    following = await peer.recv()
    assert following.kind == Kind.NEXT
    assert following.parent == 2
    await peer.send(Kind.END, following.id, following.parent, {"total": 5})
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    with pytest.raises(ChannelClosed):
        await request


async def test_terminal_while_a_nested_request_is_open_is_a_protocol_error(pair):
    channel, peer = await pair(host=True)
    started = asyncio.Event()

    async def handler(scope):
        started.set()
        await asyncio.Event().wait()

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    await asyncio.wait_for(started.wait(), WAIT)
    # The CALL may not end while its own SDK request is still being served.
    await peer.send(Kind.OK, call.id, None, {"value": None})
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    request.cancel()
    await asyncio.gather(request, return_exceptions=True)


async def test_nested_call_deeper_than_the_inner_limit_is_refused(pair):
    channel, peer = await pair(host=True)
    reached = []

    async def nest(scope):
        reached.append(scope.depth)
        return Response(
            Kind.OK,
            {
                "value": (
                    await scope.request(
                        Kind.CALL,
                        _call(callback=scope.depth + 2),
                        deadline=_deadline(),
                        handler=nest,
                    )
                ).payload
            },
        )

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=nest)
    )
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    inner = await peer.recv()
    assert inner.kind == Kind.CALL
    await peer.send(Kind.SDK, 4, inner.id, _sdk())
    innermost = await peer.recv()
    assert innermost.kind == Kind.CALL
    assert reached == [0, 1]
    assert INNER_CALL_DEPTH == 2
    # A third level would exceed the inner depth: the host refuses before sending.
    await peer.send(Kind.SDK, 6, innermost.id, _sdk())
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    with pytest.raises(ChannelClosed):
        await request


async def test_sdk_requests_beyond_the_burst_are_a_protocol_error(pair, monkeypatch):
    monkeypatch.setattr(watch, "_SDK_PER_SECOND", 0)
    channel, peer = await pair(host=True)
    served = 0

    async def handler(scope):
        nonlocal served
        served += 1
        return _ok()

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    ident = 2
    for _ in range(watch._SDK_BURST):
        await peer.send(Kind.SDK, ident, call.id, _sdk())
        reply = await peer.recv()
        assert (reply.kind, reply.id) == (Kind.OK, ident)
        ident += 2
    await peer.send(Kind.SDK, ident, call.id, _sdk())
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    assert served == watch._SDK_BURST
    with pytest.raises(ChannelClosed):
        await request


async def test_download_stream_shares_its_call_inbox_and_sdk_credit(pair, monkeypatch):
    monkeypatch.setattr(watch, "_SDK_PER_SECOND", 0)
    channel, peer = await pair(host=True)
    budgets = []

    async def handler(scope):
        budgets.append(channel.stream_budget(scope))
        if scope.frame.payload["op"] != Op.DOWNLOAD.value:
            return _ok(scope.frame.id)
        frame = await scope.request(
            Kind.NEXT, {"stream": 1, "offset": 0}, deadline=_deadline(), handler=handler
        )
        return _ok(frame.kind.value)

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk(Op.DOWNLOAD.value))
    following = await peer.recv()
    assert (following.kind, following.parent) == (Kind.NEXT, 2)
    # While the download waits, the same CALL owner pumps its own inbox ...
    await peer.send(Kind.SDK, 4, call.id, _sdk())
    assert (await peer.recv()).payload == {"value": 4}
    # ... and a request under the download charges that CALL's credit.
    await peer.send(Kind.SDK, 6, following.id, _sdk())
    assert (await peer.recv()).payload == {"value": 6}
    await peer.send(Kind.END, following.id, 2, {"total": 0})
    assert (await peer.recv()).payload == {"value": "END"}
    await peer.send(Kind.OK, call.id, None, {"value": 7})
    assert (await asyncio.wait_for(request, WAIT)).payload == {"value": 7}
    assert len(budgets) == 3
    assert budgets[0] is budgets[1] is budgets[2]
    assert not channel.done.done()


async def test_duplicate_open_stream_from_the_worker_is_refused(pair):
    channel, peer = await pair(host=True)
    held = asyncio.Event()

    async def handler(scope):
        await held.wait()
        return Response(Kind.END, {"total": 0})

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.NEXT, 2, call.id, {"stream": 5, "offset": 0})
    await peer.send(Kind.NEXT, 4, call.id, {"stream": 5, "offset": 0})
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    held.set()
    with pytest.raises(ChannelClosed):
        await request


async def test_handler_reply_of_the_wrong_kind_is_a_protocol_error(pair):
    channel, peer = await pair(host=True)

    async def handler(scope):
        return Response(Kind.END, {"total": 0})

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    with pytest.raises(ChannelClosed):
        await request


async def test_handler_out_of_memory_ends_the_channel_as_a_limit(pair):
    channel, peer = await pair(host=True)

    async def handler(scope):
        raise MemoryError

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    assert await _outcome(channel) == WorkerCode.LIMIT
    with pytest.raises(ChannelClosed):
        await request


async def test_missing_handler_answers_callback_failed(pair):
    channel, peer = await pair(host=True)
    request = asyncio.create_task(channel.request(Kind.CALL, _call(), deadline=_deadline()))
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    reply = await peer.recv()
    assert (reply.kind, reply.id, reply.payload) == (
        Kind.ERR,
        2,
        {"code": ReplyCode.CALLBACK_FAILED.value},
    )
    await peer.send(Kind.OK, call.id, None, {"value": None})
    assert (await asyncio.wait_for(request, WAIT)).kind == Kind.OK


async def test_stream_budget_needs_a_known_ancestor(pair):
    channel, _peer = await pair(host=True)
    orphan = RequestScope(Frame(Kind.SDK, 2, 77, EPOCH, _sdk()), _deadline(), 0, channel)
    with pytest.raises(WireError):
        channel.stream_budget(orphan)


async def test_queued_nested_request_cancelled_by_the_worker_is_never_served(pair):
    channel, peer = await pair(host=True)
    gate = asyncio.Event()
    served = []

    async def handler(scope):
        served.append(scope.frame.id)
        if scope.frame.id == 2:
            await gate.wait()
        return _ok(scope.frame.id)

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    await peer.send(Kind.SDK, 4, call.id, _sdk())
    await peer.send(Kind.CANCEL, 6, 4, {"target": 4, "reason": CancelReason.CLIENT.value})
    cancelled = await peer.recv()
    assert (cancelled.kind, cancelled.id, cancelled.parent) == (Kind.CANCELLED, 6, 4)
    gate.set()
    assert (await peer.recv()).payload == {"value": 2}
    await peer.send(Kind.OK, call.id, None, {"value": None})
    await asyncio.wait_for(request, WAIT)
    assert served == [2]
    assert not channel.done.done()


async def test_worker_cancel_retires_the_hosts_nested_stream_read(pair):
    channel, peer = await pair(host=True)
    retired = []

    async def handler(scope):
        try:
            await scope.request(Kind.NEXT, {"stream": 1, "offset": 0}, deadline=_deadline())
        except asyncio.CancelledError:
            retired.append(scope.frame.id)
            raise
        return _ok()

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    read = await peer.recv()
    assert (read.kind, read.parent) == (Kind.NEXT, 2)
    await peer.send(Kind.CANCEL, 4, 2, {"target": 2, "reason": CancelReason.CLIENT.value})
    reply = await peer.recv()
    assert (reply.kind, reply.id) == (Kind.CANCELLED, 4)
    assert retired == [2]
    # The stream's own terminal may still arrive once after the retirement.
    await peer.send(Kind.END, read.id, 2, {"total": 0})
    await peer.send(Kind.OK, call.id, None, {"value": "done"})
    assert (await asyncio.wait_for(request, WAIT)).payload == {"value": "done"}
    assert not channel.done.done()


async def test_worker_cancel_of_its_own_stream_read_is_acknowledged(pair):
    channel, peer = await pair(host=True)
    entered = asyncio.Event()

    async def handler(scope):
        entered.set()
        await asyncio.Event().wait()

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.NEXT, 2, call.id, {"stream": 1, "offset": 0})
    await asyncio.wait_for(entered.wait(), WAIT)
    # A stream read is cancelled under its own parent.
    await peer.send(Kind.CANCEL, 4, call.id, {"target": 2, "reason": CancelReason.CLIENT.value})
    reply = await peer.recv()
    assert (reply.kind, reply.id, reply.parent) == (Kind.CANCELLED, 4, call.id)
    await peer.send(Kind.OK, call.id, None, {"value": 1})
    assert (await asyncio.wait_for(request, WAIT)).payload == {"value": 1}


async def test_handler_crash_ends_the_channel_as_protocol(pair):
    channel, peer = await pair(host=True)

    async def handler(scope):
        raise LookupError("synthetic handler failure")

    request = asyncio.create_task(
        channel.request(Kind.CALL, _call(), deadline=_deadline(), handler=handler)
    )
    call = await peer.recv()
    await peer.send(Kind.SDK, 2, call.id, _sdk())
    with pytest.raises(LookupError):
        await asyncio.wait_for(request, WAIT)
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_cancel_without_a_free_request_id_ends_the_channel(pair):
    channel, peer = await pair(host=True)
    channel._next = MAX_ID
    request = asyncio.create_task(channel.request(Kind.CALL, _call(), deadline=_deadline()))
    call = await peer.recv()
    assert call.id == MAX_ID
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert await _outcome(channel) == WorkerCode.PROTOCOL


# Outgoing request checks on the host side.


async def test_host_refuses_requests_outside_its_direction(pair):
    channel, _peer = await pair(host=True)
    with pytest.raises(WireError):
        await channel.request(Kind.SDK, _sdk(), deadline=_deadline())
    with pytest.raises(WireError):
        await channel.request(Kind.CANCEL, {"target": 1, "reason": "shutdown"}, deadline=1)
    with pytest.raises(WireError):
        await channel.request(Kind.NEXT, {"stream": 1, "offset": 0}, deadline=_deadline())
    root = RequestScope(Frame(Kind.SDK, 2, 3, EPOCH, _sdk()), _deadline(), 0, channel)
    with pytest.raises(WireError):
        await channel.request(Kind.START, {}, deadline=_deadline(), parent=root)
    assert not channel.done.done()


async def test_expired_deadline_finishes_the_channel_as_a_timeout(pair):
    channel, _peer = await pair(host=True)
    with pytest.raises(ChannelClosed):
        await channel.request(Kind.CALL, _call(), deadline=asyncio.get_running_loop().time())
    assert await _outcome(channel) == WorkerCode.TIMEOUT


async def test_root_requests_beyond_the_limit_are_refused_locally(pair):
    channel, peer = await pair(host=True)
    requests = [
        asyncio.create_task(channel.request(Kind.CALL, _call(n + 1), deadline=_deadline()))
        for n in range(ROOT_CALL_LIMIT)
    ]
    sent = [await peer.recv() for _ in requests]
    with pytest.raises(WorkerCapacity):
        await channel.request(Kind.CALL, _call(99), deadline=_deadline())
    for frame in sent:
        await peer.send(Kind.OK, frame.id, None, {"value": frame.payload["callback"]})
    values = [(await asyncio.wait_for(task, WAIT)).payload["value"] for task in requests]
    assert values == [1, 2, 3, 4]
    assert not channel.done.done()


async def test_exhausted_request_ids_finish_the_channel(pair):
    channel, _peer = await pair(host=True)
    channel._next = MAX_ID + 2
    with pytest.raises(ChannelClosed):
        await channel.request(Kind.CALL, _call(), deadline=_deadline())
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_host_reply_after_its_deadline_is_a_timeout(pair):
    channel, peer = await pair(host=True)
    request = asyncio.create_task(channel.request(Kind.CALL, _call(), deadline=_deadline(0.05)))
    await peer.recv()
    with pytest.raises(ChannelClosed):
        await asyncio.wait_for(request, WAIT)
    assert await _outcome(channel) == WorkerCode.TIMEOUT


# The worker side of the same channel.


async def test_worker_serves_a_root_and_remembers_it_for_a_late_cancel(pair):
    channel, peer = await pair(host=False)
    roots = await _serve(channel, lambda scope: asyncio.sleep(0, _ok(scope.frame.kind.value)))
    await peer.send(Kind.START, 3)
    reply = await peer.recv()
    assert (reply.kind, reply.id, reply.payload) == (Kind.OK, 3, {"value": "START"})
    # A CANCEL that crossed the reply is acknowledged, once.
    await peer.send(Kind.CANCEL, 5, 3, {"target": 3, "reason": CancelReason.CLIENT.value})
    cancelled = await peer.recv()
    assert (cancelled.kind, cancelled.id, cancelled.parent) == (Kind.CANCELLED, 5, 3)
    await peer.send(Kind.CANCEL, 7, 3, {"target": 3, "reason": CancelReason.CLIENT.value})
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    await _stop(roots)


async def test_worker_forgets_the_oldest_completed_request(pair):
    channel, peer = await pair(host=False)
    roots = await _serve(channel, lambda scope: asyncio.sleep(0, _ok()))
    ident = 3
    for _ in range(watch._RECENT_LIMIT + 1):
        await peer.send(Kind.STOP, ident)
        assert (await peer.recv()).id == ident
        ident += 2
    # The first STOP fell out of the bounded memory, so its CANCEL is unknown.
    await peer.send(Kind.CANCEL, ident, 3, {"target": 3, "reason": CancelReason.CLIENT.value})
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    await _stop(roots)


async def test_worker_cancels_a_running_root_and_acknowledges_it(pair):
    channel, peer = await pair(host=False)
    entered = asyncio.Event()

    async def handler(scope):
        entered.set()
        await asyncio.Event().wait()

    roots = await _serve(channel, handler)
    await peer.send(Kind.CALL, 3, None, _remote_call())
    await asyncio.wait_for(entered.wait(), WAIT)
    await peer.send(Kind.CANCEL, 5, 3, {"target": 3, "reason": CancelReason.CLIENT.value})
    reply = await peer.recv()
    assert (reply.kind, reply.id, reply.parent) == (Kind.CANCELLED, 5, 3)
    # Cancelling the same request again is a protocol error.
    await peer.send(Kind.CANCEL, 7, 3, {"target": 3, "reason": CancelReason.CLIENT.value})
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    await _stop(roots)


async def test_worker_acknowledges_a_cancel_for_a_queued_root(pair):
    channel, peer = await pair(host=False)
    await peer.send(Kind.START, 3)
    await peer.send(Kind.CANCEL, 5, 3, {"target": 3, "reason": CancelReason.SHUTDOWN.value})
    reply = await peer.recv()
    assert (reply.kind, reply.id) == (Kind.CANCELLED, 5)
    served = []
    roots = await _serve(channel, lambda scope: asyncio.sleep(0, served.append(scope) or _ok()))
    await peer.send(Kind.STOP, 7)
    assert (await peer.recv()).id == 7
    assert [scope.frame.id for scope in served] == [7]
    await _stop(roots)


async def test_worker_refuses_a_cancel_from_the_wrong_parent(pair):
    channel, peer = await pair(host=False)
    await peer.send(Kind.START, 3)
    await peer.send(Kind.CANCEL, 5, 9, {"target": 3, "reason": CancelReason.CLIENT.value})
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_worker_refuses_root_kinds_that_must_be_nested(pair):
    channel, peer = await pair(host=False)
    await peer.send(Kind.NEXT, 3, None, {"stream": 1, "offset": 0})
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_worker_refuses_more_roots_than_the_limit(pair):
    channel, peer = await pair(host=False)
    for n in range(ROOT_CALL_LIMIT + 1):
        await peer.send(Kind.START, 3 + 2 * n)
    assert await _outcome(channel) == WorkerCode.PROTOCOL


async def test_worker_refuses_a_recursive_call_back_into_the_same_callback(pair):
    channel, peer = await pair(host=False)

    async def handler(scope):
        frame = await scope.request(Kind.SDK, _sdk(), deadline=_deadline())
        return _ok(frame.payload)

    roots = await _serve(channel, handler)
    await peer.send(Kind.CALL, 3, None, _remote_call(callback=4))
    sdk = await peer.recv()
    assert (sdk.kind, sdk.parent) == (Kind.SDK, 3)
    await peer.send(Kind.CALL, 5, sdk.id, _remote_call(callback=4))
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    await _stop(roots)


async def test_worker_scope_request_after_cancellation_is_closed(pair):
    channel, peer = await pair(host=False)
    outcome = asyncio.get_running_loop().create_future()
    entered = asyncio.Event()

    async def handler(scope):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            try:
                await scope.request(Kind.SDK, _sdk(), deadline=_deadline())
            except ChannelClosed as error:
                outcome.set_result(error)

    roots = await _serve(channel, handler)
    await peer.send(Kind.CALL, 3, None, _remote_call())
    await asyncio.wait_for(entered.wait(), WAIT)
    await peer.send(Kind.CANCEL, 5, 3, {"target": 3, "reason": CancelReason.CLIENT.value})
    assert (await peer.recv()).kind == Kind.CANCELLED
    assert isinstance(await asyncio.wait_for(outcome, WAIT), ChannelClosed)
    await _stop(roots)


async def test_worker_root_request_is_refused_locally(pair):
    channel, _peer = await pair(host=False)
    with pytest.raises(WireError):
        await channel.request(Kind.SDK, _sdk(), deadline=_deadline())


async def test_worker_refuses_a_fifth_open_stream_locally(pair):
    channel, peer = await pair(host=False)
    opened = asyncio.Event()
    refused = []

    async def handler(scope):
        reads = [
            asyncio.create_task(
                scope.request(Kind.NEXT, {"stream": stream, "offset": 0}, deadline=_deadline())
            )
            for stream in range(1, OPEN_STREAM_LIMIT + 1)
        ]
        await opened.wait()
        try:
            await scope.request(Kind.NEXT, {"stream": 9, "offset": 0}, deadline=_deadline())
        except WorkerCapacity as error:
            refused.append(error)
        ends = await asyncio.gather(*reads)
        return _ok([frame.payload["total"] for frame in ends])

    roots = await _serve(channel, handler)
    await peer.send(Kind.CALL, 3, None, _remote_call())
    frames = [await peer.recv() for _ in range(OPEN_STREAM_LIMIT)]
    assert {frame.payload["stream"] for frame in frames} == {1, 2, 3, 4}
    opened.set()
    await asyncio.sleep(0.01)
    for frame in frames:
        await peer.send(Kind.END, frame.id, frame.parent, {"total": 0})
    reply = await peer.recv()
    assert (reply.kind, reply.id, reply.payload) == (Kind.OK, 3, {"value": [0, 0, 0, 0]})
    assert len(refused) == 1
    assert not channel.done.done()
    await _stop(roots)


async def test_worker_handler_that_swallows_cancellation_still_answers_cancelled(pair):
    channel, peer = await pair(host=False)
    entered = asyncio.Event()

    async def handler(scope):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return _ok("ignored")

    roots = await _serve(channel, handler)
    await peer.send(Kind.CALL, 3, None, _remote_call())
    await asyncio.wait_for(entered.wait(), WAIT)
    await peer.send(Kind.CANCEL, 5, 3, {"target": 3, "reason": CancelReason.CLIENT.value})
    reply = await peer.recv()
    assert (reply.kind, reply.id) == (Kind.CANCELLED, 5)
    assert not channel.done.done()
    await _stop(roots)


async def test_worker_refuses_a_second_cancel_while_the_first_is_pending(pair):
    channel, peer = await pair(host=False)
    entered = asyncio.Event()
    lingering = asyncio.Event()

    async def handler(scope):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            lingering.set()
            await asyncio.Event().wait()

    roots = await _serve(channel, handler)
    await peer.send(Kind.CALL, 3, None, _remote_call())
    await asyncio.wait_for(entered.wait(), WAIT)
    await peer.send(Kind.CANCEL, 5, 3, {"target": 3, "reason": CancelReason.CLIENT.value})
    await asyncio.wait_for(lingering.wait(), WAIT)
    await peer.send(Kind.CANCEL, 7, 3, {"target": 3, "reason": CancelReason.CLIENT.value})
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    await _stop(roots)


async def test_worker_reply_after_the_host_left_is_dropped(pair):
    channel, peer = await pair(host=False)
    entered = asyncio.Event()
    gate = asyncio.Event()
    finished = []

    async def handler(scope):
        entered.set()
        await gate.wait()
        finished.append(scope.frame.id)
        return _ok()

    roots = await _serve(channel, handler)
    await peer.send(Kind.CALL, 3, None, _remote_call())
    await asyncio.wait_for(entered.wait(), WAIT)
    peer.sock.close()
    assert await _outcome(channel) is None
    gate.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert finished == [3]
    assert not roots.done()
    await _stop(roots)


async def test_worker_refuses_host_calls_nested_past_the_inner_depth(pair):
    channel, peer = await pair(host=False)
    depths = []

    async def handler(scope):
        depths.append(scope.depth)
        frame = await scope.request(Kind.SDK, _sdk(), deadline=_deadline(), handler=handler)
        return _ok(frame.payload)

    roots = await _serve(channel, handler)
    await peer.send(Kind.CALL, 3, None, _remote_call(callback=1))
    ident = 5
    for callback in range(2, INNER_CALL_DEPTH + 3):
        sdk = await peer.recv()
        assert sdk.kind == Kind.SDK
        await peer.send(Kind.CALL, ident, sdk.id, _remote_call(callback=callback))
        ident += 2
    assert await _outcome(channel) == WorkerCode.PROTOCOL
    assert depths == list(range(INNER_CALL_DEPTH + 1))
    await _stop(roots)


async def test_worker_cancels_its_own_stream_read_under_the_call(pair):
    channel, peer = await pair(host=False)
    outcome = []
    sent = asyncio.Event()

    async def handler(scope):
        read = asyncio.create_task(
            scope.request(Kind.NEXT, {"stream": 1, "offset": 0}, deadline=_deadline())
        )
        await sent.wait()
        read.cancel()
        try:
            await read
        except asyncio.CancelledError:
            outcome.append("cancelled")
        return _ok(outcome)

    roots = await _serve(channel, handler)
    await peer.send(Kind.CALL, 3, None, _remote_call())
    read = await peer.recv()
    sent.set()
    cancel = await peer.recv()
    assert cancel.kind == Kind.CANCEL
    # A stream read is cancelled under the stream's parent, not under itself.
    assert (cancel.parent, cancel.payload["target"]) == (3, read.id)
    await peer.send(Kind.CANCELLED, cancel.id, 3, {})
    reply = await peer.recv()
    assert (reply.kind, reply.id, reply.payload) == (Kind.OK, 3, {"value": ["cancelled"]})
    await _stop(roots)


# Local outbox and capacity.


async def test_outbox_refuses_a_ninth_queued_control_frame():
    outbox = watch._Outbox()
    for ident in range(QUEUE_SIZE):
        outbox.put(Frame(Kind.START, 3 + 2 * ident, None, EPOCH, {}))
    with pytest.raises(WorkerCapacity):
        outbox.put(Frame(Kind.START, 99, None, EPOCH, {}))
    # Data frames have their own queue.
    outbox.put(Frame(Kind.DATA, 3, 1, EPOCH, {"offset": 0, "raw_len": 0, "base64": ""}))
    assert len(outbox.control) == QUEUE_SIZE
    assert len(outbox.data) == 1
