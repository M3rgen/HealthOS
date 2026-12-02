"""Own one clean plugin worker interpreter and reap it at the end of its channel."""

from __future__ import annotations

import asyncio
import math
import os
import secrets
import socket
import sys
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.plugin_wire import (
    MAX_ID,
    SCHEMA_DIGEST,
    CancelReason,
    Frame,
    Kind,
    Payload,
    ReplyCode,
    WorkerCode,
    budget_payload,
    encode_frame,
    read_frame,
)
from app.core.plugin_wire_values import WireError
from app.services.operations.plugin_process_limits import (
    LIMIT_EXIT,
    PROTOCOL_EXIT,
    START_FAILED_EXIT,
    WorkerChild,
    apply_worker_limits,
    exit_worker,
    watch_parent_socket,
)
from app.services.operations.plugin_process_watch import (
    Channel,
    ChannelClosed,
    Handler,
    RequestScope,
    Response,
    WorkerUnavailable,
)

START_SECONDS = 30.0
SHUTDOWN_SECONDS = 10.0
_REAP_RESERVE = 1.0
_EXIT_GRACE = 0.050
_CODE_ROOT = str(Path(__file__).resolve().parents[3])
_EXECUTABLE = os.path.abspath(sys.executable)
_BOOTSTRAP = """\
import sys
sys.path.insert(0, sys.argv[1])
from app.services.operations.plugin_process_limits import bind_worker_parent
bind_worker_parent(int(sys.argv[3]))
from app.plugin_worker import main
main(int(sys.argv[2]), sys.argv[4:])
"""


@dataclass(frozen=True, slots=True)
class WorkerIdentity:
    sdk_major: int
    build: str
    generation: int
    archive_digest: str
    manifest_digest: str

    def arguments(self) -> tuple[str, ...]:
        return (
            str(self.sdk_major),
            self.build,
            str(self.generation),
            self.archive_digest,
            self.manifest_digest,
        )

    @classmethod
    def from_arguments(cls, args: list[str]) -> WorkerIdentity:
        sdk, build, generation, archive, manifest = args
        return cls(int(sdk), build, int(generation), archive, manifest)

    def fields(self) -> Payload:
        return {
            "schema": SCHEMA_DIGEST,
            "sdk": self.sdk_major,
            "build": self.build,
            "generation": self.generation,
            "archive": self.archive_digest,
            "manifest": self.manifest_digest,
        }


def _deadline(seconds: float) -> float:
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("invalid worker timeout")
    return asyncio.get_running_loop().time() + seconds


def _exit_code(status: int, *, startup: bool = False) -> WorkerCode:
    return {
        LIMIT_EXIT: WorkerCode.LIMIT,
        PROTOCOL_EXIT: WorkerCode.PROTOCOL,
        START_FAILED_EXIT: WorkerCode.START_FAILED,
    }.get(status, WorkerCode.START_FAILED if startup else WorkerCode.CRASHED)


def _kill(child: WorkerChild) -> None:
    if child.returncode is None:
        try:
            child.kill()
        except ProcessLookupError:
            pass


async def _reap(
    child: WorkerChild,
    waiter: asyncio.Task[int],
    *,
    grace: float = 0,
) -> int:
    if grace > 0 and not waiter.done():
        done, _ = await asyncio.wait((waiter,), timeout=grace)
        if done:
            return waiter.result()
    _kill(child)
    return await asyncio.shield(waiter)


async def _launch(peer: socket.socket, identity: WorkerIdentity, workspace: str) -> WorkerChild:
    try:
        peer_fd = peer.fileno()
        command = (
            _EXECUTABLE,
            "-I",
            "-B",
            "-c",
            _BOOTSTRAP,
            _CODE_ROOT,
            str(peer_fd),
            str(os.getpid()),
            *identity.arguments(),
        )
        return WorkerChild(command, peer_fd, workspace)
    except OSError:
        raise WorkerUnavailable(WorkerCode.START_FAILED) from None
    finally:
        peer.close()


async def _end_launch(launch: asyncio.Task[WorkerChild]) -> None:
    try:
        child = await launch
    except WorkerUnavailable:
        return
    await _reap(child, asyncio.create_task(child.wait()))


async def _handshake(
    sock: socket.socket,
    hello: Frame,
    deadline: float,
) -> Payload:
    async with asyncio.timeout_at(deadline):
        await asyncio.get_running_loop().sock_sendall(sock, encode_frame(hello))
        accepted = await read_frame(sock)
        limits = accepted.payload.get("limits")
        if (
            accepted != hello.reply(Kind.ACCEPT, {**hello.payload, "limits": limits})
            or not isinstance(limits, dict)
            or (limits["address_space"] is None) == (sys.platform == "linux")
        ):
            raise WireError()
        return limits


class PluginProcess:
    """A single owning loop. Always close the handle or await its unexpected exit."""

    def __init__(
        self,
        child: WorkerChild,
        reaper: asyncio.Task[int],
        workspace: TemporaryDirectory[str],
        channel: Channel,
        limits: Payload,
    ) -> None:
        self._child = child
        self._reaper = reaper
        self._workspace = workspace
        self._channel = channel
        self.limits = limits
        self._active: set[asyncio.Task] = set()
        self._shutdown: asyncio.Task[WorkerCode | ReplyCode | None] | None = None
        self._graceful_until: float | None = None
        self._exited = asyncio.create_task(self._monitor())

    @classmethod
    async def start(
        cls, identity: WorkerIdentity, *, startup_seconds: float = START_SECONDS
    ) -> PluginProcess:
        if sys.platform not in {"linux", "darwin"} or (
            sys.platform == "linux" and threading.current_thread() is not threading.main_thread()
        ):
            raise WorkerUnavailable(WorkerCode.START_FAILED)
        startup_seconds = min(startup_seconds, START_SECONDS)
        deadline = _deadline(startup_seconds)
        hello = Frame(
            Kind.HELLO,
            1,
            None,
            secrets.token_hex(16),
            {
                **identity.fields(),
                "nonce": secrets.token_hex(16),
                "budget": budget_payload(),
                "remaining_ms": max(1, int(min(startup_seconds, MAX_ID // 1000) * 1000)),
            },
        )
        # Validate local metadata before acquiring any operating-system resources.
        encode_frame(hello)
        start = asyncio.create_task(cls._start(identity, hello, deadline))
        try:
            return await asyncio.shield(start)
        except asyncio.CancelledError:
            await asyncio.shield(asyncio.create_task(_cancel_start(start)))
            raise

    @classmethod
    async def _start(cls, identity: WorkerIdentity, hello: Frame, deadline: float) -> PluginProcess:
        try:
            startup = _Startup()
        except OSError:
            raise WorkerUnavailable(WorkerCode.START_FAILED) from None
        with startup:
            channel, limits = await startup.connect(identity, hello, deadline)
            return cls(*startup.transfer(), channel, limits)

    @property
    def pid(self) -> int:
        return self._child.pid

    @property
    def returncode(self) -> int | None:
        return self._child.returncode

    @property
    def available(self) -> bool:
        return not self._channel.done.done() and self._shutdown is None and self.returncode is None

    async def wait_unavailable(self) -> None:
        await asyncio.shield(self._channel.done)

    async def abort(self) -> None:
        self._channel.finish(None)
        _kill(self._child)
        await asyncio.shield(self._exited)

    async def wait_closed(self) -> WorkerCode | ReplyCode | None:
        code = await asyncio.shield(self._exited)
        if self._shutdown is not None:
            return await asyncio.shield(self._shutdown)
        return code

    async def _monitor(self) -> WorkerCode | None:
        done, _ = await asyncio.wait(
            (self._channel.done, self._reaper), return_when=asyncio.FIRST_COMPLETED
        )
        if self._channel.done not in done:
            # An exited peer can leave its last bytes in the socket. Give the reader
            # time to distinguish a truncated frame from a close between frames.
            await asyncio.wait((self._channel.done,), timeout=_EXIT_GRACE)
        code = self._channel.done.result() if self._channel.done.done() else None
        self._channel.finish(code)
        grace = _EXIT_GRACE if code is None else 0
        if code is not None or (self._shutdown is not None and self._graceful_until is None):
            _kill(self._child)
            grace = 0
        if self._graceful_until is not None:
            grace = max(0, self._graceful_until - asyncio.get_running_loop().time())
        try:
            try:
                await self._channel.close()
            finally:
                status = await _reap(self._child, self._reaper, grace=grace)
        finally:
            self._workspace.cleanup()
        if self._graceful_until is not None and code is None:
            return None
        return code or _exit_code(status)

    async def request(
        self, kind: Kind, payload: Payload, *, deadline: float, handler: Handler | None = None
    ) -> Frame:
        """Use an absolute host-loop deadline. Handle reverse requests in this task."""
        if not math.isfinite(deadline):
            raise ValueError("invalid worker deadline")
        if self._shutdown is not None:
            raise WorkerUnavailable(WorkerCode.CRASHED)
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("worker requests require an owning task")
        self._active.add(task)
        try:
            return await self._channel.request(kind, payload, deadline=deadline, handler=handler)
        except ChannelClosed:
            raise WorkerUnavailable(
                await asyncio.shield(self._exited) or WorkerCode.CRASHED
            ) from None
        except asyncio.CancelledError:
            if asyncio.get_running_loop().time() >= deadline:
                self._channel.finish(WorkerCode.TIMEOUT)
            if self._channel.done.done() and self._channel.done.result() is not None:
                await asyncio.shield(self._exited)
            raise
        finally:
            self._active.discard(task)

    async def close(self, *, deadline: float | None = None) -> WorkerCode | ReplyCode | None:
        end = _shutdown_deadline(deadline)
        return await asyncio.shield(self._start_shutdown(end))

    def _start_shutdown(self, deadline: float) -> asyncio.Task[WorkerCode | ReplyCode | None]:
        if self._shutdown is None:
            self._shutdown = asyncio.create_task(self._stop(deadline))
        return self._shutdown

    async def _stop(self, deadline: float) -> WorkerCode | ReplyCode | None:
        error: ReplyCode | None = None
        calls = tuple(self._active)
        for task in calls:
            task.cancel(CancelReason.SHUTDOWN)
        stop_by = deadline - _REAP_RESERVE
        try:
            # Caller tasks may continue after request() returns. Wait for the channel's
            # cancelled scopes, rather than unrelated work in those caller tasks.
            async with asyncio.timeout_at(stop_by):
                await self._channel.quiesce()
                reply = await self._channel.request(Kind.STOP, {}, deadline=stop_by)
                if reply.kind == Kind.OK:
                    self._graceful_until = deadline
                elif reply.kind == Kind.ERR:
                    error = ReplyCode(reply.payload["code"])
        except TimeoutError:
            self._channel.finish(WorkerCode.TIMEOUT)
        except ChannelClosed:
            # The monitor classifies the channel or child exit below.
            pass
        finally:
            self._channel.finish(None)
            code = await asyncio.shield(self._exited)
        return error or code


class _Startup:
    """Temporary owner until a successful ACCEPT transfers all resources together."""

    def __init__(self) -> None:
        self._workspace: TemporaryDirectory[str] | None = TemporaryDirectory(
            prefix="healthos-worker-"
        )
        self._sock: socket.socket | None = None
        self._child: WorkerChild | None = None
        self._reaper: asyncio.Task[int] | None = None

    def __enter__(self) -> _Startup:
        return self

    def __exit__(self, *_error: object) -> None:
        if self._sock is not None:
            self._sock.close()
        if self._workspace is not None:
            self._workspace.cleanup()
        if self._child is not None and (self._reaper is None or not self._reaper.done()):
            raise RuntimeError("worker startup exited before reaping its child")

    def transfer(
        self,
    ) -> tuple[WorkerChild, asyncio.Task[int], TemporaryDirectory[str]]:
        if self._child is None or self._reaper is None or self._workspace is None:
            raise RuntimeError("worker startup ownership is incomplete")
        child, reaper = self._child, self._reaper
        self._child = self._sock = None
        # Retain the directory until the process owner reaps the worker.
        workspace = self._workspace
        self._workspace = None
        return child, reaper, workspace

    async def connect(
        self, identity: WorkerIdentity, hello: Frame, deadline: float
    ) -> tuple[Channel, Payload]:
        if self._workspace is None:
            raise RuntimeError("worker startup workspace is unavailable")
        try:
            sock, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        except OSError:
            raise WorkerUnavailable(WorkerCode.START_FAILED) from None
        self._sock = sock
        try:
            sock.setblocking(False)
        except OSError:
            peer.close()
            raise WorkerUnavailable(WorkerCode.START_FAILED) from None
        launch = asyncio.create_task(_launch(peer, identity, self._workspace.name))
        try:
            child = await asyncio.shield(launch)
        except asyncio.CancelledError:
            await asyncio.shield(asyncio.create_task(_end_launch(launch)))
            raise
        self._child = child
        self._reaper = asyncio.create_task(child.wait())
        try:
            limits = await _handshake(sock, hello, deadline)
        except (WireError, TimeoutError, MemoryError, asyncio.CancelledError) as error:
            await _reap(child, self._reaper)
            if isinstance(error, asyncio.CancelledError):
                raise
            if isinstance(error, WireError):
                raise WorkerUnavailable(WorkerCode.PROTOCOL) from None
            if isinstance(error, MemoryError):
                raise WorkerUnavailable(WorkerCode.LIMIT) from None
            raise WorkerUnavailable(WorkerCode.TIMEOUT) from None
        except (EOFError, OSError):
            status = await _reap(child, self._reaper, grace=_EXIT_GRACE)
            raise WorkerUnavailable(_exit_code(status, startup=True)) from None
        return Channel(sock, hello.epoch, host=True), limits


async def _cancel_start(start: asyncio.Task[PluginProcess]) -> None:
    start.cancel()
    try:
        worker = await start
    except (asyncio.CancelledError, WorkerUnavailable):
        return
    await worker.close(deadline=asyncio.get_running_loop().time())


def _shutdown_deadline(deadline: float | None) -> float:
    maximum = _deadline(SHUTDOWN_SECONDS)
    return min(maximum, deadline) if deadline is not None else maximum


async def close_workers(workers: Iterable[PluginProcess], *, deadline: float | None = None) -> None:
    """Close admissions immediately and give all workers the same shutdown deadline."""
    end = _shutdown_deadline(deadline)
    tasks = [worker._start_shutdown(end) for worker in workers]
    await asyncio.gather(*(asyncio.shield(task) for task in tasks))


async def _empty_worker(scope: RequestScope) -> Response:
    if scope.frame.kind in (Kind.START, Kind.STOP):
        return Response(Kind.OK, {"value": None})
    return Response(Kind.ERR, {"code": ReplyCode.CALLBACK_FAILED.value})


async def accept_worker(sock: socket.socket, identity: WorkerIdentity, limits: Payload) -> Frame:
    hello = await read_frame(sock)
    if hello.kind != Kind.HELLO or hello.id != 1 or hello.parent is not None:
        raise WireError()
    if any(hello.payload[key] != value for key, value in identity.fields().items()):
        raise WireError()
    accepted = hello.reply(Kind.ACCEPT, {**hello.payload, "limits": limits})
    await asyncio.get_running_loop().sock_sendall(sock, encode_frame(accepted))
    return hello


async def _worker_loop(
    sock: socket.socket, identity: WorkerIdentity, limits: Payload, handler: Handler
) -> None:
    async with asyncio.timeout(START_SECONDS):
        hello = await accept_worker(sock, identity, limits)
    channel = Channel(sock, hello.epoch, host=False)
    loop = asyncio.get_running_loop()
    previous_factory = loop.get_task_factory()
    try:
        roots = asyncio.create_task(channel.serve_roots(handler))
        done, _ = await asyncio.wait((roots, channel.done), return_when=asyncio.FIRST_COMPLETED)
        if roots in done:
            roots.result()
        code = channel.done.result()
        # Leave the socket to the kernel when exiting, preserving the status seen at EOF.
        if code == WorkerCode.LIMIT:
            exit_worker(LIMIT_EXIT)
        if code == WorkerCode.PROTOCOL:
            exit_worker(PROTOCOL_EXIT)
        roots.cancel()
        await asyncio.gather(roots, return_exceptions=True)
        await channel.close()
    finally:
        # Runner creates its teardown tasks before the event loop is running.
        loop.set_task_factory(previous_factory)


def worker_main(fd: int, identity: WorkerIdentity, handler: Handler = _empty_worker) -> None:
    """Run the registered local handler. The bootstrap has already bound the parent."""
    if sys.platform == "darwin":
        os.environ.pop("__CF_USER_TEXT_ENCODING", None)
    try:
        limits = apply_worker_limits()
        sock = socket.socket(fileno=fd)
        sock.set_inheritable(False)
        sock.setblocking(False)
        if sys.platform == "darwin":
            watch_parent_socket(fd)
        asyncio.run(_worker_loop(sock, identity, limits, handler))
    except MemoryError:
        exit_worker(LIMIT_EXIT)
    except WireError:
        exit_worker(PROTOCOL_EXIT)
    except (EOFError, OSError, TimeoutError):
        exit_worker(START_FAILED_EXIT)
