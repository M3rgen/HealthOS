"""Local transaction proxies containing only CALL-bound handle IDs."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager

from app.core import plugin_sdk as sdk
from app.core.plugin_byte_stream import IMPORT_LIMIT
from app.core.plugin_sdk_protocol import SdkError
from app.core.plugin_sdk_schema import Op
from app.core.plugin_types import ArchivedRecord, RawRecord, RecordReceipt
from app.plugin_sdk_remote_transport import Remote


def _can_close(remote: Remote) -> bool:
    task = asyncio.current_task()
    return remote.is_active() and task is not None and not task.cancelling()


class RemoteTransaction:
    def __init__(self, remote: Remote, ident: int):
        self.remote = remote
        self.ident = ident
        self.active = True

    async def execute(
        self, statement: str, parameters: Mapping[str, sdk.JsonValue]
    ) -> sdk.SqlResult:
        if not self.active:
            raise sdk.SqlError("transaction_closed")
        async with self.remote.database():
            return await self.remote.request(
                Op.TX_EXECUTE, self.ident, statement=statement, parameters=parameters
            )


class RemoteDatabase:
    def __init__(self, remote: Remote):
        self.remote = remote

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[RemoteTransaction]:
        async with self.remote.database():
            tx = RemoteTransaction(self.remote, await self.remote.request(Op.TX_OPEN))
        ok = False
        try:
            yield tx
            ok = True
        finally:
            tx.active = False
            if _can_close(self.remote):
                async with self.remote.database():
                    await self.remote.request(Op.TX_END, tx.ident, ok=ok)


class RemoteBatch:
    def __init__(self, remote: Remote, ident: int):
        self.remote = remote
        self.ident = ident
        self.active = True

    def _check(self) -> None:
        if not self.active:
            raise SdkError("invalid_plugin_transaction")

    async def append_records(self, records: Sequence[RawRecord]) -> Sequence[RecordReceipt]:
        self._check()
        async with self.remote.database():
            return await self.remote.request(Op.BATCH_APPEND, self.ident, records=records)

    async def project(
        self, kind: sdk.ProjectionKind, values: sdk.ProjectionValues, *, record_id: str, key: str
    ) -> None:
        self._check()
        async with self.remote.database():
            await self.remote.request(
                Op.BATCH_PROJECT, self.ident, kind=kind, values=values, record_id=record_id, key=key
            )


class RemoteArchive:
    def __init__(self, remote: Remote, body: bytes):
        self.remote = remote
        self.body = body

    def _tx(self, transaction: sdk.Transaction) -> int:
        if (
            not isinstance(transaction, RemoteTransaction)
            or transaction.remote is not self.remote
            or not transaction.active
        ):
            raise SdkError("invalid_plugin_transaction")
        return transaction.ident

    async def append_payload(
        self,
        body: bytes,
        *,
        media_type: str,
        channel: str = "default",
        headers: Mapping[str, str] | None = None,
    ) -> sdk.PayloadReceipt:
        async with self.remote.database():
            return await self.remote.append_payload(
                None if body is self.body else body,
                media_type=media_type,
                channel=channel,
                headers=headers,
            )

    async def append_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        operation: sdk.Operation,
        media_type: str = "application/octet-stream",
        channel: str = "default",
    ) -> sdk.PayloadReceipt:
        if getattr(operation, "remote", None) is not self.remote:
            raise SdkError("archive_stream_owner")
        async with self.remote.database():
            return await self.remote.send_bytes(
                Op.ARCHIVE_STREAM, chunks, IMPORT_LIMIT, media_type=media_type, channel=channel
            )

    async def append_records(self, records: Sequence[RawRecord]) -> Sequence[RecordReceipt]:
        async with self.remote.database():
            return await self.remote.request(Op.ARCHIVE_RECORDS, records=records)

    @asynccontextmanager
    async def batch(
        self, *, transaction: sdk.Transaction | None = None
    ) -> AsyncIterator[RemoteBatch]:
        parent = None if transaction is None else self._tx(transaction)
        async with self.remote.database():
            batch = RemoteBatch(
                self.remote, await self.remote.request(Op.BATCH_OPEN, transaction=parent)
            )
        ok = False
        try:
            yield batch
            ok = True
        finally:
            batch.active = False
            if _can_close(self.remote):
                async with self.remote.database():
                    await self.remote.request(Op.BATCH_END, batch.ident, ok=ok)

    async def replay(
        self, kind: str, *, since: str, transaction: sdk.Transaction, page_size: int = 5000
    ) -> AsyncIterator[Sequence[ArchivedRecord]]:
        parent = self._tx(transaction)
        async with self.remote.database():
            ident = await self.remote.request(
                Op.REPLAY_OPEN, kind=kind, since=since, transaction=parent, page_size=page_size
            )
        try:
            while True:
                async with self.remote.database():
                    page = await self.remote.request(Op.REPLAY_NEXT, ident)
                if page is None:
                    return
                yield page
        finally:
            if _can_close(self.remote):
                async with self.remote.database():
                    await self.remote.request(Op.REPLAY_CLOSE, ident)

    async def daily(self, kind: str, *, window: sdk.ReadWindow) -> Sequence[sdk.DailyRead]:
        return await self.remote.request(Op.ARCHIVE_DAILY, kind=kind, window=window)

    async def query(
        self, kind: str, *, window: sdk.ReadWindow, limit: int = 50_000
    ) -> Sequence[sdk.JsonObject]:
        return await self.remote.request(Op.ARCHIVE_QUERY, kind=kind, window=window, limit=limit)
