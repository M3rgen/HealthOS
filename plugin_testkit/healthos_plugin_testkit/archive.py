"""Small, isolated versioned archive for synthetic API-1 author tests."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.core import plugin_sdk as sdk
from app.core.plugin_validation import ValueBudget, validate_projection_output
from app.services.archive.plugin_records import prepare_record


class SyntheticBatch:
    def __init__(self, archive: SyntheticArchive):
        self.archive = archive
        self.active = True

    def check(self):
        if not self.active:
            raise ValueError("batch_closed")

    async def append_records(self, records: Sequence[sdk.RawRecord]) -> list[sdk.RecordReceipt]:
        self.check()
        if len(records) > 5000:
            raise ValueError("archive_batch_limit")
        budget = ValueBudget()
        receipts = []
        for item in records:
            identity, fields = prepare_record(item, self.archive.plugin_id, None, budget)
            if fields["payload_id"] and fields["payload_id"] not in self.archive._payload_ids:
                raise ValueError("unknown_payload")
            known = self.archive._versions.get(identity)
            if known is not None:
                receipts.append(sdk.RecordReceipt(known, identity[-1], True))
                continue
            rid = str(uuid4())
            self.archive._versions[identity] = rid
            self.archive._latest[identity[:3]] = rid
            self.archive._records[rid] = {
                **deepcopy(item),
                "channel": identity[0],
                "record_id": rid,
                "content_hash": identity[-1],
                "source": self.archive.plugin_id,
                "provider": f"PLUGIN:{self.archive.plugin_id}",
            }
            receipts.append(sdk.RecordReceipt(rid, identity[-1]))
        return receipts

    async def project(self, kind, values, *, record_id, key):
        self.check()
        if record_id not in self.archive._records:
            raise ValueError("unknown_record")
        validate_projection_output(
            sdk.ProjectionOutput(kind=kind, values=values, key=key, record_id=record_id)
        )
        record = self.archive._records[record_id]
        self.archive._projections[(record_id, key, kind)] = {
            "kind": kind,
            "key": key,
            "record_id": record_id,
            "source": self.archive.plugin_id,
            "source_key": record["key"],
            "channel": record["channel"],
            "values": deepcopy(values),
        }


class SyntheticArchive:
    def __init__(self, plugin_id: str):
        self.plugin_id = plugin_id
        self._versions = {}
        self._latest = {}
        self._records = {}
        self._projections = {}
        self._payloads = {}
        self._payload_ids = set()
        self._daily = {}
        self._lock = asyncio.Lock()

    @property
    def records(self):
        return tuple(deepcopy(list(self._records.values())))

    def seed_daily(self, kind: str, rows: Sequence[sdk.DailyRead]):
        self._daily[kind] = deepcopy(list(rows))

    @asynccontextmanager
    async def batch(self, *, transaction=None):
        if transaction is not None:
            raise ValueError("use_test_postgres_for_sql_transactions")
        async with self._lock:
            state = (
                self._versions.copy(),
                self._latest.copy(),
                self._records.copy(),
                self._projections.copy(),
            )
            batch = SyntheticBatch(self)
            try:
                yield batch
            except BaseException:
                self._versions, self._latest, self._records, self._projections = state
                raise
            finally:
                batch.active = False

    async def append_records(self, records):
        async with self.batch() as batch:
            return await batch.append_records(records)

    async def append_payload(
        self,
        body: bytes,
        *,
        media_type: str,
        channel: str = "default",
        headers: Mapping | None = None,
    ):
        digest = hashlib.sha256(body).hexdigest()
        identity = (channel, media_type, digest)
        if identity not in self._payloads:
            rid = str(uuid4())
            self._payloads[identity] = (sdk.PayloadReceipt(rid, digest, len(body)), body)
            self._payload_ids.add(rid)
        return self._payloads[identity][0]

    async def append_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        operation,
        media_type="application/octet-stream",
        channel="default",
    ):
        body = bytearray()
        async for chunk in chunks:
            operation.check_cancelled()
            if len(body) + len(chunk) > 16 * 1024**2:
                raise ValueError("synthetic_fixture_limit")
            body.extend(chunk)
        return await self.append_payload(bytes(body), media_type=media_type, channel=channel)

    async def daily(self, kind, *, window):
        import dataclasses

        zone = ZoneInfo(window.timezone)
        first = window.start.astimezone(zone).date()
        last = (window.stop.astimezone(UTC) - timedelta(microseconds=1)).astimezone(zone).date()
        result = []
        for packet in self._daily.get(kind, []):
            days = {day: values for day, values in packet.days.items() if first <= day <= last}
            if days:
                result.append(dataclasses.replace(packet, days=deepcopy(days)))
        return result

    async def query(self, kind, *, window, limit=50_000):
        rows = []
        for row in self._projections.values():
            if row["kind"] != kind:
                continue
            record = self._records[row["record_id"]]
            version = record["channel"], record["kind"], record["key"]
            winner = self._latest[version]
            stamp = row["values"].get("start_time") or record.get("start_time")
            if winner != row["record_id"] or stamp is None:
                continue
            at = datetime.fromisoformat(stamp)
            if window.start <= at < window.stop:
                rows.append((at, row))
        return [
            deepcopy(row)
            for _, row in sorted(rows, key=lambda item: (item[0], item[1]["record_id"]))[:limit]
        ]

    async def replay(self, kind, *, since, transaction, page_size=5000):
        if type(page_size) is not int or not 1 <= page_size <= 5000:
            raise ValueError("archive_page_limit")
        day = date.fromisoformat(since)
        if day.isoformat() != since:
            raise ValueError("archive_replay_date")
        floor = datetime.combine(day, time.min, UTC)
        page = []
        for (_, raw_kind, _), record_id in sorted(self._latest.items()):
            record = self._records[record_id]
            start = record.get("start_time")
            if raw_kind != kind or start is None or datetime.fromisoformat(start) < floor:
                continue
            page.append(deepcopy(record))
            if len(page) == page_size:
                yield page
                page = []
        if page:
            yield page
