"""An in-process host peer for driving worker-side SDK code without a worker process.

The peer decodes SDK requests with the host codecs (`request_in`) and encodes its answers with
`result_out`, so worker code sees the same wire values a real host would send. Transfers in both
directions go through the worker's nested handler, as they do over a real channel.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from itertools import count
from typing import Any

from app.core.plugin_byte_stream import ByteSource, StreamBudget
from app.core.plugin_sdk_protocol import request_in, result_out, transfer_limit
from app.core.plugin_sdk_schema import Op
from app.core.plugin_sdk_transfer import (
    Transfers,
    encode_value,
    inline,
    is_transfer,
    pull_bytes,
    pull_value,
)
from app.core.plugin_wire import Frame, Json, Kind, Payload
from app.core.plugin_wire_values import decode_bytes

EPOCH = "0" * 32
FIRST_HOST_SOURCE = 1000


@dataclass(frozen=True)
class Fail:
    """Answer an SDK request with an ERR frame."""

    code: str
    family: str | None = None


@dataclass(frozen=True)
class Raw:
    """Answer an SDK request with an arbitrary frame."""

    kind: Kind
    payload: Payload


@dataclass
class Sent:
    op: Op
    handle: int | None
    args: dict[str, Any]
    raw: Payload
    handler: Callable | None = field(repr=False)
    host: FakeHost = field(repr=False)

    async def read_stream(self, descriptor: Payload | None = None) -> bytes:
        """Pull a live worker byte stream through the worker's nested handler."""
        return await self.host.read_worker_stream(self.handler, descriptor or self.raw["stream"])

    async def read_value(self, descriptor: Payload, limit: int = 1 << 30) -> Json:
        """Pull a finite worker transfer, such as a CALL result, as a JSON value."""

        async def pull(kind: Kind, data: Payload) -> Frame:
            assert self.handler is not None
            return await self.host.pull_worker(self.handler, kind, data)

        return await pull_value(descriptor, limit, pull)

    async def read_bytes(self, descriptor: Payload, limit: int = 1 << 30) -> bytes:
        """Pull a finite worker byte transfer, such as a large payload attachment."""

        async def pull(kind: Kind, data: Payload) -> Frame:
            assert self.handler is not None
            return await self.host.pull_worker(self.handler, kind, data)

        return await pull_bytes(descriptor, limit, pull)


class FakeChannel:
    def __init__(self) -> None:
        self.done: asyncio.Future = asyncio.get_running_loop().create_future()
        self.active = True
        self.budget = StreamBudget()

    def is_active(self, scope: object) -> bool:
        return self.active

    def stream_budget(self, scope: object) -> StreamBudget:
        return self.budget


class FakeScope:
    """The structural subset of RequestScope that worker code uses."""

    def __init__(
        self,
        host: FakeHost,
        frame: Frame,
        *,
        deadline: float,
        channel: FakeChannel | None,
        cancellation: Frame | None = None,
    ) -> None:
        self.host = host
        self.frame = frame
        self.deadline = deadline
        self.depth = 0
        self.channel = channel
        self.cancellation = cancellation
        self.task = None

    async def request(
        self, kind: Kind, payload: Payload, *, deadline: float, handler: Callable | None = None
    ) -> Frame:
        return await self.host.serve(kind, payload, handler)


class FakeHost:
    def __init__(self, responder: Callable[[Sent], Any] | None = None) -> None:
        self.responder = responder or (lambda request: None)
        self.sent: list[Sent] = []
        self.transfers = Transfers()
        self.sources: dict[int, ByteSource] = {}
        self.pulls: list[tuple[Kind, Payload]] = []
        self.channel = FakeChannel()
        self._ids = count(2, 2)
        self._sources = count(FIRST_HOST_SOURCE)

    @property
    def ops(self) -> list[Op]:
        return [item.op for item in self.sent]

    def frame(self, kind: Kind, payload: Payload, parent: int | None = None) -> Frame:
        return Frame(kind, next(self._ids), parent, EPOCH, payload)

    def scope(
        self,
        kind: Kind,
        payload: Payload,
        *,
        seconds: float = 30,
        channel: bool = True,
        cancellation: Frame | None = None,
    ) -> FakeScope:
        return FakeScope(
            self,
            self.frame(kind, payload),
            deadline=asyncio.get_running_loop().time() + seconds,
            channel=self.channel if channel else None,
            cancellation=cancellation,
        )

    def call_scope(
        self,
        interface: str,
        slot: str,
        args: Json,
        context: Json,
        *,
        callback: int = 1,
        seconds: float = 30,
    ) -> FakeScope:
        payload = dict(
            interface=interface,
            slot=slot,
            callback=callback,
            args=args,
            context=context,
            remaining_ms=1,
        )
        return self.scope(Kind.CALL, payload, seconds=seconds)

    def publish(self, value: Json) -> Payload:
        """Offer a JSON value as a host transfer the worker pulls."""
        return self.transfers.open(encode_value(value, 1 << 30))

    def publish_bytes(self, data: bytes) -> Payload:
        return self.transfers.open(data, encoding="bytes")

    def byte_source(self, chunks: AsyncIterator[bytes], limit: int, **options: Any) -> Payload:
        """Offer a live byte stream, as the host does for an import body."""
        ident = next(self._sources)
        source = ByteSource(ident, chunks, limit, **options)
        self.sources[ident] = source
        return source.descriptor()

    async def pull_worker(self, handler: Callable, kind: Kind, payload: Payload) -> Frame:
        nested = FakeScope(
            self,
            self.frame(kind, payload),
            deadline=asyncio.get_running_loop().time() + 30,
            channel=self.channel,
        )
        reply = await handler(nested)
        return Frame(reply.kind, nested.frame.id, None, EPOCH, reply.payload)

    async def read_worker_stream(self, handler: Callable | None, descriptor: Payload) -> bytes:
        assert handler is not None
        ident = descriptor["stream"]
        body = bytearray()
        while True:
            reply = await self.pull_worker(
                handler, Kind.NEXT, {"stream": ident, "offset": len(body)}
            )
            if reply.kind is Kind.END:
                return bytes(body)
            if reply.kind is not Kind.DATA:
                raise StreamRefused(reply)
            body.extend(decode_bytes({key: reply.payload[key] for key in ("base64", "raw_len")}))

    async def serve(self, kind: Kind, payload: Payload, handler: Callable | None) -> Frame:
        if kind is Kind.SDK:
            return await self._sdk(payload, handler)
        assert kind in (Kind.NEXT, Kind.CLOSE), kind
        self.pulls.append((kind, payload))
        ident = payload["stream"]
        if ident in self.sources:
            reply_kind, reply = await self.sources[ident].serve(kind, payload)
        else:
            reply_kind, reply = self.transfers.serve(self.frame(kind, payload))
        return self.frame(reply_kind, reply)

    async def _sdk(self, payload: Payload, handler: Callable | None) -> Frame:
        op = Op(payload["op"])
        raw = payload["args"]
        if is_transfer(raw):

            async def pull(kind: Kind, data: Payload) -> Frame:
                assert handler is not None
                return await self.pull_worker(handler, kind, data)

            raw = await pull_value(raw, transfer_limit(op, reply=False), pull)
        args = request_in(op, raw)
        request = Sent(op, payload.get("handle"), args, raw, handler, self)
        self.sent.append(request)
        answer = self.responder(request)
        if inspect.isawaitable(answer):
            answer = await answer
        if isinstance(answer, Raw):
            return self.frame(answer.kind, answer.payload)
        if isinstance(answer, Fail):
            body: Payload = {"code": answer.code}
            if answer.family is not None:
                body["family"] = answer.family
            return self.frame(Kind.ERR, body)
        value = result_out(op, answer, args)
        if not inline(Kind.OK, {"value": value}):
            value = self.publish(value)
        return self.frame(Kind.OK, {"value": value})


class StreamRefused(AssertionError):
    def __init__(self, frame: Frame) -> None:
        super().__init__(frame.payload)
        self.frame = frame
