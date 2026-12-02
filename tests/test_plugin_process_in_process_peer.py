"""Host process handle and worker loop wired together over a socket pair, in one process.

The worker side runs ``_worker_loop`` as a task and a fake child stands in for the
interpreter, so the host's request, shutdown and exit classification can be checked
without starting a worker process.
"""

import asyncio
import gc
import os
import secrets
import socket
import sys
import threading
import warnings
from tempfile import TemporaryDirectory

import pytest

from app.core.plugin_wire import (
    Frame,
    Kind,
    ReplyCode,
    WorkerCode,
    budget_payload,
    decode_frame,
    encode_frame,
)
from app.core.plugin_wire_values import WireError
from app.services.operations import plugin_process
from app.services.operations.plugin_process import (
    PluginProcess,
    WorkerIdentity,
    accept_worker,
)
from app.services.operations.plugin_process_limits import (
    LIMIT_EXIT,
    PROTOCOL_EXIT,
    START_FAILED_EXIT,
)
from app.services.operations.plugin_process_watch import Channel, Response, WorkerUnavailable

IDENTITY = WorkerIdentity(1, "synthetic-build", 17, "a" * 64, "b" * 64)
LIMITS = {
    "address_space": 512 * 1024**2 if sys.platform == "linux" else None,
    "files": 64,
    "core": 0,
    "nice": 10,
    "diagnostic": None,
}
WAIT = 2.0


def _hello(identity=IDENTITY):
    return Frame(
        Kind.HELLO,
        1,
        None,
        secrets.token_hex(16),
        {
            **identity.fields(),
            "nonce": secrets.token_hex(16),
            "budget": budget_payload(),
            "remaining_ms": 5_000,
        },
    )


def _deadline(seconds=5.0):
    return asyncio.get_running_loop().time() + seconds


class FakeChild:
    """The host only needs pid, returncode, kill() and wait() from its child."""

    pid = 424242

    def __init__(self):
        self.returncode = None
        self.killed = False
        self._status = asyncio.get_running_loop().create_future()

    def exit(self, status):
        if self.returncode is None:
            self.returncode = status
            self._status.set_result(status)

    def kill(self):
        self.killed = True
        self.exit(-9)

    async def wait(self):
        return await asyncio.shield(self._status)


@pytest.fixture
def exits(monkeypatch):
    statuses = []
    monkeypatch.setattr(plugin_process, "exit_worker", statuses.append)
    return statuses


async def _ok_worker(scope):
    return Response(Kind.OK, {"value": scope.frame.kind.value})


async def _connect(handler, exits, *, limits=LIMITS):
    host_sock, worker_sock = socket.socketpair()
    host_sock.setblocking(False)
    worker_sock.setblocking(False)
    child = FakeChild()

    async def worker():
        try:
            await plugin_process._worker_loop(worker_sock, IDENTITY, limits, handler)
        finally:
            worker_sock.close()
            child.exit(exits[-1] if exits else 0)

    task = asyncio.create_task(worker())
    hello = _hello()
    accepted = await plugin_process._handshake(host_sock, hello, _deadline())
    channel = Channel(host_sock, hello.epoch, host=True)
    process = PluginProcess(
        child,
        asyncio.create_task(child.wait()),
        TemporaryDirectory(prefix="healthos-test-worker-"),
        channel,
        accepted,
    )
    return process, child, task


async def test_start_and_stop_round_trip_then_close_gracefully(exits):
    process, child, worker = await _connect(_ok_worker, exits)
    assert process.limits == LIMITS
    assert process.pid == FakeChild.pid
    assert process.available
    reply = await process.request(Kind.START, {}, deadline=_deadline())
    assert (reply.kind, reply.payload) == (Kind.OK, {"value": "START"})
    assert await asyncio.wait_for(process.close(deadline=_deadline()), WAIT) is None
    await asyncio.wait_for(worker, WAIT)
    assert not process.available
    assert process.returncode == 0
    assert not child.killed
    assert exits == []
    assert await process.wait_closed() is None


async def test_stop_error_is_reported_by_close(exits):
    async def refuse_stop(scope):
        if scope.frame.kind == Kind.STOP:
            return Response(Kind.ERR, {"code": ReplyCode.STOP_FAILED.value})
        return Response(Kind.OK, {"value": None})

    process, _child, worker = await _connect(refuse_stop, exits)
    outcome = await asyncio.wait_for(process.close(deadline=_deadline()), WAIT)
    assert outcome == ReplyCode.STOP_FAILED
    await asyncio.wait_for(worker, WAIT)
    assert await process.wait_closed() == ReplyCode.STOP_FAILED


async def test_requests_after_shutdown_and_with_infinite_deadlines_are_refused(exits):
    process, _child, worker = await _connect(_ok_worker, exits)
    with pytest.raises(ValueError, match="invalid worker deadline"):
        await process.request(Kind.START, {}, deadline=float("inf"))
    await asyncio.wait_for(process.close(deadline=_deadline()), WAIT)
    with pytest.raises(WorkerUnavailable) as refused:
        await process.request(Kind.START, {}, deadline=_deadline())
    assert refused.value.args == (WorkerCode.CRASHED,)
    await asyncio.wait_for(worker, WAIT)


async def test_worker_protocol_failure_is_classified_from_its_exit_status(exits):
    async def wrong_terminal(scope):
        return Response(Kind.END, {"total": 0})

    process, child, worker = await _connect(wrong_terminal, exits)
    with pytest.raises(WorkerUnavailable) as failed:
        await process.request(Kind.START, {}, deadline=_deadline())
    assert failed.value.args == (WorkerCode.PROTOCOL,)
    await asyncio.wait_for(worker, WAIT)
    assert exits == [PROTOCOL_EXIT]
    assert child.returncode == PROTOCOL_EXIT
    assert await process.wait_closed() == WorkerCode.PROTOCOL


async def test_worker_out_of_memory_is_classified_as_a_limit(exits):
    async def exhausted(scope):
        raise MemoryError

    process, _child, worker = await _connect(exhausted, exits)
    with pytest.raises(WorkerUnavailable) as failed:
        await process.request(Kind.START, {}, deadline=_deadline())
    assert failed.value.args == (WorkerCode.LIMIT,)
    await asyncio.wait_for(worker, WAIT)
    assert exits == [LIMIT_EXIT]


async def test_cancelled_request_at_its_deadline_times_the_worker_out(exits):
    async def stuck(scope):
        await asyncio.Event().wait()

    process, child, worker = await _connect(stuck, exits)
    request = asyncio.create_task(process.request(Kind.START, {}, deadline=_deadline(0.05)))
    with pytest.raises(WorkerUnavailable) as failed:
        await asyncio.wait_for(request, WAIT)
    assert failed.value.args == (WorkerCode.TIMEOUT,)
    assert child.killed
    assert await process.wait_closed() == WorkerCode.TIMEOUT
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


async def test_abort_kills_the_child_and_waits_for_its_exit(exits):
    process, child, worker = await _connect(_ok_worker, exits)
    await process.abort()
    assert child.killed
    assert process.returncode == -9
    assert not process.available
    await process.wait_unavailable()
    await asyncio.wait_for(worker, WAIT)
    # An abort gives up the graceful path: the killed child counts as a crash.
    assert await process.wait_closed() == WorkerCode.CRASHED


async def test_worker_exit_without_a_channel_diagnosis_is_a_crash(exits):
    process, child, worker = await _connect(_ok_worker, exits)
    # The interpreter dies between frames with an unclassified status.
    child.exit(3)
    assert await asyncio.wait_for(process.wait_closed(), WAIT) == WorkerCode.CRASHED
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


async def test_close_cancels_requests_in_flight_for_shutdown(exits):
    reasons = []
    entered = asyncio.Event()

    async def worker_handler(scope):
        if scope.frame.kind == Kind.STOP:
            return Response(Kind.OK, {"value": None})
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            reasons.append(scope.cancellation.payload["reason"])
            raise

    process, child, worker = await _connect(worker_handler, exits)
    request = asyncio.create_task(process.request(Kind.START, {}, deadline=_deadline()))
    await asyncio.wait_for(entered.wait(), WAIT)
    await asyncio.wait_for(plugin_process.close_workers([process], deadline=_deadline()), WAIT)
    with pytest.raises(asyncio.CancelledError):
        await request
    await asyncio.wait_for(worker, WAIT)
    assert reasons == ["shutdown"]
    assert not child.killed
    assert await process.wait_closed() is None


async def test_caller_cancellation_is_forwarded_to_the_worker(exits):
    reasons = []
    entered = asyncio.Event()

    async def worker_handler(scope):
        if scope.frame.kind == Kind.STOP:
            return Response(Kind.OK, {"value": None})
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            reasons.append(scope.cancellation.payload["reason"])
            raise

    process, _child, worker = await _connect(worker_handler, exits)
    request = asyncio.create_task(process.request(Kind.START, {}, deadline=_deadline()))
    await asyncio.wait_for(entered.wait(), WAIT)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert reasons == ["client_cancelled"]
    assert process.available
    assert await asyncio.wait_for(process.close(deadline=_deadline()), WAIT) is None
    await asyncio.wait_for(worker, WAIT)


async def test_stuck_stop_is_a_timeout_and_the_child_is_killed(exits):
    async def stuck_stop(scope):
        await asyncio.Event().wait()

    process, child, worker = await _connect(stuck_stop, exits)
    loop = asyncio.get_running_loop()
    # The reap reserve is one second, leaving a short window for the STOP itself.
    outcome = await asyncio.wait_for(process.close(deadline=loop.time() + 1.05), WAIT)
    assert outcome == WorkerCode.TIMEOUT
    assert child.killed
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


async def test_worker_that_dies_during_stop_is_classified_by_its_exit(exits):
    async def dying_stop(scope):
        if scope.frame.kind == Kind.STOP:
            raise MemoryError
        return Response(Kind.OK, {"value": None})

    process, _child, worker = await _connect(dying_stop, exits)
    assert await asyncio.wait_for(process.close(deadline=_deadline()), WAIT) == WorkerCode.LIMIT
    await asyncio.wait_for(worker, WAIT)
    assert exits == [LIMIT_EXIT]


# Handshake and admission without a channel.


async def test_handshake_accepts_only_an_exact_echo_with_platform_limits():
    host, worker = socket.socketpair()
    host.setblocking(False)
    worker.setblocking(False)
    try:
        hello = _hello()
        handshake = asyncio.create_task(plugin_process._handshake(host, hello, _deadline()))
        received = await accept_worker(worker, IDENTITY, LIMITS)
        assert received == hello
        assert await asyncio.wait_for(handshake, WAIT) == LIMITS
        # The other platform's address-space shape is refused.
        wrong = {
            **LIMITS,
            "address_space": None if sys.platform == "linux" else 512 * 1024**2,
        }
        hello = _hello()
        handshake = asyncio.create_task(plugin_process._handshake(host, hello, _deadline()))
        await accept_worker(worker, IDENTITY, wrong)
        with pytest.raises(WireError):
            await asyncio.wait_for(handshake, WAIT)
    finally:
        host.close()
        worker.close()


@pytest.mark.parametrize(
    "hello",
    [
        _hello(WorkerIdentity(1, "synthetic-build", 18, "a" * 64, "b" * 64)),
        _hello(WorkerIdentity(1, "other-build", 17, "a" * 64, "b" * 64)),
        Frame(Kind.HELLO, 3, None, "e" * 32, _hello().payload),
        Frame(Kind.OK, 1, None, "e" * 32, {"value": None}),
    ],
    ids=["generation", "build", "id", "kind"],
)
async def test_worker_refuses_a_hello_for_another_identity(hello):
    host, worker = socket.socketpair()
    host.setblocking(False)
    worker.setblocking(False)
    try:
        await asyncio.get_running_loop().sock_sendall(host, encode_frame(hello))
        with pytest.raises(WireError):
            await accept_worker(worker, IDENTITY, LIMITS)
    finally:
        host.close()
        worker.close()


async def test_empty_worker_starts_and_stops_but_refuses_calls():
    scope = type("Scope", (), {})()
    for kind, expected in (
        (Kind.START, Response(Kind.OK, {"value": None})),
        (Kind.STOP, Response(Kind.OK, {"value": None})),
        (Kind.CALL, Response(Kind.ERR, {"code": ReplyCode.CALLBACK_FAILED.value})),
    ):
        scope.frame = Frame(kind, 3, None, "e" * 32, {})
        assert await plugin_process._empty_worker(scope) == expected


# Small pure pieces.


def test_identity_round_trips_through_its_arguments():
    assert WorkerIdentity.from_arguments(list(IDENTITY.arguments())) == IDENTITY


@pytest.mark.parametrize(
    ("status", "startup", "code"),
    [
        (LIMIT_EXIT, False, WorkerCode.LIMIT),
        (PROTOCOL_EXIT, True, WorkerCode.PROTOCOL),
        (START_FAILED_EXIT, False, WorkerCode.START_FAILED),
        (1, True, WorkerCode.START_FAILED),
        (-9, False, WorkerCode.CRASHED),
    ],
)
def test_exit_status_maps_to_a_worker_code(status, startup, code):
    assert plugin_process._exit_code(status, startup=startup) == code


@pytest.mark.parametrize("seconds", [0, -1, float("nan"), float("inf")])
async def test_worker_timeouts_must_be_finite_and_positive(seconds):
    with pytest.raises(ValueError, match="invalid worker timeout"):
        plugin_process._deadline(seconds)


def test_kill_ignores_a_child_that_already_left():
    class Gone:
        returncode = None

        def kill(self):
            raise ProcessLookupError

    plugin_process._kill(Gone())


async def test_reap_returns_within_the_grace_without_killing():
    child = FakeChild()
    waiter = asyncio.create_task(child.wait())
    asyncio.get_running_loop().call_soon(child.exit, 0)
    assert await plugin_process._reap(child, waiter, grace=1.0) == 0
    assert not child.killed


async def test_start_is_refused_on_an_unsupported_platform(monkeypatch):
    monkeypatch.setattr(plugin_process.sys, "platform", "synthetic-os")
    with pytest.raises(WorkerUnavailable) as refused:
        await PluginProcess.start(IDENTITY)
    assert refused.value.args == (WorkerCode.START_FAILED,)


async def test_start_without_a_workspace_is_a_start_failure(monkeypatch):
    def unavailable(**_kwargs):
        raise OSError("synthetic: no workspace")

    monkeypatch.setattr(plugin_process, "TemporaryDirectory", unavailable)
    with pytest.raises(WorkerUnavailable) as refused:
        await PluginProcess.start(IDENTITY, startup_seconds=1)
    assert refused.value.args == (WorkerCode.START_FAILED,)


async def test_start_without_a_socket_pair_is_a_start_failure(monkeypatch):
    def unavailable(*_args):
        raise OSError("synthetic: no sockets")

    monkeypatch.setattr(plugin_process.socket, "socketpair", unavailable)
    with pytest.raises(WorkerUnavailable) as refused:
        await PluginProcess.start(IDENTITY, startup_seconds=1)
    assert refused.value.args == (WorkerCode.START_FAILED,)


async def test_startup_owner_refuses_incomplete_transfers():
    startup = plugin_process._Startup()
    with startup:
        with pytest.raises(RuntimeError, match="ownership is incomplete"):
            startup.transfer()
    startup._workspace = None
    with pytest.raises(RuntimeError, match="workspace is unavailable"):
        await startup.connect(IDENTITY, _hello(), _deadline())
    # Leaving before the child was reaped is a programming error.
    startup = plugin_process._Startup()
    startup._child = FakeChild()
    with pytest.raises(RuntimeError, match="before reaping its child"):
        startup.__exit__(None, None, None)


# The worker entry point, with the process-wide effects replaced.


def _worker_main(monkeypatch, host_action, *, limits=None, after=None):
    statuses = []
    monkeypatch.setattr(plugin_process, "exit_worker", statuses.append)
    monkeypatch.setattr(
        plugin_process,
        "apply_worker_limits",
        limits or (lambda: dict(LIMITS)),
    )
    monkeypatch.setattr(plugin_process, "watch_parent_socket", lambda fd: None)
    monkeypatch.setenv("__CF_USER_TEXT_ENCODING", "0x0:0:0")
    host, worker = socket.socketpair()
    try:
        host_action(host)
        fd = os.dup(worker.fileno())
        worker.close()
        with warnings.catch_warnings():
            # A real worker exits here; the recorded exit leaves its socket to the collector.
            warnings.simplefilter("ignore", ResourceWarning)
            plugin_process.worker_main(fd, IDENTITY)
            gc.collect()
        if after is not None:
            after(host)
    finally:
        host.close()
        worker.close()
    return statuses


def test_worker_main_reports_a_host_that_left_as_a_start_failure(monkeypatch):
    assert _worker_main(monkeypatch, lambda host: host.shutdown(socket.SHUT_WR)) == [
        START_FAILED_EXIT
    ]


def test_worker_main_reports_a_garbled_hello_as_a_protocol_failure(monkeypatch):
    def garble(host):
        host.sendall(b"\x00\x00\x00\x02{]")

    assert _worker_main(monkeypatch, garble) == [PROTOCOL_EXIT]


def test_worker_main_reports_exhausted_limits(monkeypatch):
    def exhausted():
        raise MemoryError

    assert _worker_main(monkeypatch, lambda host: None, limits=exhausted) == [LIMIT_EXIT]


def test_worker_main_serves_until_the_host_closes(monkeypatch):
    hello = _hello()
    received = []

    def read_one(host):
        header = host.recv(4, socket.MSG_WAITALL)
        size = int.from_bytes(header, "big")
        return decode_frame(host.recv(size, socket.MSG_WAITALL))

    def converse(host):
        host.settimeout(WAIT)
        host.sendall(encode_frame(hello))
        received.append(read_one(host))
        host.sendall(encode_frame(Frame(Kind.STOP, 3, None, hello.epoch, {})))
        received.append(read_one(host))
        host.shutdown(socket.SHUT_WR)

    threads = []

    def host_session(host):
        thread = threading.Thread(target=converse, args=(host,))
        thread.start()
        threads.append(thread)

    def join(_host):
        threads[0].join(WAIT)

    assert _worker_main(monkeypatch, host_session, after=join) == []
    assert [(frame.kind, frame.id) for frame in received] == [(Kind.ACCEPT, 1), (Kind.OK, 3)]
    assert received[0].payload["limits"] == LIMITS
    assert received[1].payload == {"value": None}
