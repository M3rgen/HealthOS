"""Stream Apple exports and commit raw records, projections and progress together."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterable, AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TypedDict

import anyio.to_thread
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.apple.export_xml import ExportFormatError
from app.apple.export_zip import ExportTooLarge
from app.apple.records import EXPORT, AppleRecord
from app.apple.upload import ExportUpload
from app.core.ingestion_stats import NormalizeStats
from app.core.logging import event
from app.db.conflicts import retry_database_conflicts
from app.db.contracts import OwnershipLost, TransactionSessions
from app.db.ownership import run_ownership
from app.db.postgres import APPLE_NAMESPACE
from app.models.apple import AppleImport
from app.schemas.apple import AppleImportRow
from app.services.providers import apple_archive, apple_normalize, apple_packages
from app.services.providers.apple_import_status import (
    CLI,
    IMPORT_ERRORS,
    UPLOAD,
    display_filename,
    import_row,
)

logger = logging.getLogger(__name__)
BATCH_RECORDS = 2000
MAX_RECORDS = 10_000_000


class AppleImportError(Exception):
    status = 500


class ImportBusy(AppleImportError):
    status = 409


class ImportRejected(AppleImportError):
    status = 400


class ImportInterrupted(AppleImportError):
    status = 400


class ImportTooLarge(AppleImportError):
    status = 413


@asynccontextmanager
async def apple_ownership(
    sessions: async_sessionmaker,
) -> AsyncIterator[TransactionSessions | None]:
    # The same key fences file imports, phone processing and CLI replay. Transactions use the lock's
    # connection, which is discarded on exit and never reconnects to continue an old run.
    async with run_ownership(sessions, EXPORT, wait=False, namespace=APPLE_NAMESPACE) as owner:
        yield owner


async def _close_interrupted(session: AsyncSession) -> None:
    now = datetime.now(UTC)
    await session.execute(
        update(AppleImport)
        .where(
            AppleImport.channel == EXPORT,
            AppleImport.origin.in_((UPLOAD, CLI)),
            AppleImport.status == apple_archive.RUNNING,
        )
        .values(
            status=apple_archive.FAILED,
            finished_at=now,
            updated_at=now,
            error="interrupted",
        )
    )


async def recover_interrupted(sessions: async_sessionmaker) -> None:
    """Close abandoned exports at startup, leaving another process's active export alone."""
    async with apple_ownership(sessions) as owner:
        if owner is None:
            return

        async def attempt() -> None:
            async with owner.begin() as session:
                await _close_interrupted(session)

        await retry_database_conflicts(attempt)


async def _start(owner: TransactionSessions, origin: str, filename: str | None) -> int:
    async def attempt() -> int:
        async with owner.begin() as session:
            await _close_interrupted(session)
            return await apple_archive.start_import(
                session, channel=EXPORT, origin=origin, filename=display_filename(filename)
            )

    return await retry_database_conflicts(attempt, retry_primary_key=True)


class ImportCounters(TypedDict):
    bytes_read: int
    records_read: int
    records_new: int
    rows_written: int


@dataclass
class Progress:
    import_id: int
    bytes_read: int = 0
    records_read: int = 0
    records_new: int = 0
    rows_written: int = 0
    normalize: NormalizeStats = field(default_factory=NormalizeStats)

    def counters(self) -> ImportCounters:
        return {
            "bytes_read": self.bytes_read,
            "records_read": self.records_read,
            "records_new": self.records_new,
            "rows_written": self.rows_written,
        }


async def _archive_batch(
    owner: TransactionSessions, batch: list[AppleRecord], progress: Progress, source: ExportUpload
) -> None:
    async def attempt() -> tuple[int, NormalizeStats]:
        async with owner.begin() as session:
            new = await apple_archive.write_records(session, batch, import_id=progress.import_id)
            stats = await apple_normalize.normalize_records(session, new)
            await apple_archive.update_import(
                session,
                progress.import_id,
                bytes_read=progress.bytes_read,
                records_read=progress.records_read + len(batch),
                records_new=progress.records_new + len(new),
                rows_written=progress.rows_written + stats.inserted + stats.updated,
                export_date=source.export_date,
                summary={"format": source.format, "xml_bytes": source.xml_bytes},
            )
        return len(new), stats

    # A failed commit rolls back the whole batch, including its source counters. Keep the
    # exact same records for the next attempt, and only advance in-memory counters on commit.
    added, stats = await retry_database_conflicts(attempt, retry_primary_key=True)
    progress.records_read += len(batch)
    progress.records_new += added
    progress.rows_written += stats.inserted + stats.updated
    progress.normalize.add(stats)


async def _read_export(
    owner: TransactionSessions,
    chunks: AsyncIterable[bytes],
    source: ExportUpload,
    progress: Progress,
    max_bytes: int,
) -> None:
    pending: list[AppleRecord] = []

    async def drain(parts: Iterator[list[AppleRecord]]) -> None:
        # Advance the parser by one bounded XML piece off the event loop, including for ZIP.
        while (records := await anyio.to_thread.run_sync(next, parts, None)) is not None:
            if progress.records_read + len(pending) + len(records) > MAX_RECORDS:
                raise ImportTooLarge("Dışa aktarma kayıt sayısı sınırını aşıyor.")
            pending.extend(records)
            while len(pending) >= BATCH_RECORDS:
                await _archive_batch(owner, pending[:BATCH_RECORDS], progress, source)
                del pending[:BATCH_RECORDS]

    async for chunk in chunks:
        if progress.bytes_read + len(chunk) > max_bytes:
            raise ImportTooLarge("Dosya yükleme boyutu sınırını aşıyor.")
        if chunk:
            progress.bytes_read += len(chunk)
            await drain(source.iter_feed(chunk))
    await drain(source.iter_close())
    if pending:
        await _archive_batch(owner, pending, progress, source)


async def _finish(
    owner: TransactionSessions, progress: Progress, source: ExportUpload, error: str | None = None
) -> AppleImportRow:
    package = await anyio.to_thread.run_sync(source.package_summary)

    async def attempt() -> tuple[AppleImportRow, bool]:
        async with owner.begin() as session:
            row = await session.get_one(AppleImport, progress.import_id)
            if row.status != apple_archive.RUNNING:
                views = await apple_packages.package_views(session, [row.id])
                return import_row(row, views.get(row.id)), False
            await apple_archive.finish_import(
                session,
                progress.import_id,
                error=error,
                **progress.counters(),
                export_date=source.export_date,
                summary={
                    "format": source.format,
                    "member": display_filename(source.member_name),
                    "xml_bytes": source.xml_bytes,
                    "counts": source.counts,
                    "skipped": sum(source.skipped.values()),
                    "normalize": progress.normalize.as_dict(),
                },
            )
            package_view = None
            package_failed = False
            if package is not None:
                try:
                    async with session.begin_nested():
                        await apple_packages.record_package(
                            session, progress.import_id, package, source.skipped
                        )
                        views = await apple_packages.package_views(session, [progress.import_id])
                        package_view = views[progress.import_id]
                except Exception:  # noqa: BLE001 - optional metadata must not strand the receipt
                    package_view = None
                    package_failed = True
            await session.refresh(row)
            return import_row(row, package_view), package_failed

    result, package_failed = await retry_database_conflicts(attempt)
    if package_failed:
        event(logger, "APPLE_PACKAGE_NOT_RECORDED", import_id=progress.import_id)
    if error is not None:
        event(logger, "APPLE_IMPORT_FAILED", import_id=progress.import_id, reason=error)
    return result


async def _import_owned(
    owner: TransactionSessions,
    chunks: AsyncIterable[bytes],
    *,
    origin: str,
    filename: str | None,
    max_bytes: int,
    max_uncompressed: int,
) -> AppleImportRow:
    source = ExportUpload(max_uncompressed)
    progress = Progress(await _start(owner, origin, filename))
    error = "unexpected"
    try:
        event(logger, "APPLE_IMPORT_STARTED", import_id=progress.import_id, origin=origin)
        await _read_export(owner, chunks, source, progress, max_bytes)
        result = await _finish(owner, progress, source)
        error = None
    except ExportTooLarge as exc:
        error = exc.reason
        raise ImportTooLarge(IMPORT_ERRORS[exc.reason]) from exc
    except ExportFormatError as exc:
        error = "format"
        raise ImportRejected(IMPORT_ERRORS["format"]) from exc
    except ImportTooLarge:
        error = "limit"
        raise
    except (ImportInterrupted, asyncio.CancelledError):
        error = "interrupted"
        raise
    except SQLAlchemyError:
        error = "archive_unavailable"
        raise
    except OwnershipLost:
        # Recovery under a fresh owner will close the receipt.
        error = None
        raise
    finally:
        if error is not None:
            with anyio.CancelScope(shield=True):
                await _finish(owner, progress, source, error)
    event(logger, "APPLE_IMPORT_FINISHED", import_id=progress.import_id, **progress.counters())
    return result


async def import_stream(
    sessions: async_sessionmaker,
    chunks: AsyncIterable[bytes],
    *,
    origin: str,
    filename: str | None,
    max_bytes: int,
    max_uncompressed: int,
) -> AppleImportRow:
    """Read a file once. Successful batches survive interruption and can be replayed safely."""
    async with apple_ownership(sessions) as owner:
        if owner is None:
            raise ImportBusy("Başka bir Apple Sağlık işlemi sürüyor.")
        return await _import_owned(
            owner,
            chunks,
            origin=origin,
            filename=filename,
            max_bytes=max_bytes,
            max_uncompressed=max_uncompressed,
        )


async def normalize_existing(
    sessions: async_sessionmaker, since: datetime | None
) -> NormalizeStats:
    """Replay the archive under the same ownership as an upload."""

    async with apple_ownership(sessions) as owner:
        if owner is None:
            raise ImportBusy("Başka bir Apple Sağlık işlemi sürüyor.")

        async def attempt() -> NormalizeStats:
            async with owner.begin() as session:
                return await apple_normalize.normalize_archive(session, since=since)

        return await retry_database_conflicts(attempt, retry_primary_key=True)
