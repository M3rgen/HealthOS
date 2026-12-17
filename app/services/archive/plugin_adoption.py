"""Retain verified external evidence by reference, using a host-authorized source adapter."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import FromClause, String, cast, select, tuple_
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.jsonb import NOT_A_WRITER_BODY
from app.core.plugin_types import LegacySourceBinding, PayloadReceipt
from app.db.dialect import dialect_insert
from app.models.plugin_archive import PluginLegacyArchive

from .plugin_payloads import PluginArchiveError, archive_text

type EvidenceType = Literal["payload", "import", "record", "source"]


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def content_hash(value: Any) -> str:
    return sha256(canonical_json(value).encode()).hexdigest()


def verify_record_digest(body: Any, expected: str) -> None:
    if body is NOT_A_WRITER_BODY:
        raise PluginArchiveError("archive_legacy_record_integrity")
    try:
        digest = content_hash(body)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise PluginArchiveError("archive_legacy_record_integrity") from None
    if digest != expected:
        raise PluginArchiveError("archive_legacy_record_integrity")


@dataclass(frozen=True)
class LegacyRelation:
    """A verified source table and its read-only, SDK-shaped SQL projection."""

    table_name: str
    rows: FromClause
    key: str = "id"


@dataclass(frozen=True)
class VerifiedMapping:
    table_name: str
    legacy_pk: str
    channel: str
    kind: str
    source_key: str
    content_hash: str
    canonical_record_id: str
    verified_count: int
    verified_sha256: str


@dataclass(frozen=True)
class LegacyAdapter:
    """The host supplies this adapter after authorizing the source and verifying its receipt."""

    binding: LegacySourceBinding
    relations: Mapping[EvidenceType, LegacyRelation]
    verified_mappings: Callable[[AsyncSession], AsyncIterator[VerifiedMapping]]


@dataclass(frozen=True)
class LegacyArchive:
    binding: LegacySourceBinding
    relations: Mapping[EvidenceType, LegacyRelation]

    def evidence_table(self, plugin_id: str, role: str) -> str | None:
        if self.binding.plugin_id == plugin_id:
            for evidence_type, relation in self.relations.items():
                if evidence_type == role:
                    return relation.table_name
        return None

    async def entry(
        self, session: AsyncSession, evidence_type: EvidenceType, receipt_id: str
    ) -> RowMapping | None:
        relation = self.relations.get(evidence_type)
        if relation is None:
            return None
        query = (
            select(relation.rows)
            .join(PluginLegacyArchive, self.mapping_join(evidence_type))
            .where(PluginLegacyArchive.canonical_record_id == receipt_id)
        )
        return (await session.execute(query)).mappings().first()

    async def record_versions(
        self, session: AsyncSession, versions: list[tuple[str, str, str, str]]
    ) -> dict[tuple[str, str, str, str], str]:
        relation = self.relations.get("record")
        if relation is None:
            return {}
        mapping = PluginLegacyArchive
        identity = (mapping.channel, mapping.kind, mapping.source_key, mapping.content_hash)
        rows = await session.execute(
            select(*identity, mapping.canonical_record_id)
            .select_from(relation.rows)
            .join(mapping, self.mapping_join("record"))
            .where(
                relation.rows.c.channel == mapping.channel,
                relation.rows.c.kind == mapping.kind,
                relation.rows.c.key == mapping.source_key,
                relation.rows.c.body_sha256 == mapping.content_hash,
                tuple_(*identity).in_(versions),
            )
        )
        return {
            (channel, kind, key, digest): receipt for channel, kind, key, digest, receipt in rows
        }

    def mapping_join(self, evidence_type: EvidenceType):
        relation = self.relations[evidence_type]
        mapping = PluginLegacyArchive
        return (
            (mapping.plugin_id == self.binding.plugin_id)
            & (mapping.evidence_type == evidence_type)
            & (mapping.legacy_table == relation.table_name)
            & (mapping.legacy_pk == cast(relation.rows.c[relation.key], String))
        )

    async def matching_payload(
        self, session: AsyncSession, digest: str, channel: str
    ) -> PayloadReceipt | None:
        relation = self.relations.get("payload")
        if relation is None:
            return None
        columns = relation.rows.c
        mapping = PluginLegacyArchive
        row = (
            await session.execute(
                select(mapping.canonical_record_id, columns.body_size)
                .select_from(relation.rows)
                .join(mapping, self.mapping_join("payload"))
                .where(
                    columns.body_sha256 == digest,
                    columns.channel == channel,
                    mapping.content_hash == digest,
                    mapping.channel == channel,
                )
                .order_by(mapping.canonical_record_id)
                .limit(1)
            )
        ).first()
        return (
            None if row is None else PayloadReceipt(row.canonical_record_id, digest, row.body_size)
        )


def mapping_values(entry: VerifiedMapping, plugin_id: str, evidence_type: EvidenceType) -> dict:
    for value, limit in (
        (entry.legacy_pk, 255),
        (entry.channel, 64),
        (entry.kind, 64),
        (entry.source_key, 512),
        (entry.canonical_record_id, 128),
    ):
        archive_text(value, limit)
    if (
        not entry.canonical_record_id.startswith("legacy:")
        or type(entry.verified_count) is not int
        or not 0 <= entry.verified_count < 2**63
        or not re.fullmatch("[0-9a-f]{64}", entry.content_hash)
        or not re.fullmatch("[0-9a-f]{64}", entry.verified_sha256)
    ):
        raise PluginArchiveError("archive_legacy_mapping_invalid")
    values = asdict(entry)
    values["legacy_table"] = values.pop("table_name")
    return values | {"plugin_id": plugin_id, "evidence_type": evidence_type}


async def retain_mapping(session: AsyncSession, values: dict[str, Any]) -> None:
    target = PluginLegacyArchive
    lookup = select(target).where(
        target.legacy_table == values["legacy_table"], target.legacy_pk == values["legacy_pk"]
    )
    existing = await session.scalar(lookup)
    if existing is None:
        statement = dialect_insert(session, target).on_conflict_do_nothing().returning(target.id)
        if await session.scalar(statement, values | {"id": str(uuid4())}) is not None:
            return
        existing = await session.scalar(lookup)
    if existing is None or any(getattr(existing, name) != value for name, value in values.items()):
        raise PluginArchiveError("archive_legacy_mapping_conflict")


async def adopt_legacy_archive(
    session: AsyncSession, binding: LegacySourceBinding, adapter: LegacyAdapter | None
) -> LegacyArchive | None:
    """Append mappings in the caller's transaction; the adapter owns discovery and verification."""
    if adapter is None:
        return None
    if adapter.binding != binding:
        raise PluginArchiveError("archive_legacy_binding")
    relations = dict(adapter.relations)
    types = {}
    for evidence_type, relation in relations.items():
        name = archive_text(relation.table_name, 63)
        if evidence_type not in {"payload", "import", "record", "source"} or name in types:
            raise PluginArchiveError("archive_legacy_binding")
        types[name] = evidence_type
    async for entry in adapter.verified_mappings(session):
        if entry.table_name not in types:
            raise PluginArchiveError("archive_legacy_binding")
        await retain_mapping(
            session, mapping_values(entry, binding.plugin_id, types[entry.table_name])
        )
    return LegacyArchive(binding, relations)
