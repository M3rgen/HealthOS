"""Commit phone bytes before interpreting them and serialize all Apple record writers."""

from collections.abc import Mapping
from typing import Literal

import anyio.to_thread
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.apple.hae import HaeFormatError, HaeResult, parse_hae
from app.apple.records import HAE
from app.db.conflicts import retry_database_conflicts
from app.db.contracts import TransactionSessions
from app.models.apple import ApplePayload
from app.services.providers import apple_archive, apple_import, apple_normalize

ReceiverResult = Literal["ok", "duplicate", "invalid", "busy"]


async def _parse(body: bytes, headers: Mapping[str, str] | None) -> HaeResult | None:
    try:
        return await anyio.to_thread.run_sync(parse_hae, body, headers)
    except HaeFormatError:
        # The stable outcome is recorded in import history without parser detail.
        return None


async def receive_hae(
    sessions: async_sessionmaker, body: bytes, headers: Mapping[str, str]
) -> ReceiverResult:
    async def store() -> tuple[int, bool]:
        async with sessions.begin() as session:
            payload_id, added = await apple_archive.store_payload(session, body, headers)
            completed = not added and await session.scalar(
                select(apple_archive.has_receiver_receipt(payload_id))
            )
            return payload_id, bool(completed)

    # This transaction only writes the independent, append-only receipt table. A
    # busy importer, parse error or projection rollback cannot undo the receipt.
    payload_id, completed = await retry_database_conflicts(store, retry_primary_key=True)
    if completed:
        return "duplicate"
    async with apple_import.apple_ownership(sessions) as owner:
        if owner is None:
            return "busy"
        return await _process(owner, payload_id, body)


async def replay_pending(sessions: async_sessionmaker) -> dict[str, int]:
    """Process the pending payload IDs visible when replay begins, one transaction per body."""
    counts = {"processed": 0, "invalid": 0}
    async with apple_import.apple_ownership(sessions) as owner:
        if owner is None:
            raise apple_import.ImportBusy("Başka bir Apple Sağlık işlemi sürüyor.")
        async with owner.begin() as session:
            pending = await session.scalars(
                apple_archive.pending_receiver_payloads().order_by(ApplePayload.id)
            )
            payload_ids = pending.all()
        for payload_id in payload_ids:
            result = await _process(owner, payload_id)
            if result == "ok":
                counts["processed"] += 1
            elif result == "invalid":
                counts["invalid"] += 1
    return counts


async def _process(
    owner: TransactionSessions, payload_id: int, body: bytes | None = None
) -> ReceiverResult:
    async def attempt() -> ReceiverResult:
        async with owner.begin() as session:
            if await session.scalar(select(apple_archive.has_receiver_receipt(payload_id))):
                return "duplicate"
            if body is None:
                stored = await session.get_one(ApplePayload, payload_id)
                original_body, headers = stored.body, stored.headers
            else:
                # The incoming body matches by digest. The original headers define identity.
                original_body = body
                headers = await session.scalar(
                    select(ApplePayload.headers).where(ApplePayload.id == payload_id)
                )
            result = await _parse(original_body, headers)
            import_id = await apple_archive.start_import(session, channel=HAE, origin="receiver")
            summary = {"payload_id": payload_id}
            if result is None:
                summary.update(accepted=0, invalid=1, skipped=0, normalization_skipped=0)
                await apple_archive.finish_import(
                    session,
                    import_id,
                    error="format",
                    bytes_read=len(original_body),
                    summary=summary,
                )
                return "invalid"
            new = await apple_archive.write_records(
                session, result.records, payload_id=payload_id, import_id=import_id
            )
            stats = await apple_normalize.normalize_records(session, new)
            summary.update(
                accepted=len(result.records),
                invalid=result.invalid,
                skipped=sum(result.skipped.values()),
                normalization_skipped=stats.skipped,
            )
            await apple_archive.finish_import(
                session,
                import_id,
                records_read=len(result.records),
                records_new=len(new),
                rows_written=stats.inserted + stats.updated,
                bytes_read=len(original_body),
                summary=summary,
            )
            return "ok"

    return await retry_database_conflicts(attempt, retry_primary_key=True)
