"""Host-owned request data, admission limits and archive scopes for plugin ingress."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import plugin_sdk as sdk
from app.core.plugin_dispatch_errors import OutcomeUnknown, WorkerCapacity, WorkerUnavailable
from app.core.plugin_operation_errors import IngressError
from app.core.plugin_types import (
    ImportSummary,
    LegacySourceBinding,
    PayloadReceipt,
    ProjectionKind,
    ProjectionValues,
    RawRecord,
    RecordReceipt,
)
from app.core.plugin_wire import WorkerCode
from app.services.archive import (
    CHUNK_BYTES,
    KEPT_HEADERS,
    RECORDS_PER_BATCH,
    ArchiveContext,
    PayloadMetadata,
    PluginArchive,
    PluginArchiveBatch,
    PluginArchiveError,
    StreamIdentity,
    archive_headers,
    store_payload,
)

if TYPE_CHECKING:
    from app.services.archive import plugin_streams as streams
    from app.services.operations import plugin_registry
    from app.services.synchronization import plugin_runtime


type Headers = Sequence[tuple[bytes, bytes]]
type Fence = Callable[[AsyncSession], Awaitable[None]]


@asynccontextmanager
async def protected_ingress() -> AsyncIterator[None]:
    """Database exception strings may contain bound health values and private file paths."""
    try:
        yield
    except IngressError:
        raise
    except (WorkerUnavailable, WorkerCapacity) as error:
        raise IngressError(503, worker_failure_code(error)) from None
    except PluginArchiveError as error:
        if str(error) == "archive_capacity":
            raise IngressError(503, "archive_capacity") from None
        raise IngressError(503, "ingress_unavailable") from None
    except ValueError as error:
        code = str(error)
        if code == "plugin_unavailable":
            raise IngressError(404, "handler_unavailable") from None
        if code in {"runtime_capacity", "callback_timeout"}:
            raise IngressError(503, code) from None
        raise IngressError(503, "ingress_unavailable") from None
    except Exception:
        raise IngressError(503, "ingress_unavailable") from None


def worker_failure_code(error: WorkerUnavailable | WorkerCapacity) -> str:
    if isinstance(error, OutcomeUnknown):
        return error.outcome
    if isinstance(error, WorkerCapacity):
        return "runtime_capacity"
    if error.code is WorkerCode.TIMEOUT:
        return "callback_timeout"
    return "worker_unavailable"


def values(headers: Headers, key: bytes) -> list[bytes]:
    return [value for name, value in headers if name.lower() == key]


def length(headers: Headers, limit: int) -> int | None:
    supplied = values(headers, b"content-length")
    if not supplied:
        return None
    if (
        values(headers, b"transfer-encoding")
        or len(supplied) != 1
        or not re.fullmatch(rb"[0-9]{1,20}", supplied[0])
    ):
        raise IngressError(400, "invalid_length")
    result = int(supplied[0])
    if result > limit:
        raise IngressError(413, "body_limit")
    return result


def private_headers(headers: Headers) -> Mapping[str, str]:
    allowed = {
        name.decode("ascii").lower(): value[:255].decode("latin1")
        for name, value in headers
        if name.lower() in {key.encode() for key in KEPT_HEADERS}
    }
    try:
        return MappingProxyType(archive_headers(allowed))
    except PluginArchiveError:
        raise IngressError(400, "invalid_metadata") from None


def summary(value: object) -> ImportSummary:
    fields = {"records", "new", "rows", "skipped", "invalid"}
    if (
        not isinstance(value, dict)
        or set(value) != fields | {"status"}
        or value["status"] not in ("complete", "partial")
        or any(type(value[k]) is not int or not 0 <= value[k] <= (1 << 63) - 1 for k in fields)
    ):
        raise IngressError(400, "invalid_import_summary")
    return cast(ImportSummary, dict(value))


class BodyStream:
    def __init__(self, chunks: AsyncIterator[bytes], limit: int, declared: int | None, idle: float):
        self.chunks, self.limit, self.declared, self.idle = chunks, limit, declared, idle
        self.count, self.complete = 0, False

    async def read(self) -> AsyncGenerator[bytes, None]:
        last = time.monotonic()
        while True:
            try:
                async with asyncio.timeout_at(
                    asyncio.get_running_loop().time() + self.idle - (time.monotonic() - last)
                ):
                    chunk = await anext(self.chunks)
            except TimeoutError:
                raise IngressError(408, "stream_timeout") from None
            except StopAsyncIteration:
                break
            if not isinstance(chunk, bytes):
                raise IngressError(400, "invalid_chunk")
            if not chunk:
                if time.monotonic() - last >= self.idle:
                    raise IngressError(408, "stream_timeout")
                await asyncio.sleep(0)
                continue
            last = time.monotonic()
            self.count += len(chunk)
            if self.count > self.limit:
                raise IngressError(413, "body_limit")
            if self.declared is not None and self.count > self.declared:
                raise IngressError(400, "invalid_length")
            for offset in range(0, len(chunk), CHUNK_BYTES):
                yield chunk[offset : offset + CHUNK_BYTES]
        if self.declared is not None and self.count != self.declared:
            raise IngressError(400, "invalid_length")
        self.complete = True


class IngressBatch(PluginArchiveBatch):
    def __init__(self, archive: IngressArchive, session: AsyncSession):
        super().__init__(archive, session)
        self.scope = archive
        self.active = True
        self.last_fence = time.monotonic()

    async def written(self) -> None:
        access = self.scope.file_access
        if access is not None:
            access.progress()
            if time.monotonic() - self.last_fence >= access.renewal_seconds:
                await access.fence(self.session)
                self.last_fence = time.monotonic()

    async def append_records(self, records: Sequence[RawRecord]) -> Sequence[RecordReceipt]:
        self.scope.check()
        if not self.active:
            raise IngressError(409, "import_transaction")
        if len(records) > RECORDS_PER_BATCH:
            raise PluginArchiveError("archive_batch_limit")
        receipts = await super().append_records(
            [cast(RawRecord, {"channel": self.scope.channel, **item}) for item in records]
        )
        if records:
            await self.written()
        return receipts

    async def project(
        self, kind: ProjectionKind, values: ProjectionValues, *, record_id: str, key: str
    ) -> None:
        self.scope.check()
        if not self.active:
            raise IngressError(409, "import_transaction")
        await super().project(kind, values, record_id=record_id, key=key)
        await self.written()


@dataclass(frozen=True)
class FileArchiveAccess:
    fence: Fence
    stream_open: Callable[[StreamIdentity], Awaitable[None]]
    progress: Callable[[], None]
    renewal_seconds: float


@dataclass(frozen=True)
class DeliveryArchiveAccess:
    session: AsyncSession
    receipt: PayloadReceipt


class IngressArchive(PluginArchive):
    """Fence each file batch. A receiver shares a transaction with its delivery outcome."""

    def __init__(
        self,
        host: IngressHost,
        binding: LegacySourceBinding,
        *,
        context: ArchiveContext,
        channel: str,
        access: FileArchiveAccess | DeliveryArchiveAccess,
    ):
        super().__init__(host.sessions, binding, host.admission, context=context)
        self.channel = channel
        self.file_access = access if isinstance(access, FileArchiveAccess) else None
        if isinstance(access, FileArchiveAccess):
            self.fence, self.stream_open = access.fence, access.stream_open
            self.unit, self.receipt = None, None
        else:
            self.fence, self.stream_open = None, None
            self.unit, self.receipt = access.session, access.receipt
        self.closed = self.payload_started = False

    def check(self) -> None:
        if self.closed:
            raise IngressError(409, "import_closed")

    @asynccontextmanager
    async def batch(self, *, transaction: sdk.Transaction | None = None):
        self.check()
        if self.unit is not None:
            if transaction is not None and self.supplied_session(transaction) is not self.unit:
                raise IngressError(409, "import_transaction")
            active = IngressBatch(self, self.unit)
            try:
                yield active
            finally:
                active.active = False
            return
        async with super().batch(transaction=transaction) as batch:
            if self.fence is not None:
                await self.fence(batch.session)
            active = IngressBatch(self, batch.session)
            try:
                yield active
            finally:
                active.active = False

    async def append_payload(
        self,
        body: bytes,
        *,
        media_type: str,
        channel: str = "default",
        headers: Mapping[str, str] | None = None,
    ):
        self.check()
        if self.receipt is not None:
            if (
                channel not in ("default", self.channel)
                or hashlib.sha256(body).hexdigest() != self.receipt.sha256
            ):
                raise IngressError(400, "delivery_payload_mismatch")
            return self.receipt
        if self.fence is None:
            raise IngressError(409, "import_closed")
        if self.reservation is None:
            raise IngressError(503, "archive_capacity")
        if not self.payload_started:
            self.admission.begin_write(self.reservation)
            self.payload_started = True
        self.admission.charge(self.reservation, len(body))
        async with self.sessions.begin() as sess:
            await self.fence(sess)
            return await store_payload(
                sess,
                self.binding.plugin_id,
                self.binding.source_code,
                body,
                PayloadMetadata(
                    media_type, self.channel if channel == "default" else channel, headers
                ),
            )

    async def append_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        operation: sdk.Operation,
        media_type: str = "application/octet-stream",
        channel: str = "default",
    ):
        self.check()
        if self.unit is not None:
            raise IngressError(400, "webhook_stream_unsupported")
        if self.stream_open is None or operation.id != self.import_id:
            raise IngressError(409, "import_closed")
        bound = self.channel if channel == "default" else channel
        await self.stream_open(
            StreamIdentity(
                operation.id, self.binding.plugin_id, bound, self.binding.source_code, media_type
            )
        )
        return await super().append_stream(
            chunks,
            operation=operation,
            media_type=media_type,
            channel=self.channel if channel == "default" else channel,
        )


@dataclass(frozen=True)
class IngressCall:
    plugin_id: str
    headers: Mapping[str, str]
    body: bytes
    filename: str | None
    archive: IngressArchive
    operation: sdk.Operation | None


@dataclass(frozen=True)
class IngressHost:
    sessions: streams.Sessions
    admission: streams.ArchiveAdmission
    registry: plugin_registry.PluginRegistry
    runtime: plugin_runtime.PluginRuntime
    make_call: Callable[[IngressCall], sdk.CallContext]
    binding: Callable[[str], LegacySourceBinding] = sdk.resolve_source_binding
    archive_context: Callable[[str], ArchiveContext] = lambda _: ArchiveContext()
    idle_seconds: float = 30

    def handler(
        self, plugin_id: str, local_id: str, interface: str
    ) -> tuple[plugin_registry.PluginRegistrations, plugin_registry.RegisteredDescriptor]:
        published = self.registry.snapshot().get(plugin_id)
        if published is not None:
            for item in published.descriptors:
                if item.interface == interface and item.registration.local_id == local_id:
                    return published, item
        raise IngressError(404, "handler_unavailable")
