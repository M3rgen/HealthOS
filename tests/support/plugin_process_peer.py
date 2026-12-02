"""Synthetic worker handlers and raw peers for real subprocess tests."""

from __future__ import annotations

import asyncio
import ctypes
import errno
import os
import resource
import signal
import socket
import sys
from pathlib import Path

from app.core.plugin_wire import MAX_FRAME, Frame, Kind, Payload, encode_frame, read_frame
from app.core.plugin_wire_values import decode_bytes
from app.services.operations.plugin_process import (
    PluginProcess,
    WorkerIdentity,
    accept_worker,
    worker_main,
)
from app.services.operations.plugin_process_limits import apply_worker_limits
from app.services.operations.plugin_process_watch import RequestScope, Response, WorkerCapacity

IDENTITY = WorkerIdentity(1, "synthetic-build", 17, "a" * 64, "b" * 64)
ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP = """\
import sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[1] + '/tests')
from app.services.operations.plugin_process_limits import bind_worker_parent
bind_worker_parent(int(sys.argv[3]))
from support.plugin_process_peer import entry
entry(sys.argv)
"""
_RUN_HELPER = """\
import sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[1] + '/tests')
from support.plugin_process_peer import parent_death_helper
parent_death_helper(sys.argv[2])
"""


def call_payload(action: str, *, callback: int = 1, args: list | None = None) -> Payload:
    return {
        "interface": "synthetic",
        "slot": action,
        "callback": callback,
        "args": [] if args is None else args,
        "context": None,
    }


def ok(value=None) -> Response:
    return Response(Kind.OK, {"value": value})


def _fd_result(fd: int) -> bool | list[int]:
    # Inspect the file identity, since the numeric descriptor can be reused by the event loop.
    try:
        stat = os.fstat(fd)
    except OSError as error:
        if error.errno != errno.EBADF:
            raise
        return False
    return [stat.st_dev, stat.st_ino]


def _fill_descriptors() -> int:
    opened = []
    try:
        while True:
            opened.append(os.open(os.devnull, os.O_RDONLY))
    except OSError as error:
        return error.errno
    finally:
        for fd in opened:
            os.close(fd)


def _describe_identity(fd: int) -> Payload:
    return {
        "pid": os.getpid(),
        "uid": os.geteuid(),
        "isolated": bool(sys.flags.isolated),
        "bytecode": sys.dont_write_bytecode,
        "inherited": _fd_result(fd),
        "env": sorted(os.environ),
        "mode": Path.cwd().stat().st_mode & 0o777,
    }


def oom_score() -> int:
    return int(Path("/proc/self/oom_score_adj").read_text(encoding="ascii"))


def _describe_limits() -> Payload:
    return {
        "address_space": list(resource.getrlimit(resource.RLIMIT_AS)),
        "files": list(resource.getrlimit(resource.RLIMIT_NOFILE)),
        "core": list(resource.getrlimit(resource.RLIMIT_CORE)),
        "nice": os.nice(0),
        "full": _fill_descriptors(),
        "oom": oom_score() if sys.platform == "linux" else None,
    }


async def _sdk(scope: RequestScope, operation: str, args: Payload) -> Frame:
    return await scope.request(Kind.SDK, {"op": operation, "args": args}, deadline=scope.deadline)


class SyntheticWorker:
    def __init__(self, *, stuck_stop: bool = False) -> None:
        self.stuck_stop = stuck_stop
        self.cleaned = 0
        self.barrier = asyncio.Event()

    async def dispatch(self, scope: RequestScope) -> Response:
        if scope.frame.kind == Kind.LOAD:
            return Response(Kind.REGISTERED, {"registrations": []})
        if scope.frame.kind == Kind.STOP and self.stuck_stop:
            await asyncio.Event().wait()
        if scope.frame.kind in (Kind.START, Kind.STOP):
            return ok()
        action = scope.frame.payload["slot"]
        args = scope.frame.payload["args"]
        if action == "echo":
            return ok(args)
        if action == "barrier":
            await _sdk(scope, "probe.ready", {})
            await self.barrier.wait()
            return ok("released")
        if action == "release":
            self.barrier.set()
            return ok("done")
        if action == "reverse":
            reply = await scope.request(
                Kind.SDK,
                {"op": "probe.reverse", "args": {}},
                deadline=scope.deadline,
                handler=self.dispatch,
            )
            return ok(reply.payload["value"])
        if action == "pull":
            part = await scope.request(
                Kind.NEXT, {"stream": 1, "offset": 0}, deadline=scope.deadline
            )
            chunk = decode_bytes({key: part.payload[key] for key in ("base64", "raw_len")})
            end = await scope.request(
                Kind.NEXT, {"stream": 1, "offset": len(chunk)}, deadline=scope.deadline
            )
            return ok([chunk.decode("ascii"), end.payload["total"]])
        if action == "identity":
            return ok(_describe_identity(args[0]))
        if action == "limits":
            return ok(_describe_limits())
        if action == "memory":
            assert sys.platform == "linux" and resource.getrlimit(resource.RLIMIT_AS)[0] > 0
            bytearray(2 * 1024**3)
            raise AssertionError("allocation unexpectedly succeeded")
        if action == "memory-error":
            raise MemoryError()
        if action == "cleaned":
            return ok(self.cleaned)
        await _sdk(scope, "probe.ready", {})
        await self._failure(action)
        raise AssertionError("unknown synthetic operation")

    async def _failure(self, action: str) -> None:
        match action:
            case "hold":
                try:
                    await asyncio.Event().wait()
                finally:
                    self.cleaned += 1
            case "uncooperative":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await asyncio.Event().wait()
            case "cpu":
                while True:
                    pass
            case "stop-self":
                os.kill(os.getpid(), signal.SIGSTOP)
            case "exit":
                os._exit(42)


def _packet(body: bytes) -> bytes:
    return len(body).to_bytes(4, "big") + body


async def _raw_session(sock: socket.socket, identity: WorkerIdentity, mode: str) -> None:
    loop = asyncio.get_running_loop()
    limits = apply_worker_limits()
    if mode == "bad-handshake":
        hello = await read_frame(sock)
        reply = hello.reply(Kind.ACCEPT, {**hello.payload, "nonce": "0" * 32, "limits": limits})
        await loop.sock_sendall(sock, encode_frame(reply))
        return
    if mode == "startup-stuck":
        await asyncio.Event().wait()
    await accept_worker(sock, identity, limits)
    request = await read_frame(sock)
    match mode:
        case "prefix":
            await loop.sock_sendall(sock, (MAX_FRAME + 1).to_bytes(4, "big"))
        case "zero-prefix":
            await loop.sock_sendall(sock, bytes(4))
        case "utf8":
            await loop.sock_sendall(sock, _packet(b"\xff"))
        case "json":
            await loop.sock_sendall(sock, _packet(b'{"v",1}'))
        case "truncated":
            await loop.sock_sendall(sock, b"\x00\x00\x00\x20{}")
            return
        case "disconnect":
            return
        case "duplicate":
            packet = encode_frame(request.reply(Kind.OK, {"value": None}))
            await loop.sock_sendall(sock, packet + packet)
        case "split-joined":
            second = await read_frame(sock)
            packet = encode_frame(second.reply(Kind.OK, {"value": "second"})) + encode_frame(
                request.reply(Kind.OK, {"value": "first"})
            )
            await loop.sock_sendall(sock, packet[:2])
            await asyncio.sleep(0)
            await loop.sock_sendall(sock, packet[2:])
        case "sdk-overflow":
            for ident in range(2, 20, 2):
                frame = Frame(
                    Kind.SDK,
                    ident,
                    request.id,
                    request.epoch,
                    {
                        "op": "probe.flood",
                        "args": {},
                    },
                )
                await loop.sock_sendall(sock, encode_frame(frame))
        case "unsolicited-data":
            frame = Frame(
                Kind.DATA,
                99,
                request.id,
                request.epoch,
                {
                    "base64": "AA==",
                    "raw_len": 1,
                    "offset": 0,
                },
            )
            await loop.sock_sendall(sock, encode_frame(frame))
        case "late-cancelled":
            cancellation = await read_frame(sock)
            await loop.sock_sendall(sock, encode_frame(request.reply(Kind.OK, {"value": None})))
            await loop.sock_sendall(sock, encode_frame(cancellation.reply(Kind.CANCELLED, {})))
            request = await read_frame(sock)
            await loop.sock_sendall(sock, encode_frame(request.reply(Kind.OK, {"value": True})))
        case _:
            raise AssertionError("unknown raw peer scenario")
    await asyncio.Event().wait()


def entry(argv: list[str]) -> None:
    fd = int(argv[2])
    identity = WorkerIdentity.from_arguments(argv[4:])
    # The archive digest doubles as a test-side mode selector. No production code reads it.
    mode = _MODES[identity.archive_digest]
    if mode in ("worker", "stuck-stop", "low-memory"):
        if mode == "low-memory":
            cap = 160 * 1024**2
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        worker_main(fd, identity, SyntheticWorker(stuck_stop=mode == "stuck-stop").dispatch)
    else:
        with socket.socket(fileno=fd) as sock:
            sock.set_inheritable(False)
            sock.setblocking(False)
            asyncio.run(_raw_session(sock, identity, mode))


_MODE_NAMES = (
    "worker",
    "stuck-stop",
    "low-memory",
    "bad-handshake",
    "startup-stuck",
    "prefix",
    "zero-prefix",
    "utf8",
    "json",
    "truncated",
    "disconnect",
    "duplicate",
    "split-joined",
    "sdk-overflow",
    "unsolicited-data",
    "late-cancelled",
)
_MODES = {f"{number:064x}": mode for number, mode in enumerate(_MODE_NAMES, 1)}


def identity_for(mode: str) -> WorkerIdentity:
    digest = next(digest for digest, name in _MODES.items() if name == mode)
    return WorkerIdentity(
        IDENTITY.sdk_major, IDENTITY.build, IDENTITY.generation, digest, IDENTITY.manifest_digest
    )


def _helper_command(mode: str) -> list[str]:
    return [sys.executable, "-I", "-B", "-c", _RUN_HELPER, str(ROOT), mode]


async def _stopped_worker_owner() -> None:
    from app.services.operations import plugin_process

    plugin_process._BOOTSTRAP = BOOTSTRAP
    worker = await PluginProcess.start(identity_for("worker"))

    async def ready(_scope: RequestScope) -> Response:
        print(worker.pid, flush=True)
        return ok()

    # The outer launcher also sends SIGSTOP before killing this parent. The child's
    # own SIGSTOP is only a fallback if the outer launcher fails.
    await worker.request(
        Kind.CALL,
        call_payload("stop-self"),
        deadline=asyncio.get_running_loop().time() + 20,
        handler=ready,
    )


async def _adopt_worker() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER, test launcher only
        raise OSError(ctypes.get_errno(), "subreaper unavailable")
    owner = await asyncio.create_subprocess_exec(
        *_helper_command("owner"), stdout=asyncio.subprocess.PIPE
    )
    pid = None
    reaped = False
    try:
        async with asyncio.timeout(10):
            assert owner.stdout is not None
            pid = int(await owner.stdout.readline())
            os.kill(pid, signal.SIGSTOP)
            owner.kill()
            assert await owner.wait() == -signal.SIGKILL
            adopted_pid, status = await _wait_adopted(pid)
            reaped = True
    finally:
        if owner.returncode is None:
            owner.kill()
            await owner.wait()
        if pid is not None and not reaped:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await asyncio.to_thread(os.waitpid, pid, 0)
    assert adopted_pid == pid
    print(os.waitstatus_to_exitcode(status))
    try:
        await asyncio.to_thread(os.waitpid, pid, os.WNOHANG)
    except ChildProcessError:
        print("reaped")


def _poll_adopted(pid: int) -> tuple[int, int]:
    return os.waitpid(pid, os.WNOHANG)


async def _wait_adopted(pid: int) -> tuple[int, int]:
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()
    loop.add_signal_handler(signal.SIGCHLD, changed.set)
    try:
        while True:
            child, status = _poll_adopted(pid)
            if child:
                return child, status
            await changed.wait()
            changed.clear()
    finally:
        loop.remove_signal_handler(signal.SIGCHLD)


def parent_death_helper(mode: str = "launcher") -> None:
    asyncio.run(_adopt_worker() if mode == "launcher" else _stopped_worker_owner())


async def probe_parent_death() -> tuple[int, bytes]:
    launcher = await asyncio.create_subprocess_exec(
        *_helper_command("launcher"), stdout=asyncio.subprocess.PIPE
    )
    try:
        async with asyncio.timeout(15):
            output, _ = await launcher.communicate()
    finally:
        if launcher.returncode is None:
            launcher.kill()
            await launcher.wait()
    return launcher.returncode, output


async def recursive_probe(scope: RequestScope) -> Response:
    with_capacity_failure = scope.request(Kind.CALL, call_payload("echo"), deadline=scope.deadline)
    try:
        await with_capacity_failure
    except WorkerCapacity as error:
        return ok(error.code.value)
    raise AssertionError("recursive call was allowed")
