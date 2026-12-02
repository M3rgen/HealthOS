"""Core-owned plugin evidence. Streams finish by appending a receipt, never rewriting bytes."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.plugins import PluginGuardSet


def legacy_link(
    table: str, role: str
) -> tuple[ForeignKeyConstraint, CheckConstraint, CheckConstraint]:
    discriminator = f"legacy_{role}_type"
    return (
        ForeignKeyConstraint(
            ["plugin_id", discriminator, f"legacy_{role}_id"],
            [
                "plugin_legacy_archives.plugin_id",
                "plugin_legacy_archives.evidence_type",
                "plugin_legacy_archives.id",
            ],
            name=f"fk_plugin_{table}_legacy_{role}",
        ),
        CheckConstraint(
            f"legacy_{role}_id IS NULL OR {role}_id IS NULL", name=f"{role}_single_store"
        ),
        CheckConstraint(f"{discriminator} = '{role}'", name=discriminator),
    )


class PluginPayload(Base):
    __tablename__ = "plugin_payloads"
    __table_args__ = (
        UniqueConstraint("plugin_id", "id", name="uq_plugin_payloads_owner"),
        # Every stream keeps its own final receipt, even after an identical failed stream.
        Index(
            "uq_plugin_payloads_body",
            "plugin_id",
            "channel",
            "source",
            "body_sha256",
            unique=True,
            postgresql_where=text("stream_id IS NULL AND complete"),
        ),
        CheckConstraint("body_size >= 0", name="body_size"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    channel: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(128))
    media_type: Mapped[str] = mapped_column(String(128))
    headers: Mapped[dict] = mapped_column(JSON)
    body: Mapped[bytes | None] = mapped_column(LargeBinary)
    body_sha256: Mapped[str] = mapped_column(String(64))
    body_size: Mapped[int] = mapped_column(BigInteger)
    complete: Mapped[bool] = mapped_column(Boolean)
    stream_id: Mapped[str | None] = mapped_column(String(36), unique=True)
    error_code: Mapped[str | None] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PluginPayloadChunk(Base):
    """Chunks can commit before their immutable final payload receipt exists."""

    __tablename__ = "plugin_payload_chunks"
    __table_args__ = (CheckConstraint("ordinal >= 0 AND size_bytes >= 0", name="nonnegative"),)

    stream_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    channel: Mapped[str] = mapped_column(String(64))
    body: Mapped[bytes] = mapped_column(LargeBinary)
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PluginImportOperation(Base):
    __tablename__ = "plugin_import_operations"
    __table_args__ = (
        UniqueConstraint("plugin_id", "id", name="uq_plugin_import_operations_owner"),
        CheckConstraint(
            "status IN ('pending','running','succeeded','failed','incomplete')", name="status"
        ),
        CheckConstraint("bytes_read >= 0 AND records_read >= 0", name="progress"),
        CheckConstraint("admission_key IS NULL OR admission_key = 'active'", name="admission_key"),
        # Retain explicit admission ownership and independently guard omitted/NULL keys.
        UniqueConstraint("plugin_id", "channel", "admission_key"),
        Index(
            "uq_plugin_import_operations_live",
            "plugin_id",
            "channel",
            unique=True,
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    channel: Mapped[str] = mapped_column(String(64))
    admission_key: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[Literal["pending", "running", "succeeded", "failed", "incomplete"]] = (
        mapped_column(String(16))
    )
    lease_owner: Mapped[str | None] = mapped_column(String(36))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bytes_read: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    records_read: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    progress: Mapped[dict] = mapped_column(JSON, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PluginRecord(Base):
    __tablename__ = "plugin_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plugin_id", "payload_id"], ["plugin_payloads.plugin_id", "plugin_payloads.id"]
        ),
        ForeignKeyConstraint(
            ["plugin_id", "import_id"],
            ["plugin_import_operations.plugin_id", "plugin_import_operations.id"],
        ),
        *legacy_link("records", "payload"),
        *legacy_link("records", "import"),
        UniqueConstraint("plugin_id", "id", name="uq_plugin_records_owner"),
        UniqueConstraint("plugin_id", "channel", "kind", "source_key", "content_hash"),
        Index("ix_plugin_records_key", "plugin_id", "channel", "kind", "source_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    channel: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(64))
    source_key: Mapped[str] = mapped_column(String(512))
    content_hash: Mapped[str] = mapped_column(String(64))
    body: Mapped[object] = mapped_column(JSON(none_as_null=False))
    source_name: Mapped[str | None] = mapped_column(String(255))
    device: Mapped[dict | None] = mapped_column(JSON)
    source_start_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_end_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_timezone: Mapped[str | None] = mapped_column(String(128))
    payload_id: Mapped[str | None] = mapped_column(String(36))
    import_id: Mapped[str | None] = mapped_column(String(36))
    legacy_payload_id: Mapped[str | None] = mapped_column(String(36))
    legacy_import_id: Mapped[str | None] = mapped_column(String(36))
    legacy_payload_type: Mapped[str] = mapped_column(String(7), server_default="payload")
    legacy_import_type: Mapped[str] = mapped_column(String(7), server_default="import")
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PluginObservation(Base):
    __tablename__ = "plugin_observations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plugin_id", "payload_id"], ["plugin_payloads.plugin_id", "plugin_payloads.id"]
        ),
        ForeignKeyConstraint(
            ["plugin_id", "import_id"],
            ["plugin_import_operations.plugin_id", "plugin_import_operations.id"],
        ),
        ForeignKeyConstraint(
            ["plugin_id", "record_id"], ["plugin_records.plugin_id", "plugin_records.id"]
        ),
        *legacy_link("observations", "payload"),
        *legacy_link("observations", "import"),
        *legacy_link("observations", "record"),
        CheckConstraint(
            "event IN ('delivery','rejection','source_deleted','source_returned','import_receipt')",
            name="event",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    record_id: Mapped[str | None] = mapped_column(String(36))
    payload_id: Mapped[str | None] = mapped_column(String(36))
    import_id: Mapped[str | None] = mapped_column(String(36))
    legacy_record_id: Mapped[str | None] = mapped_column(String(36))
    legacy_payload_id: Mapped[str | None] = mapped_column(String(36))
    legacy_import_id: Mapped[str | None] = mapped_column(String(36))
    legacy_record_type: Mapped[str] = mapped_column(String(7), server_default="record")
    legacy_payload_type: Mapped[str] = mapped_column(String(7), server_default="payload")
    legacy_import_type: Mapped[str] = mapped_column(String(7), server_default="import")
    event: Mapped[str] = mapped_column(String(32))
    reason_code: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    source_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginLegacyArchive(Base):
    __tablename__ = "plugin_legacy_archives"
    __table_args__ = (
        UniqueConstraint(
            "plugin_id", "evidence_type", "id", name="uq_plugin_legacy_archives_typed_owner"
        ),
        UniqueConstraint("legacy_table", "legacy_pk"),
        UniqueConstraint("plugin_id", "channel", "kind", "source_key", "content_hash"),
        CheckConstraint(
            "evidence_type IN ('payload','import','record','source')", name="evidence_type"
        ),
        CheckConstraint("verified_count >= 0", name="verified_count"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    evidence_type: Mapped[Literal["payload", "import", "record", "source"]] = mapped_column(
        String(7)
    )
    legacy_table: Mapped[str] = mapped_column(String(63))
    legacy_pk: Mapped[str] = mapped_column(String(255))
    channel: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(64))
    source_key: Mapped[str] = mapped_column(String(512))
    content_hash: Mapped[str] = mapped_column(String(64))
    canonical_record_id: Mapped[str] = mapped_column(String(128), unique=True)
    verified_count: Mapped[int] = mapped_column(BigInteger)
    verified_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginWebhookDelivery(Base):
    __tablename__ = "plugin_webhook_deliveries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plugin_id", "payload_id"], ["plugin_payloads.plugin_id", "plugin_payloads.id"]
        ),
        ForeignKeyConstraint(
            ["plugin_id", "import_id"],
            ["plugin_import_operations.plugin_id", "plugin_import_operations.id"],
        ),
    )

    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"), primary_key=True)
    source: Mapped[str] = mapped_column(String(128), primary_key=True)
    delivery_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    payload_id: Mapped[str | None] = mapped_column(String(36))
    import_id: Mapped[str | None] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


GUARDS = PluginGuardSet()
for _table in (
    "plugin_payloads",
    "plugin_payload_chunks",
    "plugin_records",
    "plugin_observations",
    "plugin_legacy_archives",
):
    GUARDS.append_only(_table)

TABLES = (
    Base.metadata.tables[PluginPayload.__tablename__],
    Base.metadata.tables[PluginPayloadChunk.__tablename__],
    Base.metadata.tables[PluginImportOperation.__tablename__],
    Base.metadata.tables[PluginRecord.__tablename__],
    Base.metadata.tables[PluginObservation.__tablename__],
    Base.metadata.tables[PluginLegacyArchive.__tablename__],
    Base.metadata.tables[PluginWebhookDelivery.__tablename__],
)


GUARDS.function_separator = "\nSET search_path TO pg_catalog, pg_temp\n"
GUARDS.functions["healthos_plugin_stream_owner"] = """
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION USING MESSAGE =
            TG_TABLE_NAME || ' keeps every record: ' || TG_OP || ' refused';
    END IF;
    IF NEW.stream_id IS NULL THEN RETURN NEW; END IF;
    IF pg_catalog.current_setting('transaction_isolation')
       NOT IN ('read committed','read uncommitted') THEN
        RAISE EXCEPTION 'Plugin streams require read committed transactions';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(NEW.stream_id, 1842303));
    IF EXISTS (SELECT 1 FROM (SELECT plugin_id,channel FROM public.plugin_payload_chunks
               WHERE stream_id=NEW.stream_id ORDER BY ordinal LIMIT 1) owner
               WHERE plugin_id<>NEW.plugin_id OR channel<>NEW.channel)
       OR EXISTS (SELECT 1 FROM public.plugin_payloads WHERE stream_id=NEW.stream_id
                  AND (plugin_id<>NEW.plugin_id OR channel<>NEW.channel)) THEN
        RAISE EXCEPTION 'Plugin stream ownership mismatch';
    END IF;
    IF TG_TABLE_NAME = 'plugin_payload_chunks'
       AND EXISTS (SELECT 1 FROM public.plugin_payloads WHERE stream_id=NEW.stream_id) THEN
        RAISE EXCEPTION 'Plugin stream already finalized';
    END IF;
    RETURN NEW;
END
"""
for _stream_table in ("plugin_payloads", "plugin_payload_chunks"):
    _name = f"{_stream_table}_append_only"
    GUARDS.pg[_name] = (
        _stream_table,
        f"CREATE TRIGGER {_name} BEFORE INSERT OR UPDATE OR DELETE ON {_stream_table} "
        "FOR EACH ROW EXECUTE FUNCTION public.healthos_plugin_stream_owner()",
    )
    GUARDS.triggers = tuple(
        (table, name, "healthos_plugin_stream_owner" if name == _name else function)
        for table, name, function in GUARDS.triggers
    )
