"""Multiplex requests over an already negotiated worker socket."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from socket import socket
from typing import cast

from app.core import plugin_dispatch_errors
from app.core.plugin_byte_stream import OPEN_STREAM_LIMIT, StreamBudget
from app.core.plugin_dispatch_errors import WorkerCapacity
from app.core.plugin_sdk_schema import Op
from app.core.plugin_wire import (
    HOST_REQUESTS,
    INNER_CALL_DEPTH,
    MAX_ID,
    NESTED_PARENTS,
    QUEUE_SIZE,
    ROOT_CALL_LIMIT,
    TERMINALS,
    WORKER_REQUESTS,
    CancelReason,
    Frame,
    Kind,
    Payload,
    ReplyCode,
    WorkerCode,
    encode_frame,
    read_frame,
)
from app.core.plugin_wire_values import WireError

CANCEL_GRACE = 0.250
WorkerUnavailable = plugin_dispatch_errors.WorkerUnavailable
OutcomeUnknown = plugin_dispatch_errors.OutcomeUnknown

_RECENT_LIMIT = 64
_RECENT_SECONDS = 1.0
_SDK_BURST = 32
_SDK_PER_SECOND = 256

type Handler = Callable[[RequestScope], Awaitable[Response]]


@dataclass(frozen=True, slots=True)
class Response:
    kind: Kind
    payload: Payload = field(repr=False)


class ChannelClosed(RuntimeError):
    """The process owner supplies the final diagnosis after reap."""


@dataclass(slots=True)
class _Pending:
    frame: Frame
    deadline: float
    depth: int
    sdk_credit: float = _SDK_BURST
    sdk_updated: float = 0.0
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    inbox: deque[RequestScope] = field(default_factory=deque)
    terminal: Frame | None = None
    call: _Pending | None = None


@dataclass(slots=True, eq=False)
class RequestScope:
    """A validated inbound request. Nested requests borrow its lifetime."""

    frame: Frame
    deadline: float
    depth: int
    channel: Channel = field(repr=False)
    task: asyncio.Task | None = field(default=None, repr=False)
    cancellation: Frame | None = field(default=None, repr=False)

    async def request(
        self, kind: Kind, payload: Payload, *, deadline: float, handler: Handler | None = None
    ) -> Frame:
        if self.cancellation is not None or not self.channel.is_active(self):
            raise ChannelClosed()
        return await self.channel.request(
            kind, payload, deadline=min(deadline, self.deadline), parent=self, handler=handler
        )


class _Outbox:
    """Limit frames still queued or being written, including a blocked send."""

    def __init__(self) -> None:
        self.control: deque[bytes] = deque()
        self.data: deque[bytes] = deque()
        self.ready = asyncio.Event()

    def put(self, frame: Frame) -> None:
        queue = self.data if frame.kind == Kind.DATA else self.control
        if len(queue) == QUEUE_SIZE:
            raise WorkerCapacity()
        queue.append(encode_frame(frame))
        self.ready.set()

    async def write(self, sock: socket) -> None:
        loop = asyncio.get_running_loop()
        while True:
            await self.ready.wait()
            queue = self.control or self.data
            await loop.sock_sendall(sock, queue[0])
            queue.popleft()
            if not (self.control or self.data):
                self.ready.clear()
            await asyncio.sleep(0)


class Channel:
    """One reader and one writer. The request's caller runs its own nested handlers."""

    def __init__(self, sock: socket, epoch: str, *, host: bool) -> None:
        self._sock = sock
        self.epoch = epoch
        self._host = host
        self._outgoing = HOST_REQUESTS if host else WORKER_REQUESTS
        self._incoming = WORKER_REQUESTS if host else HOST_REQUESTS
        self._next = 3 if host else 2  # HELLO used id 1
        self._last_remote = 0 if host else 1
        self._outbox = _Outbox()
        self._pending: dict[int, _Pending] = {}
        self._stream_budgets: dict[int, StreamBudget] = {}
        self._owners: set[asyncio.Task] = set()
        self._idle = asyncio.Event()
        self._idle.set()
        self._inbound: dict[int, RequestScope] = {}
        self._cancelled: dict[int, tuple[float, Frame]] = {}
        self._completed: dict[int, tuple[float, Frame]] = {}
        self._roots: asyncio.Queue[RequestScope] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._loop = asyncio.get_running_loop()
        self.done: asyncio.Future[WorkerCode | None] = self._loop.create_future()
        self._io = (self._loop.create_task(self._read()), self._loop.create_task(self._write()))

    def finish(self, code: WorkerCode | None) -> None:
        if not self.done.done():
            self.done.set_result(code)
            for pending in self._pending.values():
                pending.ready.set()
            if self._host:
                current = asyncio.current_task()
                for task in {scope.task for scope in self._inbound.values()} - {current, None}:
                    if task is not None:
                        task.cancel(self)

    async def close(self) -> None:
        self.finish(None)
        for task in self._io:
            task.cancel()
        await asyncio.gather(*self._io, return_exceptions=True)
        self._sock.close()

    async def _write(self) -> None:
        try:
            await self._outbox.write(self._sock)
        except OSError:
            self.finish(None)
        except MemoryError:
            self.finish(WorkerCode.LIMIT)

    async def _read(self) -> None:
        try:
            while not self.done.done():
                self._receive(await read_frame(self._sock))
                await asyncio.sleep(0)
        except (EOFError, OSError):
            self.finish(None)
        except (WireError, WorkerCapacity):
            self.finish(WorkerCode.PROTOCOL)
        except MemoryError:
            self.finish(WorkerCode.LIMIT)

    def _send(self, frame: Frame) -> None:
        if self.done.done():
            raise ChannelClosed()
        self._outbox.put(frame)

    def _new_frame(self, kind: Kind, payload: Payload, parent: int | None) -> Frame:
        if self._next > MAX_ID:
            self.finish(WorkerCode.PROTOCOL)
            raise ChannelClosed()
        frame = Frame(kind, self._next, parent, self.epoch, payload)
        self._next += 2
        return frame

    def _remember(self, recent: dict[int, tuple[float, Frame]], frame: Frame) -> None:
        if len(recent) == _RECENT_LIMIT:
            del recent[next(iter(recent))]
        recent[frame.id] = (self._loop.time() + _RECENT_SECONDS, replace(frame, payload={}))

    def _recent(self, recent: dict[int, tuple[float, Frame]], ident: int) -> Frame | None:
        entry = recent.get(ident)
        return entry[1] if entry is not None and entry[0] >= self._loop.time() else None

    def _receive(self, frame: Frame) -> None:
        if frame.epoch != self.epoch:
            raise WireError()
        if frame.kind in self._incoming:
            self._receive_request(frame)
        else:
            self._receive_terminal(frame)

    def _receive_terminal(self, frame: Frame) -> None:
        pending = self._pending.get(frame.id)
        original = pending.frame if pending else self._recent(self._cancelled, frame.id)
        if (
            original is None
            or frame.parent != original.parent
            or frame.kind not in TERMINALS[original.kind]
        ):
            raise WireError()
        if pending is None:
            del self._cancelled[frame.id]  # the one terminal allowed after cancellation
            return
        if pending.terminal is not None or any(
            scope.frame.parent == frame.id and scope.cancellation is None
            for scope in self._inbound.values()
        ):
            raise WireError()
        if frame.kind in (Kind.DATA, Kind.END):
            field = "offset" if frame.kind == Kind.DATA else "total"
            if frame.payload[field] != original.payload["offset"]:
                raise WireError()
        pending.terminal = frame
        pending.ready.set()

    def _receive_request(self, frame: Frame) -> None:
        if frame.id <= self._last_remote or frame.id % 2 == self._next % 2:
            raise WireError()
        self._last_remote = frame.id
        if frame.kind == Kind.CANCEL:
            self._receive_cancel(frame)
        elif frame.parent is None:
            if self._host or frame.kind not in (Kind.CALL, Kind.LOAD, Kind.START, Kind.STOP):
                raise WireError()
            if (
                sum(scope.frame.parent is None for scope in self._inbound.values())
                >= ROOT_CALL_LIMIT
            ):
                raise WireError()
            scope = self._incoming_scope(frame, float("inf"), 0)
            if self._roots.full():
                raise WireError()
            self._roots.put_nowait(scope)
        else:
            self._queue_nested(frame)

    def _queue_nested(self, frame: Frame) -> None:
        ident = cast(int, frame.parent)
        pending = self._pending.get(ident)
        if pending is None and self._recent(self._cancelled, ident) is not None:
            return
        if (
            pending is None
            or pending.terminal is not None
            or pending.frame.kind not in NESTED_PARENTS.get(frame.kind, ())
            or len(pending.inbox) >= QUEUE_SIZE
            or sum(scope.frame.kind == frame.kind for scope in self._inbound.values()) >= QUEUE_SIZE
        ):
            raise WireError()
        depth = pending.depth + int(frame.kind == Kind.CALL)
        if depth > INNER_CALL_DEPTH:
            raise WireError()
        if frame.kind == Kind.SDK:
            self._consume_sdk_credit(self._sdk_credit_owner(pending))
        if frame.kind == Kind.NEXT and not self._stream_credit(frame, self._inbound_frames()):
            raise WireError()
        if frame.kind == Kind.CALL and self._recursive_call(frame):
            raise WireError()
        pending.inbox.append(self._incoming_scope(frame, pending.deadline, depth))
        pending.ready.set()

    def _sdk_credit_owner(self, pending: _Pending) -> _Pending:
        while pending.frame.kind not in (Kind.CALL, Kind.START):
            parent = self._inbound.get(pending.frame.parent or 0)
            if parent is None or parent.frame.parent is None:
                raise WireError()
            ancestor = self._pending.get(parent.frame.parent)
            if ancestor is None:
                raise WireError()
            pending = ancestor
        return pending

    def _consume_sdk_credit(self, pending: _Pending) -> None:
        now = self._loop.time()
        pending.sdk_credit = min(
            _SDK_BURST, pending.sdk_credit + (now - pending.sdk_updated) * _SDK_PER_SECOND
        )
        if pending.sdk_credit < 1:
            raise WireError()
        pending.sdk_credit -= 1
        pending.sdk_updated = now

    def _incoming_scope(self, frame: Frame, deadline: float, depth: int) -> RequestScope:
        if frame.kind == Kind.CALL:
            deadline = min(
                deadline, self._loop.time() + cast(int, frame.payload["remaining_ms"]) / 1000
            )
        scope = RequestScope(frame, deadline, depth, self)
        self._inbound[frame.id] = scope
        return scope

    def _receive_cancel(self, frame: Frame) -> None:
        target = cast(int, frame.payload["target"])
        scope = self._inbound.get(target)
        original = scope.frame if scope else self._recent(self._completed, target)
        if original is None or self._cancel_parent(original) != frame.parent:
            raise WireError()
        if scope is None:
            del self._completed[target]
            self._send(frame.reply(Kind.CANCELLED, {}))
        elif scope.cancellation is not None:
            raise WireError()
        else:
            scope.cancellation = frame
            if scope.task is not None:
                scope.task.cancel(scope)
            else:
                self._ack_cancel(scope)

    @staticmethod
    def _cancel_parent(original: Frame) -> int | None:
        if original.kind in (Kind.NEXT, Kind.CLOSE):
            return original.parent
        return original.id

    def is_active(self, scope: RequestScope) -> bool:
        return self._inbound.get(scope.frame.id) is scope

    def _ack_cancel(self, scope: RequestScope) -> None:
        frame = scope.cancellation
        if frame is not None and not self.done.done():
            try:
                self._send(frame.reply(Kind.CANCELLED, {}))
            except WorkerCapacity:
                self.finish(WorkerCode.PROTOCOL)
        self._inbound.pop(scope.frame.id, None)

    async def serve_roots(self, handler: Handler) -> None:
        async with asyncio.TaskGroup() as group:
            while True:
                scope = await self._roots.get()
                if self.is_active(scope):
                    group.create_task(self._serve(scope, handler))

    async def _serve(self, scope: RequestScope, handler: Handler | None) -> None:
        if not self.is_active(scope):
            return
        scope.task = asyncio.current_task()
        try:
            response = (
                await handler(scope)
                if handler
                else Response(Kind.ERR, {"code": ReplyCode.CALLBACK_FAILED.value})
            )
            if scope.cancellation is not None:
                self._ack_cancel(scope)
            else:
                if response.kind not in TERMINALS[scope.frame.kind]:
                    raise WireError()
                self._send(scope.frame.reply(response.kind, response.payload))
                self._remember(self._completed, scope.frame)
        except asyncio.CancelledError as error:
            if error.args != (scope,):
                raise
            if scope.task is not None:
                scope.task.uncancel()
            self._ack_cancel(scope)
        except ChannelClosed:
            if not self.done.done():
                raise
        except (WireError, WorkerCapacity):
            self.finish(WorkerCode.PROTOCOL)
        except MemoryError:
            self.finish(WorkerCode.LIMIT)
        finally:
            self._inbound.pop(scope.frame.id, None)
            if scope.frame.parent is None:
                self._stream_budgets.pop(scope.frame.id, None)
            scope.task = None

    async def _wait(self, pending: _Pending, handler: Handler | None) -> Frame:
        while True:
            if self.done.done() and self.done.result() is not None:
                raise ChannelClosed()
            if pending.terminal is not None:
                return pending.terminal
            if self.done.done():
                raise ChannelClosed()
            if pending.inbox:
                await self._serve(pending.inbox.popleft(), handler)
                continue
            call = pending.call
            if call is not None and call.inbox:
                await self._serve(call.inbox.popleft(), handler)
                continue
            pending.ready.clear()
            await pending.ready.wait()

    def _download_call(self, kind: Kind, parent: RequestScope | None) -> _Pending | None:
        if not self._host or kind not in (Kind.NEXT, Kind.CLOSE) or parent is None:
            return None
        frame = parent.frame
        if frame.kind is not Kind.SDK or frame.payload["op"] not in (Op.DOWNLOAD, Op.EXPORT):
            return None
        return self._sdk_credit_owner(self._pending[cast(int, frame.parent)])

    async def quiesce(self) -> None:
        await self._idle.wait()

    def _remove(self, ident: int) -> None:
        self._pending.pop(ident, None)
        if not self._pending:
            self._idle.set()

    def _inbound_frames(self) -> Iterator[Frame]:
        return (scope.frame for scope in self._inbound.values())

    def _stream_parent(self, ident: int | None) -> int | None:
        while ident is not None:
            pending = self._pending.get(ident)
            inbound = self._inbound.get(ident)
            frame = pending.frame if pending is not None else inbound.frame if inbound else None
            if frame is None or frame.kind in (Kind.CALL, Kind.LOAD, Kind.START):
                return ident
            ident = frame.parent
        return None

    def stream_budget(self, scope: RequestScope) -> StreamBudget:
        frame = scope.frame
        while frame.parent is not None:
            pending = self._pending.get(frame.parent)
            incoming = self._inbound.get(frame.parent)
            if pending is not None:
                frame = pending.frame
            elif incoming is not None:
                frame = incoming.frame
            else:
                raise WireError()
        return self._stream_budgets.setdefault(frame.id, StreamBudget())

    def _stream_credit(self, frame: Frame, requests: Iterable[Frame]) -> bool:
        parent = self._stream_parent(frame.parent)
        streams = {
            cast(int, other.payload["stream"])
            for other in requests
            if other.kind == Kind.NEXT and self._stream_parent(other.parent) == parent
        }
        return frame.payload["stream"] not in streams and len(streams) < OPEN_STREAM_LIMIT

    def _recursive_call(self, frame: Frame) -> bool:
        ident = frame.parent
        while ident is not None:
            pending, scope = self._pending.get(ident), self._inbound.get(ident)
            ancestor = pending.frame if pending else scope.frame if scope else None
            if ancestor is None:
                break
            if ancestor.kind == Kind.CALL and all(
                ancestor.payload[key] == frame.payload[key] for key in ("interface", "callback")
            ):
                return True
            ident = ancestor.parent
        return False

    def _begin(
        self, kind: Kind, payload: Payload, deadline: float, parent: RequestScope | None
    ) -> _Pending:
        if self.done.done():
            raise ChannelClosed()
        depth = 0 if parent is None else parent.depth + int(kind == Kind.CALL)
        if depth > INNER_CALL_DEPTH:
            raise WorkerCapacity()
        if (
            parent is None
            and sum(entry.frame.parent is None for entry in self._pending.values())
            >= ROOT_CALL_LIMIT
        ):
            raise WorkerCapacity()
        if len(self._pending) >= 4 * QUEUE_SIZE:
            raise WorkerCapacity()
        frame = self._new_frame(kind, payload, parent.frame.id if parent else None)
        if kind == Kind.CALL and self._recursive_call(frame):
            raise WorkerCapacity(ReplyCode.RECURSIVE_CALL)
        if kind == Kind.NEXT and not self._stream_credit(
            frame, (entry.frame for entry in self._pending.values())
        ):
            raise WorkerCapacity()
        self._send(frame)
        pending = _Pending(frame, deadline, depth)
        if (call := self._download_call(kind, parent)) is not None:
            # Both inboxes are pumped by the same CALL owner, including its database guard.
            pending.call = call
            pending.ready = call.ready
        self._pending[frame.id] = pending
        self._idle.clear()
        return pending

    async def request(
        self,
        kind: Kind,
        payload: Payload,
        *,
        deadline: float,
        parent: RequestScope | None = None,
        handler: Handler | None = None,
    ) -> Frame:
        if kind not in self._outgoing or kind == Kind.CANCEL:
            raise WireError()
        if parent is None and (not self._host or kind in NESTED_PARENTS and kind != Kind.CALL):
            raise WireError()
        if parent is not None and parent.frame.kind not in NESTED_PARENTS.get(kind, ()):
            raise WireError()
        remaining = deadline - self._loop.time()
        if remaining <= 0:
            self.finish(WorkerCode.TIMEOUT)
            raise ChannelClosed()
        if kind == Kind.CALL:
            payload = {
                **payload,
                "remaining_ms": max(1, int(min(remaining, MAX_ID // 1000) * 1000)),
            }
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("worker requests require an owning task")
        pending = self._begin(kind, payload, deadline, parent)
        timer = (
            self._loop.call_at(deadline, self.finish, WorkerCode.TIMEOUT) if self._host else None
        )
        outermost = task not in self._owners
        if outermost:
            self._owners.add(task)
        try:
            reply = await self._wait(pending, handler)
            if self._host and self._loop.time() >= deadline:
                self.finish(WorkerCode.TIMEOUT)
                raise ChannelClosed()
            return reply
        except asyncio.CancelledError as error:
            if error.args == (self,):
                task.uncancel()
                raise ChannelClosed() from None
            if not self.done.done():
                if not outermost or (error.args and isinstance(error.args[0], RequestScope)):
                    self._retire_cancelled(pending)
                else:
                    reason = (
                        CancelReason.SHUTDOWN
                        if error.args == (CancelReason.SHUTDOWN,)
                        else CancelReason.CLIENT
                    )
                    await self._cancel(pending, reason)
            raise
        finally:
            if timer is not None:
                timer.cancel()
            if outermost:
                self._owners.remove(task)
            if (
                not self.done.done()
                and pending.terminal is None
                and pending.frame.id in self._pending
            ):
                self.finish(WorkerCode.PROTOCOL)
            self._remove(pending.frame.id)

    def _retire_cancelled(self, pending: _Pending) -> None:
        for scope in pending.inbox:
            self._inbound.pop(scope.frame.id, None)
        self._remove(pending.frame.id)
        if pending.terminal is None:
            self._remember(self._cancelled, pending.frame)

    async def _cancel(self, pending: _Pending, reason: CancelReason) -> None:
        if pending.terminal is not None:
            return
        original = pending.frame
        self._retire_cancelled(pending)
        payload = {"target": original.id, "reason": reason.value}
        try:
            frame = self._new_frame(Kind.CANCEL, payload, self._cancel_parent(original))
            self._send(frame)
            cancellation = _Pending(frame, pending.deadline, pending.depth)
            self._pending[frame.id] = cancellation
            self._idle.clear()
            try:
                async with asyncio.timeout(CANCEL_GRACE):
                    await self._wait(cancellation, None)
            finally:
                self._remove(frame.id)
        except (TimeoutError, asyncio.CancelledError, WorkerCapacity):
            self.finish(WorkerCode.TIMEOUT)
            await asyncio.shield(self.done)
        except ChannelClosed:
            pass
