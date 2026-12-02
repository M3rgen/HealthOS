"""Synchronous-to-caller file imports with durable ownership shared by HTTP and CLI."""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import stat
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_to_bytes
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_dispatch_errors import WorkerCapacity, WorkerUnavailable
from app.core.plugin_dispatch_port import dispatch_for, is_worker_dispatch
from app.core.plugin_sdk import ImportLimitExceeded
from app.core.plugin_types import ImportProgress, ImportSummary, OperationId, RawRecord
from app.db.dialect import database, dialect_insert
from app.models.plugin_archive import PluginImportOperation as Row
from app.services.archive import (
    CHUNK_BYTES,
    PluginArchiveError,
    StreamIdentity,
    finalize_incomplete,
)

if TYPE_CHECKING:
    from app.services.operations import plugin_registry

from .plugin_ingress import (
    BodyStream,
    FileArchiveAccess,
    Headers,
    IngressArchive,
    IngressCall,
    IngressError,
    IngressHost,
    length,
    private_headers,
    protected_ingress,
    summary,
    values,
    worker_failure_code,
)


def basename(raw: bytes) -> str:
    if len(raw) > 765 or re.search(rb"%(?![0-9a-fA-F]{2})", raw):
        raise IngressError(400, "invalid_filename")
    try:
        name = unquote_to_bytes(raw).decode("utf-8")
    except UnicodeError:
        raise IngressError(400, "invalid_filename") from None
    if (
        not name
        or len(name.encode()) > 255
        or name in (".", "..")
        or re.search(r"[/\\\x00-\x1f\x7f-\x9f]", name)
    ):
        raise IngressError(400, "invalid_filename")
    return name


@dataclass
class ImportLease:
    host: IngressHost
    plugin_id: str
    channel: str
    id: OperationId
    owner: str
    seconds: float
    input_limit: int
    output_limit: int
    cancelled: bool = False
    stop_code: str = "import_lease_lost"
    last_progress: float = field(default_factory=time.monotonic)
    observer: Callable[[ImportProgress], None] | None = None

    def check_cancelled(self) -> None:
        if self.cancelled:
            raise IngressError(408 if self.stop_code == "import_stalled" else 409, self.stop_code)

    async def owned(self, session: AsyncSession) -> Row:
        self.check_cancelled()
        row = await session.scalar(
            select(Row)
            .where(Row.id == self.id, Row.lease_owner == self.owner, Row.status == "running")
            .with_for_update()
        )
        now = await database(session).clock(session)
        if (
            row is None
            or row.lease_expires_at is None
            or row.lease_expires_at.replace(tzinfo=now.tzinfo) <= now
        ):
            self.cancelled = True
            raise IngressError(409, "import_lease_lost")
        row.heartbeat_at, row.lease_expires_at = now, now + timedelta(seconds=self.seconds)
        return row

    def worked(self) -> None:
        self.last_progress = time.monotonic()

    async def fence(self, session: AsyncSession) -> None:
        await self.owned(session)

    async def start_stream(self, identity: StreamIdentity) -> None:
        async with self.host.sessions.begin() as session:
            row = await self.owned(session)
            if "stream" in row.progress:
                raise IngressError(409, "archive_stream_already_used")
            row.progress = row.progress | {
                "stream": [identity.channel, identity.source, identity.media_type]
            }

    async def progress(self, *, stage: str, completed: int, total: int | None = None) -> None:
        if (
            stage not in ("transfer", "processing")
            or type(completed) is not int
            or not 0 <= completed < 2**63
            or (total is not None and (type(total) is not int or not completed <= total < 2**63))
        ):
            raise IngressError(400, "invalid_progress")
        async with self.host.sessions.begin() as session:
            row = await self.owned(session)
            previous = row.bytes_read if stage == "transfer" else row.records_read
            if completed > previous:
                self.last_progress = time.monotonic()
            if stage == "transfer":
                row.bytes_read = max(row.bytes_read, completed)
            else:
                row.records_read = max(row.records_read, completed)
            row.progress = row.progress | {"stage": stage, "completed": completed, "total": total}
        if self.observer is not None:
            self.observer(ImportProgress(self.id, stage, completed, total))

    async def finish(
        self,
        *,
        result: ImportSummary | None = None,
        error: str | None = None,
        cancelled: bool = False,
    ) -> None:
        async with self.host.sessions.begin() as session:
            row = await self.owned(session)
            row.status = (
                "succeeded" if result is not None else ("incomplete" if cancelled else "failed")
            )
            row.admission_key = row.lease_owner = None
            row.finished_at, row.error_code = await database(session).clock(session), error
            row.progress = row.progress | {
                "stage": "complete" if result else ("cancelled" if cancelled else "failed")
            }
            if result is not None:
                row.records_read = result["records"]
                row.progress = row.progress | {
                    "summary": result,
                    "completed": result["records"],
                    "total": result["records"],
                }


@dataclass(frozen=True)
class FileOperation:
    """SDK view of an import; terminal state and ownership stay with the host."""

    _lease: ImportLease

    @property
    def id(self) -> OperationId:
        return self._lease.id

    @property
    def cancelled(self) -> bool:
        return self._lease.cancelled

    def check_cancelled(self) -> None:
        self._lease.check_cancelled()

    async def progress(self, *, stage: str, completed: int, total: int | None = None) -> None:
        await self._lease.progress(stage=stage, completed=completed, total=total)

    async def parse(
        self,
        chunks: AsyncIterator[bytes],
        parser: Callable[[Iterator[bytes]], Iterable[RawRecord]],
        consume: Callable[[Sequence[RawRecord]], Awaitable[Any]],
        *,
        encoding: str = "raw",
        member: str | None = None,
    ) -> int:
        from .plugin_import_limits import ParseLimits
        from .plugin_import_parsing import ImportStream, parse_import

        return await parse_import(
            ImportStream(chunks, encoding=encoding, member=member),
            self,
            parser,
            consume,
            work=self._lease.host.runtime.work(self._lease.plugin_id),
            write_progress=lambda: self._lease.last_progress,
            limits=ParseLimits(
                max_uncompressed_bytes=self._lease.output_limit,
                max_input_bytes=self._lease.input_limit,
                idle_seconds=self._lease.host.idle_seconds,
            ),
        )


@dataclass(frozen=True)
class ImportInput:
    limit: int
    declared: int | None
    filename: str | None
    headers: Mapping[str, str]
    observer: Callable[[ImportProgress], None] | None = None


class PluginImports:
    def __init__(self, host: IngressHost, *, lease_seconds: float = 60):
        if lease_seconds <= 0:
            raise ValueError("invalid_lease_seconds")
        self.host, self.lease_seconds = host, lease_seconds

    async def acquire(self, plugin_id: str, channel: str, limit: int, output: int) -> ImportLease:
        lease = ImportLease(
            self.host,
            plugin_id,
            channel,
            OperationId(str(uuid4())),
            str(uuid4()),
            self.lease_seconds,
            limit,
            output,
        )
        async with self.host.sessions.begin() as session:
            now = await database(session).clock(session)
            expired = await session.scalars(
                select(Row)
                .where(
                    Row.plugin_id == plugin_id,
                    Row.channel == channel,
                    Row.status.in_(("pending", "running")),
                    Row.lease_expires_at <= now,
                )
                .with_for_update()
            )
            for previous in expired:
                await self.recover_evidence(previous)
                previous.status, previous.admission_key, previous.lease_owner = (
                    "incomplete",
                    None,
                    None,
                )
                previous.finished_at, previous.error_code = now, "import_lease_expired"
                previous.progress = previous.progress | {"stage": "failed"}
            await session.flush()
            insert = dialect_insert(session, Row).on_conflict_do_nothing().returning(Row.id)
            row_id = await session.scalar(
                insert,
                dict(
                    id=lease.id,
                    plugin_id=plugin_id,
                    channel=channel,
                    admission_key="active",
                    status="running",
                    lease_owner=lease.owner,
                    lease_expires_at=now + timedelta(seconds=lease.seconds),
                    heartbeat_at=now,
                    progress={"stage": "transfer", "completed": 0, "total": None},
                ),
            )
            if row_id is None:
                raise IngressError(409, "import_busy")
        return lease

    async def recover_evidence(self, previous: Row) -> None:
        evidence = previous.progress.get("stream")
        if evidence is None:
            return
        identity = StreamIdentity(previous.id, previous.plugin_id, *evidence)
        try:
            # Intake already holds a storage reservation. Reuse its reserved overhead for the
            # interrupted receipt, including with a one-slot deployment.
            with self.host.admission.claim(identity) as claim:
                try:
                    await finalize_incomplete(
                        self.host.sessions,
                        identity,
                        "archive_stream_incomplete",
                        claimed=claim.retain,
                    )
                except PluginArchiveError as error:
                    if str(error) != "archive_stream_unknown":
                        raise
                claim.retain = False
        except PluginArchiveError as error:
            if str(error) == "archive_stream_busy":
                raise IngressError(409, "import_busy") from None
            raise

    async def status(self, plugin_id: str, operation_id: str) -> ImportProgress | None:
        async with self.host.sessions() as session:
            row = await session.scalar(
                select(Row).where(Row.plugin_id == plugin_id, Row.id == operation_id)
            )
            if row is None:
                return None
            return self.progress_view(row)

    @staticmethod
    def progress_view(row: Row) -> ImportProgress:
        info = row.progress
        return ImportProgress(
            OperationId(row.id),
            info["stage"],
            info["completed"],
            info.get("total"),
            info.get("summary"),
        )

    async def current(self, plugin_id: str) -> ImportProgress | None:
        async with self.host.sessions() as session:
            latest = await session.scalar(
                select(Row)
                .where(Row.plugin_id == plugin_id, Row.status.in_(("running", "pending")))
                .order_by(Row.started_at.desc(), Row.id.desc())
                .limit(1)
            )
            return self.progress_view(latest) if latest is not None else None

    @protected_ingress()
    async def upload(
        self, plugin_id: str, handler: str, headers: Headers, chunks: AsyncIterator[bytes]
    ) -> ImportSummary:
        published, item = self.host.handler(plugin_id, handler, "imports")
        types, names = (
            values(headers, b"content-type"),
            values(headers, b"x-healthos-export-filename"),
        )
        if (
            len(types) != 1
            or types[0].split(b";")[0].strip().lower().decode("latin1")
            not in item.options["media_types"]
        ):
            raise IngressError(415, "unsupported_media")
        if len(names) > 1:
            raise IngressError(400, "invalid_filename")
        maximum = item.options["max_upload_bytes"]
        size = length(headers, maximum)
        return await self._run(
            published,
            item,
            chunks,
            ImportInput(
                maximum if size is None else size,
                size,
                basename(names[0]) if names else None,
                private_headers(headers),
            ),
        )

    @protected_ingress()
    async def file(
        self,
        plugin_id: str,
        handler: str,
        path: Path,
        *,
        media_type: str | None = None,
        progress: Callable[[ImportProgress], None] | None = None,
    ) -> ImportSummary:
        published, item = self.host.handler(plugin_id, handler, "imports")
        if media_type is None:
            guessed = mimetypes.guess_type(path.name)[0]
            media_type = (
                guessed
                if guessed is not None and guessed in item.options["media_types"]
                else "application/octet-stream"
            )
        if media_type not in item.options["media_types"]:
            raise IngressError(415, "unsupported_media")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            meta = os.fstat(source.fileno())
            if not stat.S_ISREG(meta.st_mode):
                raise IngressError(400, "invalid_file")

            async def chunks() -> AsyncIterator[bytes]:
                while block := await self.host.runtime.work(plugin_id).run(
                    source.read, CHUNK_BYTES
                ):
                    yield block

            return await self._run(
                published,
                item,
                chunks(),
                ImportInput(
                    meta.st_size, meta.st_size, path.name, {"content-type": media_type}, progress
                ),
            )

    async def _run(
        self,
        published: plugin_registry.PluginRegistrations,
        item: plugin_registry.RegisteredDescriptor,
        chunks: AsyncIterator[bytes],
        source: ImportInput,
    ) -> ImportSummary:
        plugin, channel = published.plugin_id, item.registration.local_id
        async with self.host.runtime.admit(
            plugin, expected=published, timeout_seconds=0
        ) as admission:
            with self.host.admission.reserve(
                source.limit + item.options["max_uncompressed_bytes"]
            ) as reservation:
                binding, context = self.host.binding(plugin), self.host.archive_context(plugin)
                lease = await self.acquire(
                    plugin, channel, source.limit, item.options["max_uncompressed_bytes"]
                )
                lease.observer = source.observer
                archive = IngressArchive(
                    self.host,
                    binding,
                    channel=channel,
                    access=FileArchiveAccess(
                        lease.fence, lease.start_stream, lease.worked, lease.seconds / 3
                    ),
                    context=replace(
                        context,
                        import_id=lease.id,
                        reservation=reservation,
                    ),
                )
                stream = BodyStream(chunks, source.limit, source.declared, self.host.idle_seconds)
                try:
                    operation = FileOperation(lease)
                    call = self.host.make_call(
                        IngressCall(
                            plugin, source.headers, b"", source.filename, archive, operation
                        )
                    )
                    async with (
                        renew(lease),
                        aclosing(tracked(stream, lease, source.declared)) as input_chunks,
                    ):
                        result = summary(
                            await dispatch_for(published).import_file(
                                item.registration.callback,
                                call,
                                input_chunks,
                                deadline=admission.deadline,
                                input_limit=source.limit,
                            )
                        )
                        if not stream.complete:
                            raise IngressError(400, "incomplete_import")
                    await lease.finish(result=result)
                    return result
                except (WorkerCapacity, WorkerUnavailable) as exc:
                    if not is_worker_dispatch(published.dispatch):
                        if not lease.cancelled:
                            await lease.finish(error="import_failed")
                        raise IngressError(400, "import_failed") from None
                    if not lease.cancelled:
                        await lease.finish(error=worker_failure_code(exc), cancelled=True)
                    raise
                except (Exception, asyncio.CancelledError) as exc:
                    if not lease.cancelled:
                        code = str(exc) if isinstance(exc, IngressError) else "import_failed"
                        await lease.finish(
                            error=code, cancelled=isinstance(exc, asyncio.CancelledError)
                        )
                    if isinstance(exc, (IngressError, asyncio.CancelledError)):
                        raise
                    if isinstance(exc, ImportLimitExceeded):
                        raise IngressError(413, "decompression_limit") from None
                    raise IngressError(400, "import_failed") from None
                finally:
                    archive.closed = True


async def tracked(
    stream: BodyStream, lease: ImportLease, total: int | None
) -> AsyncGenerator[bytes, None]:
    sent = reported = 0
    tick = time.monotonic()
    async with aclosing(stream.read()) as incoming:
        async for chunk in incoming:
            lease.check_cancelled()
            sent += len(chunk)
            now = time.monotonic()
            lease.last_progress = now
            if sent - reported >= CHUNK_BYTES or now - tick >= 1:
                await lease.progress(stage="transfer", completed=sent, total=total)
                reported, tick = sent, now
            yield chunk
    if sent != reported:
        await lease.progress(stage="transfer", completed=sent, total=total)


@asynccontextmanager
async def renew(lease: ImportLease):
    """Keep the lease alive while the body runs.

    The heartbeat is stopped between transactions, never cancelled inside one: a cancelled
    database call leaves its connection invalidated, and with the file-backed development
    database that connection can keep the write lock until it is collected, so the lease's
    own `finish` then waits out the busy timeout and fails.
    """
    task = asyncio.current_task()
    stopping = asyncio.Event()

    async def heartbeat() -> None:
        try:
            while True:
                try:
                    async with asyncio.timeout(min(lease.seconds, lease.host.idle_seconds) / 3):
                        await stopping.wait()
                    return
                except TimeoutError:
                    pass
                if time.monotonic() - lease.last_progress > lease.host.idle_seconds:
                    await lease.finish(error="import_stalled")
                    lease.stop_code = "import_stalled"
                    raise IngressError(408, "import_stalled")
                async with lease.host.sessions.begin() as session:
                    await lease.fence(session)
        except Exception:
            lease.cancelled = True
            # Once the body has returned, `finish` reports the lost lease through `owned`.
            if task is not None and not stopping.is_set():
                task.cancel()

    owner = asyncio.create_task(heartbeat())
    try:
        yield
    except asyncio.CancelledError:
        lease.check_cancelled()
        raise
    finally:
        stopping.set()
        interrupted = False
        while not owner.done():
            try:
                await asyncio.shield(owner)
            except asyncio.CancelledError:
                interrupted = True
        if interrupted:
            raise asyncio.CancelledError
