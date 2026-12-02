"""Bounded writes of private byte evidence and append-only observations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal, Protocol
from uuid import NAMESPACE_OID, uuid4, uuid5

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_types import JsonObject, PayloadReceipt
from app.core.plugin_validation import ValueBudget, bounded_value, json_equal
from app.db.dialect import dialect_insert
from app.models.plugin_archive import (
    PluginImportOperation,
    PluginLegacyArchive,
    PluginObservation,
    PluginPayload,
    PluginRecord,
)

BYTE_LIMIT = 256 * 1024 * 1024
KEPT_HEADERS = frozenset(
    {
        "automation-name",
        "automation-id",
        "automation-aggregation",
        "automation-period",
        "session-id",
        "content-type",
        "user-agent",
    }
)
type ArchiveEvent = Literal[
    "delivery", "rejection", "source_deleted", "source_returned", "import_receipt"
]


class PluginArchiveError(ValueError):
    """The message is a value-free code suitable for host error handling."""


def archive_text(value: str, limit: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit or "\x00" in value:
        raise PluginArchiveError("archive_text_invalid")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise PluginArchiveError("archive_text_invalid") from None
    return value


def archive_receipt_id(value: str | None) -> str | None:
    if value is None:
        return None
    limit = 128 if isinstance(value, str) and value.startswith("legacy:") else 36
    return archive_text(value, limit)


def archive_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    kept = {}
    for name, value in (headers or {}).items():
        name = name.lower()
        if name in KEPT_HEADERS:
            clipped = value[:255]
            if clipped:
                archive_text(clipped, 255)
            kept[name] = clipped
    return kept


def payload_receipt(row: PluginPayload) -> PayloadReceipt:
    return PayloadReceipt(row.id, row.body_sha256, row.body_size, row.complete)


@dataclass(frozen=True)
class PayloadMetadata:
    media_type: str
    channel: str
    headers: Mapping[str, str] | None

    def __post_init__(self) -> None:
        archive_text(self.media_type, 128)
        archive_text(self.channel, 64)


async def store_payload(
    session: AsyncSession,
    plugin_id: str,
    source: str,
    body: bytes,
    metadata: PayloadMetadata,
) -> PayloadReceipt:
    if not isinstance(body, bytes) or len(body) > BYTE_LIMIT:
        raise PluginArchiveError("archive_body_limit")
    channel = metadata.channel
    digest = sha256(body).hexdigest()
    row = PluginPayload(
        id=str(uuid4()),
        plugin_id=plugin_id,
        source=archive_text(source, 128),
        channel=channel,
        media_type=metadata.media_type,
        headers=archive_headers(metadata.headers),
        body=body,
        body_sha256=digest,
        body_size=len(body),
        complete=True,
    )
    lookup = select(PluginPayload.id, PluginPayload.body_size).where(
        PluginPayload.plugin_id == plugin_id,
        PluginPayload.source == source,
        PluginPayload.channel == channel,
        PluginPayload.body_sha256 == digest,
        PluginPayload.complete.is_(True),
        PluginPayload.stream_id.is_(None),
    )
    existing = (await session.execute(lookup)).first()
    if existing is None:
        statement = dialect_insert(session, PluginPayload).on_conflict_do_nothing()
        inserted = await session.scalar(
            statement.returning(PluginPayload.id),
            {
                "id": row.id,
                "plugin_id": row.plugin_id,
                "source": row.source,
                "channel": row.channel,
                "media_type": row.media_type,
                "headers": row.headers,
                "body": row.body,
                "body_sha256": row.body_sha256,
                "body_size": row.body_size,
                "complete": True,
            },
        )
        if inserted is not None:
            return payload_receipt(row)
        existing = (await session.execute(lookup)).first()
    if existing is None:
        raise PluginArchiveError("archive_payload_conflict")
    return PayloadReceipt(existing.id, digest, existing.body_size)


@dataclass(frozen=True)
class Observation:
    record_id: str | None = None
    payload_id: str | None = None
    import_id: str | None = None
    reason_code: str | None = None
    details: JsonObject | None = None
    key: str | None = None
    source_deleted_at: datetime | None = None


class BoundEvidenceTables(Protocol):
    def evidence_table(self, plugin_id: str, role: str) -> str | None: ...


async def evidence_references(
    session: AsyncSession,
    plugin_id: str,
    field: str,
    receipts: set[str],
    legacy: BoundEvidenceTables | None,
) -> dict[str, tuple[str, str]]:
    """Resolve one batch by owner and type; its native and adopted IDs have distinct namespaces."""
    references = {}
    adopted = {receipt for receipt in receipts if receipt.startswith("legacy:")}
    native_ids = receipts - adopted
    if adopted:
        evidence_type = field.removesuffix("_id")
        table_name = legacy.evidence_table(plugin_id, evidence_type) if legacy is not None else None
        if table_name is None:
            raise PluginArchiveError("archive_legacy_reference")
        mapping = PluginLegacyArchive
        matches = await session.execute(
            select(mapping.canonical_record_id, mapping.id, mapping.channel).where(
                mapping.plugin_id == plugin_id,
                mapping.evidence_type == evidence_type,
                mapping.legacy_table == table_name,
                mapping.canonical_record_id.in_(sorted(adopted)),
            )
        )
        references.update({receipt: (identity, channel) for receipt, identity, channel in matches})
    if native_ids:
        native = {
            "payload_id": PluginPayload,
            "import_id": PluginImportOperation,
            "record_id": PluginRecord,
        }[field]
        matches = await session.execute(
            select(native.id, native.channel).where(
                native.plugin_id == plugin_id, native.id.in_(sorted(native_ids))
            )
        )
        references.update({identity: (identity, channel) for identity, channel in matches})
    return references


def evidence_link(
    field: str,
    receipt_id: str | None,
    references: Mapping[str, tuple[str, str]],
    channel: str | None,
) -> dict[str, str | None]:
    legacy_field = f"legacy_{field}"
    links: dict[str, str | None] = {field: None, legacy_field: None}
    if receipt_id is None:
        return links
    adopted = receipt_id.startswith("legacy:")
    row = references.get(receipt_id)
    if row is None or (channel is not None and row[1] != channel):
        raise PluginArchiveError("archive_legacy_reference" if adopted else "archive_reference")
    links[legacy_field if adopted else field] = row[0]
    return links


async def append_observation(
    session: AsyncSession,
    plugin_id: str,
    event: ArchiveEvent,
    observation: Observation | None = None,
    *,
    legacy: BoundEvidenceTables | None = None,
) -> str:
    observation = observation or Observation()
    source_deleted_at = observation.source_deleted_at
    reason_code = observation.reason_code
    if (event == "source_deleted") != (source_deleted_at is not None):
        raise PluginArchiveError("archive_deletion_timestamp")
    if source_deleted_at is not None and source_deleted_at.utcoffset() is None:
        raise PluginArchiveError("archive_deletion_timestamp")
    if reason_code is not None:
        archive_text(reason_code, 64)
        if not reason_code.isascii() or not reason_code.replace("_", "").isalnum():
            raise PluginArchiveError("archive_reason_code")
    bounded_value(observation.details or {}, postgres=True, budget=ValueBudget())
    links = {}
    for field, receipt_id in (
        ("record_id", observation.record_id),
        ("payload_id", observation.payload_id),
        ("import_id", observation.import_id),
    ):
        receipt_id = archive_receipt_id(receipt_id)
        references = await evidence_references(
            session, plugin_id, field, {receipt_id} if receipt_id else set(), legacy
        )
        links.update(evidence_link(field, receipt_id, references, None))
    values = {
        "plugin_id": plugin_id,
        **links,
        "event": event,
        "reason_code": reason_code,
        "details": observation.details or {},
        "source_deleted_at": source_deleted_at,
    }
    if observation.key is None:
        identity = str(uuid4())
        await session.execute(insert(PluginObservation).values(values | {"id": identity}))
        return identity

    key = archive_text(observation.key, 512)
    identity = str(uuid5(NAMESPACE_OID, f"healthos:archive:{plugin_id}:{event}:{key}"))
    existing = await session.get(PluginObservation, identity)
    if existing is None:
        statement = (
            dialect_insert(session, PluginObservation)
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(PluginObservation.id)
        )
        if await session.scalar(statement, values | {"id": identity}) is not None:
            return identity
        existing = await session.get(PluginObservation, identity)
    if existing is None or not same_observation(existing, values):
        raise PluginArchiveError("archive_observation_conflict")
    return identity


def same_observation(row: PluginObservation, values: dict) -> bool:
    for key, value in values.items():
        stored = getattr(row, key)
        if key == "source_deleted_at" and isinstance(stored, datetime) and stored.tzinfo is None:
            stored = stored.replace(tzinfo=UTC)
        equal = json_equal(stored, value) if key == "details" else stored == value
        if not equal:
            return False
    return True
