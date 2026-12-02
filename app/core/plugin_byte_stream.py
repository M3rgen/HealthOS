"""One-credit byte streams over the worker channel."""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import cast

from app.core.plugin_sdk_schema import LIVE_BYTE_STREAM_FIELDS, LIVE_BYTE_STREAM_OPTIONAL_FIELDS
from app.core.plugin_sdk_transfer import Pull, Transfers
from app.core.plugin_wire import Frame, Json, Kind, Payload, ReplyCode, is_integer
from app.core.plugin_wire_values import MAX_CHUNK, WireError, decode_bytes, encode_bytes

DOWNLOAD_LIMIT = 128 * 1024 * 1024
BODY_LIMIT = 256 * 1024 * 1024
IMPORT_LIMIT = (1 << 53) - 1
OPEN_STREAM_LIMIT = 4


class StreamFailure(RuntimeError):
    def __init__(self, code: ReplyCode):
        self.code = code
        super().__init__(code.value)


class ByteStreamProtocolError(WireError):
    """The peer broke a live stream's descriptor or byte accounting."""


class ByteSourceFailure(StreamFailure):
    """An exception raised by the owner-supplied iterator or its closer."""

    def __init__(self) -> None:
        super().__init__(ReplyCode.INVALID_STREAM)


class StreamBudget:
    def __init__(self) -> None:
        self.open_count = 0

    def acquire(self) -> bool:
        if self.open_count >= OPEN_STREAM_LIMIT:
            return False
        self.open_count += 1
        return True

    def release(self) -> None:
        self.open_count -= 1


class RootTransfers(Transfers):
    """Charge finite producers to the same root allowance as live ones."""

    def __init__(self, budget: StreamBudget) -> None:
        super().__init__()
        self.budget = budget

    def open(self, data: bytes, *, encoding: str = "json") -> Payload:
        if not self.budget.acquire():
            raise WireError()
        try:
            return super().open(data, encoding=encoding)
        except WireError:
            self.budget.release()
            raise

    def serve(self, frame: Frame) -> tuple[Kind, Payload]:
        kind, payload = super().serve(frame)
        if kind is Kind.END or frame.kind is Kind.CLOSE:
            self.budget.release()
        return kind, payload

    def discard(self, ident: int) -> None:
        if ident in self.pending:
            self.budget.release()
        super().discard(ident)

    def close(self) -> None:
        for ident in tuple(self.pending):
            self.discard(ident)


async def close_bytes(source: object) -> None:
    try:
        close = getattr(source, "aclose", None)
        if callable(close):
            await cast(Callable[[], Awaitable[None]], close)()
    except (MemoryError, WireError, StreamFailure):
        raise
    except Exception as exc:
        raise ByteSourceFailure() from exc


class ByteSource:
    """Pull a single chunk, splitting a large producer block without prefetching."""

    def __init__(
        self,
        ident: int,
        source: AsyncIterator[bytes],
        limit: int,
        *,
        length: int | None = None,
        download: bool = False,
    ):
        self.ident, self.source, self.limit = ident, source, limit
        self.length, self.download = length, download
        self.iterator: AsyncIterator[bytes] | None = None
        self.offset = 0
        self.closed = False
        self.finished = False
        self.failed = False
        self.fragment = memoryview(b"")

    def descriptor(self) -> Payload:
        result: Payload = {"stream": self.ident, "encoding": "bytes", "limit": self.limit}
        if self.length is not None:
            result["length"] = self.length
        return result

    async def serve(self, kind: Kind, payload: Payload) -> tuple[Kind, Payload]:
        if self.finished or payload["stream"] != self.ident:
            raise WireError()
        if kind is Kind.CLOSE:
            self.finished = True
            await self.close()
            return Kind.OK, {"value": None}
        if self.failed or self.closed or kind is not Kind.NEXT or payload["offset"] != self.offset:
            raise WireError()
        try:
            return await self._next()
        except StreamFailure:
            self.failed = True
            raise

    async def _read(self) -> bytes:
        try:
            if self.iterator is None:
                self.iterator = aiter(self.source) if self.download else self.source
            return await anext(self.iterator)
        except (StopAsyncIteration, MemoryError, WireError, StreamFailure):
            raise
        except Exception as exc:
            raise ByteSourceFailure() from exc

    async def _next(self) -> tuple[Kind, Payload]:
        while not self.fragment:
            try:
                chunk = await self._read()
            except StopAsyncIteration:
                await self.close()
                self.finished = True
                return Kind.END, {"total": self.offset}
            valid = (
                isinstance(chunk, bytes) and bool(chunk) if self.download else type(chunk) is bytes
            )
            if not valid:
                raise StreamFailure(ReplyCode.INVALID_STREAM)
            if len(chunk) > self.limit - self.offset:
                raise StreamFailure(ReplyCode.STREAM_LIMIT)
            self.fragment = memoryview(chunk)
        start = self.offset
        data = bytes(self.fragment[:MAX_CHUNK])
        self.fragment = self.fragment[MAX_CHUNK:]
        self.offset += len(data)
        return Kind.DATA, {"offset": start, **encode_bytes(data)}

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.fragment = memoryview(b"")
            await close_bytes(self.source)


class ByteReader:
    def __init__(self, descriptor: Json, limit: int, pull: Pull):
        if (
            not isinstance(descriptor, dict)
            or descriptor.keys() - set(LIVE_BYTE_STREAM_OPTIONAL_FIELDS)
            != set(LIVE_BYTE_STREAM_FIELDS)
            or descriptor["encoding"] != "bytes"
            or not is_integer(descriptor["stream"], 1)
            or not is_integer(descriptor["limit"], 0, limit)
        ):
            raise ByteStreamProtocolError()
        self.ident = cast(int, descriptor["stream"])
        self.limit = cast(int, descriptor["limit"])
        if "length" in descriptor and not is_integer(descriptor["length"], 0, self.limit):
            raise ByteStreamProtocolError()
        self.length = cast(int | None, descriptor.get("length"))
        self.pull = pull
        self.offset = 0
        self.closed = False

    def __aiter__(self) -> "ByteReader":
        return self

    async def __anext__(self) -> bytes:
        if self.closed:
            raise StopAsyncIteration
        reply = await self.pull(Kind.NEXT, {"stream": self.ident, "offset": self.offset})
        if reply.kind is Kind.END and reply.payload["total"] == self.offset:
            if self.length is not None and self.offset != self.length:
                raise ByteStreamProtocolError()
            self.closed = True
            raise StopAsyncIteration
        if reply.kind is Kind.ERR:
            raise StreamFailure(ReplyCode(reply.payload["code"]))
        if reply.kind is not Kind.DATA or reply.payload["offset"] != self.offset:
            raise ByteStreamProtocolError()
        chunk = decode_bytes({key: reply.payload[key] for key in ("base64", "raw_len")})
        limit = self.limit if self.length is None else self.length
        if not chunk or len(chunk) > limit - self.offset:
            raise ByteStreamProtocolError()
        self.offset += len(chunk)
        return chunk

    async def aclose(self) -> None:
        if self.closed:
            return
        reply = await self.pull(Kind.CLOSE, {"stream": self.ident})
        if reply.kind is Kind.ERR:
            self.closed = True
            raise StreamFailure(ReplyCode(reply.payload["code"]))
        if reply.kind is not Kind.OK:
            raise ByteStreamProtocolError()
        self.closed = True
