"""Worker CALL lifetime, request multiplexing and SDK value transfers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast, get_args

from app.core import plugin_sdk as sdk
from app.core.plugin_byte_stream import (
    ByteSource,
    ByteSourceFailure,
    RootTransfers,
    StreamBudget,
    StreamFailure,
)
from app.core.plugin_health_contract import HealthErrorCode
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_metric_contract import HistoryErrorCode
from app.core.plugin_operation_errors import IngressError, SendError
from app.core.plugin_sdk_protocol import (
    CheckoutUnavailable,
    SdkError,
    request_out,
    result_in,
    transfer_limit,
)
from app.core.plugin_sdk_schema import (
    HEALTH_READ_OPS,
    IMPORT_INGRESS_OPS,
    IMPORT_INGRESS_STATUSES,
    SEND_ERROR_CODES,
    Op,
)
from app.core.plugin_sdk_transfer import encode_value, inline, is_transfer, pull_value
from app.core.plugin_wire import MAX_ID, CallbackErrorFamily, Frame, Kind, Payload, ReplyCode
from app.core.plugin_wire_values import MAX_CHUNK, WireError

_HEALTH_ERRORS = frozenset(get_args(HealthErrorCode))
_HISTORY_ERRORS = frozenset(get_args(HistoryErrorCode))


def _raise_reply(op: Op, reply: Frame) -> None:
    code = ReplyCode(reply.payload["code"])
    if code is ReplyCode.CHECKOUT_UNAVAILABLE:
        raise CheckoutUnavailable()
    family = reply.payload.get("family")
    if op in HEALTH_READ_OPS and code.value in _HEALTH_ERRORS:
        raise sdk.HealthReadError(cast(HealthErrorCode, code.value))
    if op in (Op.METRICS_HISTORY, Op.METRICS_REFRESH) and code.value in _HISTORY_ERRORS:
        raise sdk.MetricHistoryError(cast(HistoryErrorCode, code.value))
    if op is Op.HTTP_REQUEST:
        if family == CallbackErrorFamily.SEND and code.value in SEND_ERROR_CODES:
            raise SendError(code.value)
        if code not in (ReplyCode.SDK_UNAVAILABLE, ReplyCode.SDK_PAYLOAD_BUDGET):
            raise PluginHttpError(code.value)
    if op in IMPORT_INGRESS_OPS and family == CallbackErrorFamily.INGRESS:
        if (status := IMPORT_INGRESS_STATUSES.get(code.value)) is not None:
            raise IngressError(status, code.value)
    if op in (Op.TX_EXECUTE, Op.TX_END) and (
        code.value.startswith("sql_")
        or code
        in (
            ReplyCode.INVALID_PLUGIN_STATEMENT,
            ReplyCode.TRANSACTION_READONLY,
            ReplyCode.TRANSACTION_TIMEOUT,
        )
    ):
        raise sdk.SqlError(code.value)
    raise SdkError(code.value)


class Remote:
    def __init__(
        self, scope: Any, *, nested_handler: Any = None, active: Callable[[], bool] | None = None
    ):
        self.scope = scope
        self.clock = asyncio.get_running_loop().time
        self.nested_handler = nested_handler
        self.active = active
        channel = getattr(scope, "channel", None)
        self.budget = StreamBudget() if channel is None else channel.stream_budget(scope)
        self.streams = RootTransfers(self.budget)
        self.busy = False
        self.last_write_progress = 0.0
        self.source: ByteSource | None = None
        self._next_source = MAX_ID
        self._stream_scope: ContextVar[Any] = ContextVar("worker_stream_scope", default=None)

    def is_active(self) -> bool:
        if self.active is not None and not self.active():
            return False
        channel = getattr(self.scope, "channel", None)
        return (
            (channel is None or channel.is_active(self.scope))
            and getattr(self.scope, "cancellation", None) is None
            and self.clock() < self.scope.deadline
        )

    @asynccontextmanager
    async def database(self) -> AsyncIterator[None]:
        if self.busy:
            raise SdkError("transaction_busy")
        self.busy = True
        try:
            yield
        finally:
            self.busy = False

    async def pull(self, kind: Kind, payload: Payload) -> Frame:
        scope = self._stream_scope.get() or self.scope
        return await scope.request(kind, payload, deadline=scope.deadline)

    async def _nested(self, scope: Any) -> Any:
        if scope.frame.kind in (Kind.NEXT, Kind.CLOSE):
            frame = scope.frame
            source = self.source
            try:
                if source is not None and frame.payload["stream"] == source.ident:
                    token = self._stream_scope.set(scope)
                    try:
                        kind, payload = await source.serve(frame.kind, frame.payload)
                    finally:
                        self._stream_scope.reset(token)
                else:
                    kind, payload = self.streams.serve(frame)
            except ByteSourceFailure:
                code = (
                    ReplyCode.EXPORT_FAILED
                    if source and source.download
                    else ReplyCode.INVALID_STREAM
                )
                kind, payload = Kind.ERR, {"code": code.value}
            except StreamFailure as error:
                kind, payload = Kind.ERR, {"code": error.code.value}
            # RequestScope's handler result is structural; keep its module out of the worker SDK.
            return SimpleNamespace(kind=kind, payload=payload)
        if scope.frame.kind is Kind.CALL and self.nested_handler is not None:
            return await self.nested_handler(scope)
        raise WireError()

    async def request(
        self, op: Op, handle: int | None = None, *, attachment: bytes | None = None, **args: Any
    ) -> Any:
        if not self.is_active():
            raise SdkError("sdk_unavailable")
        encoded = request_out(op, args)
        streams: list[int] = []
        try:
            if attachment is not None:
                encoded["body"] = self._publish(attachment, streams, encoding="bytes")
            payload: Payload = {"op": op.value, "args": encoded}
            if handle is not None:
                payload["handle"] = handle
            if not inline(Kind.SDK, payload):
                try:
                    data = encode_value(encoded, transfer_limit(op, reply=False))
                except WireError:
                    raise SdkError("sdk_payload_budget") from None
                payload["args"] = self._publish(data, streams)
            scope = self._stream_scope.get() or self.scope
            reply = await scope.request(
                Kind.SDK, payload, deadline=scope.deadline, handler=self._nested
            )
            if reply.kind is Kind.ERR:
                _raise_reply(op, reply)
            if reply.kind is not Kind.OK:
                raise WireError()
            value = reply.payload["value"]
            if is_transfer(value):
                value = await pull_value(value, transfer_limit(op, reply=True), self.pull)
            result = result_in(op, value, args)
            if op in (Op.BATCH_PROJECT, Op.ARCHIVE_STREAM) or (
                op in (Op.BATCH_APPEND, Op.ARCHIVE_RECORDS) and result
            ):
                self.last_write_progress = monotonic()
            return result
        finally:
            for stream in streams:
                self.streams.discard(stream)

    def _publish(self, data: bytes, streams: list[int], *, encoding: str = "json") -> Payload:
        try:
            descriptor = self.streams.open(data, encoding=encoding)
        except WireError:
            raise SdkError("sdk_payload_budget") from None
        streams.append(cast(int, descriptor["stream"]))
        return descriptor

    async def send_bytes(
        self,
        op: Op,
        chunks: AsyncIterator[bytes],
        limit: int,
        *,
        length: int | None = None,
        **args: Any,
    ) -> Any:
        source = ByteSource(
            self._next_source, chunks, limit, length=length, download=op in (Op.DOWNLOAD, Op.EXPORT)
        )
        if self.source is not None or not self.budget.acquire():
            await source.close()
            raise SdkError("runtime_capacity")
        self._next_source -= 1
        self.source = source
        try:
            return await self.request(op, stream=source.descriptor(), **args)
        finally:
            try:
                await source.close()
            finally:
                self.source = None
                self.budget.release()

    async def send_value(self, data: bytes) -> None:
        streams: list[int] = []
        try:
            descriptor = self._publish(data, streams)
            await self.request(Op.CALL_RESULT, transfer=descriptor)
        finally:
            for stream in streams:
                self.streams.discard(stream)

    async def append_payload(self, body: bytes | None, **args: Any) -> sdk.PayloadReceipt:
        if body is not None and len(body) > MAX_CHUNK:
            return await self.request(Op.ARCHIVE_PAYLOAD, body=None, attachment=body, **args)
        return await self.request(Op.ARCHIVE_PAYLOAD, body=body, **args)
