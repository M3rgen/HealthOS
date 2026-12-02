"""Bind a plugin archive to an authorized normalized identity and its host writer."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256

from sqlalchemy import FromClause, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.plugin_paths import PLUGIN_ID
from app.core.plugin_sdk import resolve_source_binding
from app.core.plugin_types import ArchivedRecord, LegacySourceBinding, ProjectionOutput
from app.core.plugin_validation import projection_text, validate_projection_output
from app.core.providers import DEMO, PROVIDERS
from app.db.dialect import database_operation
from app.models.plugin_archive import PluginLegacyArchive, PluginRecord
from app.models.plugins import InstalledPlugin
from app.services.archive import (
    ArchiveContext,
    LegacyArchive,
    PluginArchiveError,
    replay_query,
    replay_record,
    verify_record_digest,
)

from .plugin_projection import projected_fields, store_output


@dataclass(frozen=True)
class LegacyProjectionIdentity:
    """Labels independently derived by the host adapter from the verified raw record.

    The output selects a part of a record with multiple measurements. An adoption
    callback also receives the retained raw version to prove the existing row's labels.
    """

    key: str  # Local output key, before the reserved prefix.
    source_record_id: str
    source_timezone: str | None = None


type LegacyIdentity = Callable[[ArchivedRecord, ProjectionOutput], LegacyProjectionIdentity]


def normalized_key(binding: LegacySourceBinding, key: str) -> str:
    # Reserve '#' to keep literal keys distinct from digests of long plugin keys.
    if len(binding.key_prefix) + len(key) > 512 or key.startswith("#"):
        return binding.key_prefix + "#" + sha256(key.encode()).hexdigest()
    return binding.key_prefix + key


async def raw_identity(
    session: AsyncSession, binding: LegacySourceBinding, receipt: str, legacy: LegacyArchive | None
) -> tuple[str, str, str]:
    if receipt.startswith("legacy:"):
        if legacy is None:
            raise PluginArchiveError("archive_record_unknown")
        source = await legacy.entry(session, "record", receipt)
        if source is not None:
            # The mapping must still match the retained evidence and its body.
            verify_record_digest(source["body"], source["body_sha256"])
            keys = (source["channel"], source["kind"], source["key"], source["body_sha256"])
            matches = await legacy.record_versions(session, [keys])
            if matches.get(keys) == receipt:
                return keys[:3]
    else:
        source = (
            await session.execute(
                select(PluginRecord.channel, PluginRecord.kind, PluginRecord.source_key).where(
                    PluginRecord.plugin_id == binding.plugin_id, PluginRecord.id == receipt
                )
            )
        ).one_or_none()
        if source is not None:
            return source.channel, source.kind, source.source_key
    raise PluginArchiveError("archive_record_unknown")


def validate_legacy_namespace(
    binding: LegacySourceBinding,
    approved: Mapping[str, LegacySourceBinding],
) -> None:
    if (
        binding.provider in (*PROVIDERS, DEMO)
        or binding.provider.startswith("PLUGIN:")
        or not projection_text(binding.provider, 40)
        or not projection_text(binding.source_code, 128)
        or not projection_text(binding.key_prefix, 128)
        or not binding.key_prefix.endswith(":")
        or binding.key_prefix.split(":")[0]
        in {"plugin", "garmin", "apple", "demo", "fit", "synthetic", "identity"}
    ):
        raise PluginArchiveError("projection_binding")
    for other in approved.values():
        if other.plugin_id != binding.plugin_id and (
            other.provider == binding.provider
            or other.source_code == binding.source_code
            or other.key_prefix.startswith(binding.key_prefix)
            or binding.key_prefix.startswith(other.key_prefix)
        ):
            raise PluginArchiveError("projection_binding")


@database_operation
async def check_projection_snapshot(session: AsyncSession) -> None:
    # The winner is read *after* taking the source lock. Frozen transaction snapshots
    # would still see an older version and could publish additional stale outputs.
    if await session.scalar(text("SHOW transaction_isolation")) not in (
        "read committed",
        "read uncommitted",
    ):
        raise PluginArchiveError("projection_requires_read_committed")


class PluginProjectionWriter:
    def __init__(
        self,
        plugin_id: str,
        *,
        legacy_alias: str | None = None,
        approved: Mapping[str, LegacySourceBinding] | None = None,
        legacy: LegacyArchive | None = None,
        legacy_identity: LegacyIdentity | None = None,
    ):
        self.binding = resolve_source_binding(plugin_id, legacy_alias, approved)
        if PLUGIN_ID.fullmatch(plugin_id) is None:
            raise PluginArchiveError("projection_binding")
        binding = self.binding
        if legacy_alias is not None:
            validate_legacy_namespace(binding, approved or {})
        if (legacy and legacy.binding != binding) or (legacy_identity and legacy_alias is None):
            raise PluginArchiveError("projection_binding")
        self.legacy = legacy
        self.legacy_identity = legacy_identity

    def archive_context(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        context: ArchiveContext | None = None,
        retained_outputs: FromClause | None = None,
    ) -> ArchiveContext:
        """Bind query, daily and write operations to the same source and retained archive."""
        from .plugin_projection_reading import ProjectionReader

        reader = ProjectionReader(sessions, self.binding, self.legacy, retained_outputs)
        return replace(
            context or ArchiveContext(),
            projection_writer=self,
            daily_reader=reader.daily,
            record_reader=reader.query,
        )

    def labels(self, record: ArchivedRecord, output: ProjectionOutput) -> LegacyProjectionIdentity:
        if self.legacy_identity is None:
            return LegacyProjectionIdentity(
                output.key, record["record_id"], record.get("source_timezone")
            )
        labels = self.legacy_identity(record, output)
        if (
            labels.key != output.key
            or not projection_text(labels.source_record_id, 512)
            or (
                labels.source_timezone is not None
                and not projection_text(labels.source_timezone, 128)
            )
        ):
            raise PluginArchiveError("projection_legacy_identity")
        return labels

    async def __call__(
        self, session: AsyncSession, binding: LegacySourceBinding, output: ProjectionOutput
    ) -> None:
        if binding != self.binding:
            raise PluginArchiveError("projection_binding")
        validate_projection_output(output)
        # Serialize source writers before reading the latest raw winner and normalized
        # owner. NO KEY UPDATE is compatible with archive inserts' FK KEY SHARE locks.
        await check_projection_snapshot(session)
        locked = await session.scalar(
            select(InstalledPlugin.id)
            .where(InstalledPlugin.id == binding.plugin_id)
            .with_for_update(key_share=True)
        )
        if locked is None:
            raise PluginArchiveError("projection_binding")
        channel, kind, source_key = await raw_identity(
            session, binding, output.record_id, self.legacy
        )
        winners = replay_query(binding, self.legacy, kind)
        latest = (
            (
                await session.execute(
                    select(winners).where(
                        winners.c.channel == channel, winners.c.source_key == source_key
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        if latest is None:
            raise PluginArchiveError("archive_record_unknown")
        if latest["id"] != output.record_id:
            return
        record, _ = replay_record(latest, binding, kind)
        labels = self.labels(record, output)
        fields, extra = projected_fields(output, record)
        fields["source_timezone"] = labels.source_timezone or record.get("source_timezone")
        metadata = {
            "kind": output.kind,
            "normalized_key": normalized_key(binding, labels.key),
            "plugin_id": binding.plugin_id,
            "provider": binding.provider,
            "source_code": binding.source_code,
            "channel": channel,
            "raw_kind": kind,
            "source_key": source_key,
            "output_key": output.key,
            "record_id": record["record_id"],
            "source_record_id": labels.source_record_id,
            "extra_fields": extra,
        }

        async def historical_label() -> str | None:
            if self.legacy_identity is None or self.legacy is None:
                return None
            if latest["legacy"]:
                return labels.source_record_id
            return await self.retained_label(session, record, output)

        await store_output(session, output, metadata, fields, adopt_source_id=historical_label)

    async def retained_label(
        self, session: AsyncSession, record: ArchivedRecord, output: ProjectionOutput
    ) -> str | None:
        # A new native version may be the first write over a pre-plugin normalized
        # row. Prove its previous identity from the most recent retained source row.
        if self.legacy is None:
            return None
        relation = self.legacy.relations.get("record")
        if relation is None:
            return None
        old = relation.rows.c
        mapping = PluginLegacyArchive
        row = (
            (
                await session.execute(
                    select(relation.rows, mapping.canonical_record_id)
                    .join(mapping, self.legacy.mapping_join("record"))
                    .where(
                        old.channel == record.get("channel", "default"),
                        old.kind == record["kind"],
                        old.key == record["key"],
                        old.channel == mapping.channel,
                        old.kind == mapping.kind,
                        old.key == mapping.source_key,
                        old.body_sha256 == mapping.content_hash,
                    )
                    .order_by(old[relation.key].desc())
                    .limit(1)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        verify_record_digest(row["body"], row["body_sha256"])
        retained: ArchivedRecord = {
            "kind": row["kind"],
            "channel": row["channel"],
            "key": row["key"],
            "body": row["body"],
            "provider": self.binding.provider,
            "source": self.binding.source_code,
            "record_id": row["canonical_record_id"],
            "content_hash": row["body_sha256"],
        }
        if row["source_name"] is not None:
            retained["source_name"] = row["source_name"]
        if row["device"] is not None:
            retained["device"] = {"name": row["device"]}
        return self.labels(retained, output).source_record_id
