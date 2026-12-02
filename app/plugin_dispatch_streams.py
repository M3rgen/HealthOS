"""Host-owned exchange of callback values and backpressured byte streams."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from app.core.plugin_byte_stream import (
    DOWNLOAD_LIMIT,
    IMPORT_LIMIT,
    ByteReader,
    ByteSource,
    ByteSourceFailure,
    RootTransfers,
    StreamBudget,
    StreamFailure,
)
from app.core.plugin_callback_values import CALL_VALUE_LIMIT
from app.core.plugin_sdk import Download
from app.core.plugin_sdk_protocol import Op, SdkError
from app.core.plugin_sdk_transfer import Pull, pull_value
from app.core.plugin_wire import MAX_ID, Json, Kind, ReplyCode
from app.core.plugin_wire_values import WireError
from app.services.operations.plugin_export import FILENAME, MEDIA
from app.services.operations.plugin_process_watch import Response


@dataclass(frozen=True)
class DownloadRequest:
    reader: ByteReader
    media_type: str
    filename: str


class CallbackExchange:
    """State shared by one CALL, its declared input and its result."""

    def __init__(
        self,
        interface: str,
        *,
        chunks: AsyncIterator[bytes] | None = None,
        input_limit: int = IMPORT_LIMIT,
        output: DownloadOutput | None = None,
    ) -> None:
        self.interface = interface
        if chunks is not None and not 0 <= input_limit <= IMPORT_LIMIT:
            raise ValueError("invalid import input limit")
        self.incoming = ByteSource(MAX_ID, chunks, input_limit) if chunks is not None else None
        self.opened_input = False
        self.budget = StreamBudget()
        self.input_credit = False
        self.input_error: BaseException | None = None
        self.output = output
        self.result: Json | Download = None
        self.result_ready = False

    def transfers(self, parent: CallbackExchange | None) -> RootTransfers:
        if parent is not None:
            self.budget = parent.budget
        if self.opened_input:
            self._reserve_input()
        return RootTransfers(self.budget)

    def _reserve_input(self) -> None:
        if not self.budget.acquire():
            raise SdkError("runtime_capacity")
        self.input_credit = True

    def _release_input(self) -> None:
        if self.input_credit:
            self.input_credit = False
            self.budget.release()

    def replay_page(self) -> dict[str, Json]:
        if self.interface != "normalizers" or self.incoming is None:
            raise WireError()
        self.opened_input = True
        return {**self.incoming.descriptor(), "encoding": "records"}

    async def input(self, kind: Kind, payload: dict[str, Json]) -> Response:
        if self.incoming is None or not self.opened_input:
            raise WireError()
        try:
            return Response(*await self.incoming.serve(kind, payload))
        except ByteSourceFailure as exc:
            if self.input_error is None:
                self.input_error = exc.__cause__
            return Response(Kind.ERR, {"code": ReplyCode.IMPORT_BODY_FAILED.value})
        except StreamFailure as exc:
            return Response(Kind.ERR, {"code": exc.code.value})
        finally:
            if self.incoming.finished:
                self._release_input()

    async def close(self) -> None:
        if self.incoming is not None:
            try:
                await self.incoming.close()
            except ByteSourceFailure as exc:
                if self.input_error is None and exc.__cause__ is not None:
                    raise exc.__cause__ from None
            finally:
                self._release_input()

    async def handle(self, op: Op, args: dict[str, Any], pull: Pull) -> Any:
        match op:
            case Op.IMPORT_BODY:
                if self.incoming is None or self.interface != "imports" or self.opened_input:
                    raise SdkError("sdk_unavailable")
                self._reserve_input()
                self.opened_input = True
                return self.incoming.descriptor()
            case Op.CALL_RESULT:
                if self.result_ready or self.interface not in (
                    "readers",
                    "routes",
                    "umay",
                    "sources",
                    "metrics",
                ):
                    raise SdkError("sdk_unavailable")
                self.result = await pull_value(args["transfer"], CALL_VALUE_LIMIT, pull)
            case Op.DOWNLOAD | Op.EXPORT:
                expected = "routes" if op is Op.DOWNLOAD else "exporters"
                if self.result_ready or self.interface != expected or self.output is None:
                    raise SdkError("sdk_unavailable")
                if not MEDIA.fullmatch(args["media_type"]) or not FILENAME.fullmatch(
                    args["filename"]
                ):
                    raise SdkError("invalid_download")
                self.result = await self.output.serve(
                    DownloadRequest(
                        ByteReader(args["stream"], DOWNLOAD_LIMIT, pull),
                        args["media_type"],
                        args["filename"],
                    )
                )
            case _:
                raise SdkError("sdk_unavailable")
        self.result_ready = True

    def value(self, terminal: Json) -> Json | Download:
        if self.input_error is not None:
            raise self.input_error
        if not self.result_ready:
            return terminal
        if terminal is not None:
            raise WireError()
        return self.result


class DownloadOutput:
    """Bridge ASGI's demand to the task that owns the SDK request."""

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self.opened: asyncio.Future[Download] = loop.create_future()
        self.ready = asyncio.Event()
        self.demand: asyncio.Future[bytes | None] | None = None
        self.end = False
        self.length: int | None = None
        self.owner: asyncio.Task | None = None

    async def serve(self, request: DownloadRequest) -> Download:
        reader = request.reader
        self.length = reader.length
        item = Download(self, request.media_type, request.filename)
        self.opened.set_result(item)
        try:
            await self._serve_chunks(reader)
        except StreamFailure:
            await reader.aclose()
            raise
        finally:
            if not self.end and not reader.closed:
                # Cancellation fences the whole CALL. No next request can reuse this producer.
                self.end = True
        return item

    async def _serve_chunks(self, reader: ByteReader) -> None:
        while True:
            await self.ready.wait()
            self.ready.clear()
            if self.end:
                await reader.aclose()
                return
            demand = self.demand
            if demand is None:
                raise RuntimeError("missing download demand")
            try:
                result = await anext(reader)
            except StopAsyncIteration:
                self.end = True
                if not demand.cancelled():
                    demand.set_result(None)
                return
            if not demand.cancelled():
                demand.set_result(result)

    def __aiter__(self) -> DownloadOutput:
        return self

    async def __anext__(self) -> bytes:
        owner = self.owner
        if owner is None:
            raise RuntimeError("missing download owner")
        if self.end or owner.done():
            await asyncio.shield(owner)
            raise StopAsyncIteration
        if self.demand is not None:
            raise RuntimeError("concurrent download read")
        demand: asyncio.Future[bytes | None] = asyncio.get_running_loop().create_future()
        self.demand = demand
        self.ready.set()
        try:
            await asyncio.wait((demand, owner), return_when=asyncio.FIRST_COMPLETED)
            if owner.done():
                await asyncio.shield(owner)
            result = demand.result()
            if result is None:
                await asyncio.shield(owner)
                raise StopAsyncIteration
            return result
        except asyncio.CancelledError:
            demand.cancel()
            owner.cancel()
            raise
        finally:
            self.demand = None

    async def aclose(self) -> None:
        self.end = True
        self.ready.set()
        owner = self.owner
        if owner is None:
            return
        if self.demand is not None and not self.demand.done() and not owner.cancelling():
            owner.cancel()
        await self._join_owner(owner)

    @staticmethod
    async def _join_owner(owner: asyncio.Task, *, check_result: bool = True) -> None:
        cancellation: asyncio.CancelledError | None = None
        while not owner.done():
            try:
                await asyncio.wait((owner,))
            except asyncio.CancelledError as exc:
                cancellation = exc
                if not owner.cancelling():
                    owner.cancel()
        if cancellation is not None or not check_result:
            if not owner.cancelled():
                owner.exception()
        if cancellation is not None:
            raise cancellation
        if check_result and not owner.cancelled():
            owner.result()

    async def first(self, owner: asyncio.Task) -> Any:
        self.owner = owner
        try:
            await asyncio.wait((self.opened, owner), return_when=asyncio.FIRST_COMPLETED)
            if owner.done():
                return owner.result()
            return self.opened.result()
        except asyncio.CancelledError:
            if not owner.cancelling():
                owner.cancel()
            await self._join_owner(owner, check_result=False)
            raise


async def collect_download(download: Download) -> Download:
    """Materialize a bounded download while its dispatch context is still open."""
    if isinstance(download.body, bytes):
        return download
    data = bytearray()
    async for chunk in download.body:
        if len(chunk) > DOWNLOAD_LIMIT - len(data):
            raise StreamFailure(ReplyCode.EXPORT_LIMIT)
        data.extend(chunk)
    return Download(bytes(data), download.media_type, download.filename)
