"""Admission and chunked receipts for plugin archives."""

from __future__ import annotations

import json
import os
import stat
from asyncio import CancelledError, Task, current_task
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from fcntl import LOCK_EX, LOCK_NB, flock
from hashlib import sha256
from pathlib import Path
from threading import Lock

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugin_sdk import Operation
from app.core.plugin_types import PayloadReceipt
from app.db.dialect import database
from app.models.plugin_archive import PluginPayload, PluginPayloadChunk

from .plugin_payloads import PluginArchiveError, archive_text, payload_receipt

CHUNK_BYTES = 1024 * 1024
MAX_RESERVATIONS = 64
RECEIPT_OVERHEAD = 64 * 1024
CHUNK_OVERHEAD = 16 * 1024
MAX_RESERVATION = (1 << 63) - 1


def storage_bytes(limit: int) -> int:
    # Account for archive and WAL copies plus tuple, index and transaction overhead.
    chunks = (limit + CHUNK_BYTES - 1) // CHUNK_BYTES
    return 3 * limit + RECEIPT_OVERHEAD + chunks * CHUNK_OVERHEAD


type Sessions = async_sessionmaker[AsyncSession]


class ArchiveCapacityError(PluginArchiveError):
    """Admission was refused before reading any new evidence."""

    status_code = 503


@dataclass(frozen=True, eq=False)
class ArchiveReservation:
    limit: int


@dataclass
class PayloadHold:
    size: int
    owner: Task | None
    charged: bool = False

    def owned(self) -> bool:
        return self is _payload_hold.get() and self.owner is current_task()


_payload_hold: ContextVar[PayloadHold | None] = ContextVar("archive_payload_hold", default=None)


@dataclass
class ActiveReservation:
    remaining: int
    started: bool = False
    payload: PayloadHold | None = None


def lock_file(directory: int, name: str) -> int:
    fd = os.open(
        name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory
    )
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
        os.close(fd)
        raise ArchiveCapacityError("archive_capacity")
    return fd


class ArchiveAdmission:
    """Queue and disk reservations shared by processes using the same private root."""

    def __init__(self, root: Path, free_bytes: Callable[[], int], *, slots: int, byte_quota: int):
        if not 1 <= slots <= MAX_RESERVATIONS or byte_quota < 1:
            raise ValueError("invalid_archive_capacity")
        self.root = root
        self._free_bytes = free_bytes
        self._slots = slots
        self._byte_quota = byte_quota
        self._lock = Lock()
        self._active: dict[ArchiveReservation, ActiveReservation] = {}

    @contextmanager
    def locked_root(self) -> Iterator[int]:
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(directory)
                if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise ArchiveCapacityError("archive_capacity")
                lock = lock_file(directory, "lock")
                try:
                    flock(lock, LOCK_EX)
                    yield directory
                finally:
                    os.close(lock)
            finally:
                os.close(directory)
        except OSError:
            raise ArchiveCapacityError("archive_capacity") from None

    def reserve_slot(self, directory: int, size: int) -> int:
        used = 0
        reserved = 0
        available = None
        for index in range(MAX_RESERVATIONS):
            try:
                occupied = inspect_slot(directory, str(index))
            except FileNotFoundError:
                occupied = 0
            if occupied:
                used += 1
                reserved += occupied
            elif available is None:
                available = index
        if (
            available is None
            or used >= self._slots
            or reserved + size > min(self._byte_quota, self._free_bytes())
        ):
            raise ArchiveCapacityError("archive_capacity")
        fd = lock_file(directory, str(available))
        try:
            flock(fd, LOCK_EX | LOCK_NB)
            os.ftruncate(fd, 0)
            if os.write(fd, size.to_bytes(8, "big")) != 8:
                raise ArchiveCapacityError("archive_capacity")
        except BaseException:
            os.close(fd)
            raise
        return fd

    @contextmanager
    def reserve(self, limit: int) -> Iterator[ArchiveReservation]:
        if type(limit) is not int or not 0 <= limit <= MAX_RESERVATION:
            raise ValueError("invalid_archive_reservation")
        size = storage_bytes(limit)
        if size > self._byte_quota or size > MAX_RESERVATION:
            raise ArchiveCapacityError("archive_capacity")
        lease = ArchiveReservation(limit)
        with self.locked_root() as directory:
            fd = self.reserve_slot(directory, size)
        with self._lock:
            self._active[lease] = ActiveReservation(limit)
        try:
            yield lease
        finally:
            with self._lock:
                del self._active[lease]
            os.close(fd)

    def begin_write(self, lease: ArchiveReservation) -> None:
        with self._lock:
            active = self._active.get(lease)
            if (
                active is None
                or active.started
                or (active.payload is not None and not active.payload.owned())
            ):
                raise ArchiveCapacityError("archive_reservation_required")
            # One receipt and its chunks are priced into each reservation.
            active.started = True

    def charge(self, lease: ArchiveReservation, size: int) -> None:
        with self._lock:
            active = self._active.get(lease)
            if active is None or not active.started:
                raise ArchiveCapacityError("archive_reservation_required")
            hold = active.payload
            if hold is not None and hold.owned():
                if size != hold.size or hold.charged:
                    raise PluginArchiveError("archive_body_limit")
                hold.charged = True
                return
            if size < 0 or size > active.remaining:
                raise PluginArchiveError("archive_body_limit")
            active.remaining -= size

    @contextmanager
    def hold_payload(
        self, lease: ArchiveReservation, size: int, *, started: bool = False
    ) -> Iterator[None]:
        """Reserve the attachment's bytes until the synchronous archive charge takes them."""
        hold = PayloadHold(size, current_task())
        with self._lock:
            active = self._active.get(lease)
            if active is None or active.started != started or active.payload is not None:
                raise ArchiveCapacityError("archive_reservation_required")
            if size < 0 or size > active.remaining:
                raise PluginArchiveError("archive_body_limit")
            active.remaining -= size
            active.payload = hold
        token = _payload_hold.set(hold)
        try:
            yield
        finally:
            _payload_hold.reset(token)
            with self._lock:
                active.payload = None
                if not hold.charged:
                    active.remaining += size
                    active.started = started

    @contextmanager
    def claim(self, identity: StreamIdentity) -> Iterator[StreamClaim]:
        name = "stream-" + sha256(identity.id.encode()).hexdigest()
        with self.locked_root() as directory:
            fd = lock_file(directory, name)
            try:
                flock(fd, LOCK_EX | LOCK_NB)
            except BaseException as error:
                os.close(fd)
                if isinstance(error, BlockingIOError):
                    raise PluginArchiveError("archive_stream_busy") from None
                raise
        try:
            claim = StreamClaim(fd, identity)
            try:
                yield claim
            finally:
                if not claim.retain:
                    with self.locked_root() as directory:
                        os.unlink(name, dir_fd=directory)
        finally:
            os.close(fd)


def inspect_slot(directory: int, name: str) -> int:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ArchiveCapacityError("archive_capacity")
        try:
            flock(fd, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            value = os.read(fd, 9)
            if len(value) != 8 or not (size := int.from_bytes(value, "big")):
                raise ArchiveCapacityError("archive_capacity") from None
            return size
        return 0
    finally:
        os.close(fd)


@dataclass(frozen=True)
class StreamIdentity:
    id: str
    plugin_id: str
    channel: str
    source: str
    media_type: str

    def __post_init__(self) -> None:
        archive_text(self.id, 36)
        archive_text(self.channel, 64)
        archive_text(self.source, 128)
        archive_text(self.media_type, 128)


class StreamClaim:
    def __init__(self, fd: int, identity: StreamIdentity):
        self.fd = fd
        metadata = (
            identity.id,
            identity.plugin_id,
            identity.channel,
            identity.source,
            identity.media_type,
        )
        self.owner = sha256(json.dumps(metadata).encode()).digest()
        stored = os.read(fd, len(self.owner) + 1)
        if stored and stored != self.owner:
            raise PluginArchiveError("archive_stream_owner")
        self.retain = bool(stored)

    def begin(self) -> None:
        if self.retain:
            raise PluginArchiveError("archive_stream_already_used")
        try:
            if os.write(self.fd, self.owner) != len(self.owner):
                raise ArchiveCapacityError("archive_capacity")
            os.fsync(self.fd)
        except OSError:
            raise ArchiveCapacityError("archive_capacity") from None
        self.retain = True


class StreamWriter:
    def __init__(self, sessions: Sessions, identity: StreamIdentity):
        self.sessions = sessions
        self.identity = identity
        self.ordinal = 0
        self.size = 0
        self.digest = sha256()

    async def start(self) -> None:
        async with self.sessions() as session:
            closed = await session.scalar(
                select(PluginPayload.id).where(PluginPayload.stream_id == self.identity.id)
            )
            started = await session.scalar(
                select(PluginPayloadChunk.stream_id)
                .where(PluginPayloadChunk.stream_id == self.identity.id)
                .limit(1)
            )
        if closed is not None or started is not None:
            raise PluginArchiveError("archive_stream_already_used")

    async def append(self, body: bytes) -> None:
        async with self.sessions.begin() as session:
            self.add_chunk(session, body)
        self.track(body)

    def add_chunk(self, session: AsyncSession, body: bytes) -> None:
        session.add(
            PluginPayloadChunk(
                stream_id=self.identity.id,
                ordinal=self.ordinal,
                plugin_id=self.identity.plugin_id,
                channel=self.identity.channel,
                body=body,
                sha256=sha256(body).hexdigest(),
                size_bytes=len(body),
            )
        )

    def track(self, body: bytes) -> None:
        self.digest.update(body)
        self.size += len(body)
        self.ordinal += 1

    async def finish(
        self, session: AsyncSession, error_code: str | None, tail: bytes = b""
    ) -> PayloadReceipt:
        digest = self.digest.copy()
        if tail:
            self.add_chunk(session, tail)
            await session.flush()
            digest.update(tail)
        row = PluginPayload(
            id=self.identity.id,
            plugin_id=self.identity.plugin_id,
            channel=self.identity.channel,
            source=self.identity.source,
            media_type=self.identity.media_type,
            headers={},
            body=None,
            body_sha256=digest.hexdigest(),
            body_size=self.size + len(tail),
            stream_id=self.identity.id,
            complete=error_code is None,
            error_code=error_code,
        )
        session.add(row)
        return payload_receipt(row)


async def append_stream(
    sessions: Sessions,
    identity: StreamIdentity,
    chunks: AsyncIterator[bytes],
    operation: Operation,
    admission: ArchiveAdmission,
    reservation: ArchiveReservation,
) -> PayloadReceipt:
    """The caller holds the reservation and the import lease until finalization."""
    writer = StreamWriter(sessions, identity)
    with admission.claim(identity) as claim:
        await writer.start()
        admission.begin_write(reservation)
        claim.begin()
        return await write_stream(writer, chunks, operation, admission, reservation, claim)


async def write_stream(
    writer: StreamWriter,
    chunks: AsyncIterator[bytes],
    operation: Operation,
    admission: ArchiveAdmission,
    reservation: ArchiveReservation,
    claim: StreamClaim,
) -> PayloadReceipt:
    pending = bytearray()
    try:
        async for chunk in checked_chunks(chunks, operation):
            admission.charge(reservation, len(chunk))
            previous = writer.size
            await coalesce(writer, pending, chunk)
            if writer.size != previous:
                await operation.progress(stage="transfer", completed=writer.size)
        operation.check_cancelled()
        if pending:
            await operation.progress(stage="transfer", completed=writer.size + len(pending))
        operation.check_cancelled()
        async with writer.sessions.begin() as session:
            # Commit the final short chunk and its receipt together.
            receipt = await writer.finish(session, None, bytes(pending))
    except (CancelledError, Exception) as error:
        code = (
            "archive_stream_cancelled"
            if isinstance(error, CancelledError)
            else "archive_stream_incomplete"
        )
        await finalize_incomplete(
            writer.sessions, writer.identity, code, (writer.ordinal, bytes(pending)), claimed=True
        )
        claim.retain = False
        raise
    claim.retain = False
    return receipt


async def coalesce(writer: StreamWriter, pending: bytearray, chunk: bytes) -> None:
    view = memoryview(chunk)
    while view:
        take = min(len(view), CHUNK_BYTES - len(pending))
        pending.extend(view[:take])
        view = view[take:]
        if len(pending) == CHUNK_BYTES:
            await writer.append(bytes(pending))
            pending.clear()


async def checked_chunks(
    chunks: AsyncIterator[bytes], operation: Operation
) -> AsyncIterator[bytes]:
    while True:
        operation.check_cancelled()
        try:
            chunk = await anext(chunks)
        except StopAsyncIteration:
            return
        if not isinstance(chunk, bytes):
            raise PluginArchiveError("archive_chunk_invalid")
        yield chunk


async def recover_stream(
    sessions: Sessions,
    identity: StreamIdentity,
    admission: ArchiveAdmission,
    *,
    error_code: str = "archive_stream_incomplete",
) -> PayloadReceipt:
    """Finalize committed evidence after the caller fences the expired import lease."""
    with admission.claim(identity) as claim, admission.reserve(0):
        receipt = await finalize_incomplete(sessions, identity, error_code, claimed=claim.retain)
        claim.retain = False
        return receipt


async def finalize_incomplete(
    sessions: Sessions,
    identity: StreamIdentity,
    error_code: str,
    pending: tuple[int, bytes] = (0, b""),
    *,
    claimed: bool,
) -> PayloadReceipt:
    async with sessions.begin() as session:
        # Match the core INSERT guard before scanning any committed chunks.
        await database(session).control(
            session,
            text(
                "SELECT pg_catalog.pg_advisory_xact_lock("
                "pg_catalog.hashtextextended(:stream_id, 1842303))"
            ),
            {"stream_id": identity.id},
        )
        existing = await session.scalar(
            select(PluginPayload).where(PluginPayload.stream_id == identity.id)
        )
        if existing is not None:
            verify_stream_owner(identity, existing)
            return payload_receipt(existing)
        writer = StreamWriter(sessions, identity)
        result = await session.stream_scalars(
            select(PluginPayloadChunk)
            .where(PluginPayloadChunk.stream_id == identity.id)
            .order_by(PluginPayloadChunk.ordinal)
            .execution_options(yield_per=4)
        )
        try:
            async for chunk in result:
                verify_stream_owner(identity, chunk)
                if (
                    chunk.ordinal != writer.ordinal
                    or chunk.size_bytes != len(chunk.body)
                    or chunk.sha256 != sha256(chunk.body).hexdigest()
                ):
                    raise PluginArchiveError("archive_chunk_integrity")
                writer.track(chunk.body)
        finally:
            await result.close()
        if not claimed and not writer.ordinal:
            raise PluginArchiveError("archive_stream_unknown")
        # A commit that reached storage despite cancellation already contains this block.
        ordinal, body = pending
        tail = body if ordinal == writer.ordinal else b""
        return await writer.finish(session, archive_text(error_code, 64), tail)


def verify_stream_owner(identity: StreamIdentity, row: PluginPayload | PluginPayloadChunk) -> None:
    if (row.plugin_id, row.channel) != (identity.plugin_id, identity.channel):
        raise PluginArchiveError("archive_stream_owner")
    if isinstance(row, PluginPayload) and (row.source, row.media_type) != (
        identity.source,
        identity.media_type,
    ):
        raise PluginArchiveError("archive_stream_owner")
