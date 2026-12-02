"""Additive core plugin state and archive. Historical schemas are independent of models."""

from collections.abc import Iterable

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection
from sqlalchemy.schema import CreateIndex, CreateTable

revision = "20261121_0043"
down_revision = "20261120_0042"
branch_labels = None
depends_on = None

VERSION_LENGTH = 127
TAG_LENGTH = VERSION_LENGTH + 1  # Required v prefix.

NAMING = {
    "pk": "pk_%(table_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
}

IMMUTABLE = (
    "plugin_versions",
    "plugin_audit",
    "plugin_applied_revisions",
    "plugin_event_outbox",
    "plugin_payloads",
    "plugin_payload_chunks",
    "plugin_records",
    "plugin_observations",
    "plugin_legacy_archives",
)
STREAMS = ("plugin_payloads", "plugin_payload_chunks")

# This function is deliberately frozen alongside the DDL.
PG_STREAM_BODY = """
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


def column(
    name: str,
    type_: sa.types.TypeEngine,
    *,
    nullable: bool = False,
    server_default: str | sa.sql.ColumnElement | None = None,
) -> sa.Column:
    return sa.Column(name, type_, nullable=nullable, server_default=server_default)


def timestamp(name: str) -> sa.Column:
    return column(name, sa.DateTime(timezone=True), server_default=sa.func.current_timestamp())


def partial_unique(where: str, name: str, *columns: str) -> sa.Index:
    predicate = sa.text(where)
    return sa.Index(name, *columns, unique=True, postgresql_where=predicate, sqlite_where=predicate)


def length_check(metadata: sa.MetaData, field: str, limit: int) -> sa.CheckConstraint:
    length = "pg_catalog.length" if metadata.schema == "public" else "length"
    return sa.CheckConstraint(f"{length}({field}) <= {limit}", name=f"{field}_length")


def legacy_link(table: str, role: str) -> tuple[sa.schema.SchemaItem, ...]:
    legacy_id = f"legacy_{role}_id"
    discriminator = f"legacy_{role}_type"
    return (
        column(legacy_id, sa.String(36), nullable=True),
        column(discriminator, sa.String(7), server_default=role),
        sa.CheckConstraint(f"{discriminator} = '{role}'", name=discriminator),
        sa.CheckConstraint(
            f"{legacy_id} IS NULL OR {role}_id IS NULL", name=f"{role}_single_store"
        ),
        sa.ForeignKeyConstraint(
            ["plugin_id", discriminator, legacy_id],
            [f"plugin_legacy_archives.{key}" for key in ("plugin_id", "evidence_type", "id")],
            name=f"fk_plugin_{table}_legacy_{role}",
        ),
    )


def lifecycle_tables(metadata: sa.MetaData) -> None:
    sa.Table(
        "installed_plugins",
        metadata,
        column("id", sa.String(33)),
        column("desired_version", sa.String(VERSION_LENGTH), nullable=True),
        column("current_version", sa.String(VERSION_LENGTH), nullable=True),
        column("enabled", sa.Boolean(), server_default=sa.false()),
        column("state", sa.String(24)),
        column("error_code", sa.String(64), nullable=True),
        column("registry_identity", sa.String(1024)),
        column("operation_id", sa.Uuid(as_uuid=False), nullable=True),
        column("generation", sa.BigInteger(), server_default="0"),
        timestamp("created_at"),
        timestamp("updated_at"),
        sa.CheckConstraint("generation >= 0", name="generation"),
        length_check(metadata, "registry_identity", 1024),
        length_check(metadata, "desired_version", VERSION_LENGTH),
        length_check(metadata, "current_version", VERSION_LENGTH),
        sa.CheckConstraint(
            "state IN ('staged','migrating','pending_restart','starting','active',"
            "'disabled','failed','removed')",
            name="state",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    sa.Table(
        "plugin_versions",
        metadata,
        column("plugin_id", sa.String(33)),
        column("version", sa.String(VERSION_LENGTH)),
        column("repository", sa.String(512)),
        column("tag", sa.String(TAG_LENGTH)),
        column("commit", sa.String(40)),
        column("archive_sha256", sa.String(64)),
        column("manifest_sha256", sa.String(64)),
        column("manifest", sa.JSON()),
        column("migrations", sa.JSON()),
        column("publisher", sa.JSON()),
        column("directory_generation", sa.BigInteger()),
        column("checker_version", sa.String(64)),
        column("previous_version", sa.String(VERSION_LENGTH), nullable=True),
        timestamp("created_at"),
        length_check(metadata, "repository", 512),
        length_check(metadata, "version", VERSION_LENGTH),
        length_check(metadata, "tag", TAG_LENGTH),
        length_check(metadata, "previous_version", VERSION_LENGTH),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.ForeignKeyConstraint(
            ["plugin_id", "previous_version"],
            ["plugin_versions.plugin_id", "plugin_versions.version"],
        ),
        sa.PrimaryKeyConstraint("plugin_id", "version"),
    )
    sa.Table(
        "plugin_operations",
        metadata,
        column("id", sa.Uuid(as_uuid=False)),
        column("plugin_id", sa.String(33)),
        column("actor", sa.String(128)),
        column("action", sa.String(16)),
        column("idempotency_key", sa.String(128)),
        column("request_sha256", sa.String(64)),
        column("candidate", sa.JSON()),
        column("before_generation", sa.BigInteger()),
        column("desired_generation", sa.BigInteger()),
        column("stage", sa.String(32)),
        column("status", sa.String(16)),
        column("error_code", sa.String(64), nullable=True),
        column("finished_at", sa.DateTime(timezone=True), nullable=True),
        timestamp("created_at"),
        timestamp("updated_at"),
        sa.CheckConstraint(
            "action IN ('install','update','enable','disable','remove','settings','secret')",
            name="action",
        ),
        sa.CheckConstraint(
            "before_generation >= 0 AND desired_generation >= 0", name="generations"
        ),
        sa.CheckConstraint(
            "status IN ('pending','running','succeeded','failed','cancelled','incomplete')",
            name="status",
        ),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("actor", "action", "plugin_id", "idempotency_key"),
        sa.UniqueConstraint("plugin_id", "id", name="uq_plugin_operations_owner"),
    )
    sa.Table(
        "plugin_audit",
        metadata,
        column("id", sa.String(36)),
        column("operation_id", sa.Uuid(as_uuid=False), nullable=True),
        column("plugin_id", sa.String(33), nullable=True),
        column("actor_category", sa.String(32)),
        column("action", sa.String(32)),
        column("result", sa.String(16)),
        column("version", sa.String(VERSION_LENGTH), nullable=True),
        column("archive_sha256", sa.String(64), nullable=True),
        column("old_state", sa.String(24), nullable=True),
        column("new_state", sa.String(24), nullable=True),
        column("error_code", sa.String(64), nullable=True),
        column("changed_keys", sa.JSON()),
        timestamp("created_at"),
        sa.CheckConstraint("operation_id IS NULL OR plugin_id IS NOT NULL", name="operation_owner"),
        length_check(metadata, "version", VERSION_LENGTH),
        sa.ForeignKeyConstraint(["operation_id"], ["plugin_operations.id"]),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.ForeignKeyConstraint(
            ["plugin_id", "operation_id"], ["plugin_operations.plugin_id", "plugin_operations.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    sa.Table(
        "plugin_settings",
        metadata,
        column("plugin_id", sa.String(33)),
        column("schema_version", sa.Integer()),
        column("values", sa.JSON()),
        column("generation", sa.BigInteger()),
        sa.CheckConstraint("generation >= 0", name="generation"),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.PrimaryKeyConstraint("plugin_id"),
    )
    sa.Table(
        "plugin_activation_slot",
        metadata,
        column("id", sa.Integer()),
        column("operation_id", sa.Uuid(as_uuid=False)),
        column("candidate", sa.JSON()),
        column("boot_generation", sa.BigInteger()),
        column("fencing_token", sa.BigInteger()),
        sa.CheckConstraint("boot_generation >= 0 AND fencing_token > 0", name="generations"),
        sa.CheckConstraint("id = 1", name="singleton"),
        sa.ForeignKeyConstraint(["operation_id"], ["plugin_operations.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("operation_id"),
    )
    sa.Table(
        "plugin_catalog_snapshots",
        metadata,
        column("registry_identity", sa.String(1024)),
        column("generation", sa.BigInteger()),
        column("digest", sa.String(64)),
        column("generated_at", sa.DateTime(timezone=True)),
        column("verified_at", sa.DateTime(timezone=True)),
        column("security_notices", sa.JSON()),
        column("raw", sa.LargeBinary()),
        sa.CheckConstraint("generation > 0", name="generation"),
        length_check(metadata, "registry_identity", 1024),
        sa.PrimaryKeyConstraint("registry_identity"),
    )
    sa.Table(
        "plugin_applied_revisions",
        metadata,
        column("plugin_id", sa.String(33)),
        column("revision", sa.String(32)),
        column("parents", sa.JSON()),
        column("path", sa.String(240)),
        column("sha256", sa.String(64)),
        column("operation_id", sa.Uuid(as_uuid=False)),
        timestamp("applied_at"),
        sa.ForeignKeyConstraint(["operation_id"], ["plugin_operations.id"]),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.ForeignKeyConstraint(
            ["plugin_id", "operation_id"], ["plugin_operations.plugin_id", "plugin_operations.id"]
        ),
        sa.PrimaryKeyConstraint("plugin_id", "revision"),
    )
    sa.Table(
        "plugin_event_outbox",
        metadata,
        column("id", sa.String(36)),
        column("source", sa.String(128)),
        column("window_start", sa.DateTime(timezone=True)),
        column("window_stop", sa.DateTime(timezone=True)),
        column("counts", sa.JSON()),
        timestamp("created_at"),
        sa.PrimaryKeyConstraint("id"),
    )
    sa.Table(
        "plugin_event_deliveries",
        metadata,
        column("event_id", sa.String(36)),
        column("plugin_id", sa.String(33)),
        column("subscriber", sa.String(64)),
        column("status", sa.String(16)),
        column("attempts", sa.Integer(), server_default="0"),
        column("lease_owner", sa.String(36), nullable=True),
        column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        column("error_code", sa.String(64), nullable=True),
        column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("attempts >= 0", name="attempts"),
        sa.ForeignKeyConstraint(["event_id"], ["plugin_event_outbox.id"]),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.PrimaryKeyConstraint("event_id", "plugin_id", "subscriber"),
    )
    sa.Table(
        "plugin_restart_sessions",
        metadata,
        column("session_hash", sa.String(64)),
        column("operation_id", sa.Uuid(as_uuid=False)),
        column("boot_generation", sa.BigInteger()),
        column("armed_at", sa.DateTime(timezone=True)),
        column("deadline", sa.DateTime(timezone=True)),
        column("original_expiry", sa.DateTime(timezone=True)),
        column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("deadline <= original_expiry", name="expiry_cap"),
        sa.CheckConstraint("deadline > armed_at", name="positive_window"),
        sa.ForeignKeyConstraint(["operation_id"], ["plugin_operations.id"]),
        sa.PrimaryKeyConstraint("session_hash"),
        sa.UniqueConstraint("operation_id", "boot_generation"),
    )


def archive_tables(metadata: sa.MetaData) -> None:
    sa.Table(
        "plugin_payloads",
        metadata,
        column("id", sa.String(36)),
        column("plugin_id", sa.String(33)),
        column("channel", sa.String(64)),
        column("source", sa.String(128)),
        column("media_type", sa.String(128)),
        column("headers", sa.JSON()),
        column("body", sa.LargeBinary(), nullable=True),
        column("body_sha256", sa.String(64)),
        column("body_size", sa.BigInteger()),
        column("complete", sa.Boolean()),
        column("stream_id", sa.String(36), nullable=True),
        column("error_code", sa.String(64), nullable=True),
        timestamp("received_at"),
        sa.CheckConstraint("body_size >= 0", name="body_size"),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("plugin_id", "id", name="uq_plugin_payloads_owner"),
        sa.UniqueConstraint("stream_id"),
        partial_unique(
            "stream_id IS NULL AND complete",
            "uq_plugin_payloads_body",
            "plugin_id",
            "channel",
            "source",
            "body_sha256",
        ),
    )
    sa.Table(
        "plugin_payload_chunks",
        metadata,
        column("stream_id", sa.String(36)),
        column("ordinal", sa.Integer()),
        column("plugin_id", sa.String(33)),
        column("channel", sa.String(64)),
        column("body", sa.LargeBinary()),
        column("sha256", sa.String(64)),
        column("size_bytes", sa.BigInteger()),
        timestamp("received_at"),
        sa.CheckConstraint("ordinal >= 0 AND size_bytes >= 0", name="nonnegative"),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.PrimaryKeyConstraint("stream_id", "ordinal"),
    )
    sa.Table(
        "plugin_import_operations",
        metadata,
        column("id", sa.String(36)),
        column("plugin_id", sa.String(33)),
        column("channel", sa.String(64)),
        column("admission_key", sa.String(16), nullable=True),
        column("status", sa.String(16)),
        column("lease_owner", sa.String(36), nullable=True),
        column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        column("bytes_read", sa.BigInteger(), server_default="0"),
        column("records_read", sa.BigInteger(), server_default="0"),
        column("progress", sa.JSON()),
        column("error_code", sa.String(64), nullable=True),
        timestamp("started_at"),
        column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "admission_key IS NULL OR admission_key = 'active'", name="admission_key"
        ),
        sa.CheckConstraint("bytes_read >= 0 AND records_read >= 0", name="progress"),
        sa.CheckConstraint(
            "status IN ('pending','running','succeeded','failed','incomplete')", name="status"
        ),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("plugin_id", "id", name="uq_plugin_import_operations_owner"),
        sa.UniqueConstraint("plugin_id", "channel", "admission_key"),
        partial_unique(
            "status IN ('pending', 'running')",
            "uq_plugin_import_operations_live",
            "plugin_id",
            "channel",
        ),
    )
    sa.Table(
        "plugin_records",
        metadata,
        column("id", sa.String(36)),
        column("plugin_id", sa.String(33)),
        column("channel", sa.String(64)),
        column("kind", sa.String(64)),
        column("source_key", sa.String(512)),
        column("content_hash", sa.String(64)),
        column("body", sa.JSON()),
        column("source_name", sa.String(255), nullable=True),
        column("device", sa.JSON(), nullable=True),
        column("source_start_time", sa.DateTime(timezone=True), nullable=True),
        column("source_end_time", sa.DateTime(timezone=True), nullable=True),
        column("source_timezone", sa.String(128), nullable=True),
        column("payload_id", sa.String(36), nullable=True),
        column("import_id", sa.String(36), nullable=True),
        *legacy_link("records", "payload"),
        *legacy_link("records", "import"),
        timestamp("received_at"),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.ForeignKeyConstraint(
            ["plugin_id", "import_id"],
            ["plugin_import_operations.plugin_id", "plugin_import_operations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["plugin_id", "payload_id"], ["plugin_payloads.plugin_id", "plugin_payloads.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("plugin_id", "id", name="uq_plugin_records_owner"),
        sa.UniqueConstraint("plugin_id", "channel", "kind", "source_key", "content_hash"),
        sa.Index("ix_plugin_records_key", "plugin_id", "channel", "kind", "source_key"),
    )
    sa.Table(
        "plugin_observations",
        metadata,
        column("id", sa.String(36)),
        column("plugin_id", sa.String(33)),
        column("record_id", sa.String(36), nullable=True),
        column("payload_id", sa.String(36), nullable=True),
        column("import_id", sa.String(36), nullable=True),
        column("event", sa.String(32)),
        column("reason_code", sa.String(64), nullable=True),
        column("details", sa.JSON()),
        column("source_deleted_at", sa.DateTime(timezone=True), nullable=True),
        *legacy_link("observations", "payload"),
        *legacy_link("observations", "import"),
        *legacy_link("observations", "record"),
        timestamp("created_at"),
        sa.CheckConstraint(
            "event IN ('delivery','rejection','source_deleted','source_returned','import_receipt')",
            name="event",
        ),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.ForeignKeyConstraint(
            ["plugin_id", "import_id"],
            ["plugin_import_operations.plugin_id", "plugin_import_operations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["plugin_id", "payload_id"], ["plugin_payloads.plugin_id", "plugin_payloads.id"]
        ),
        sa.ForeignKeyConstraint(
            ["plugin_id", "record_id"], ["plugin_records.plugin_id", "plugin_records.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    sa.Table(
        "plugin_legacy_archives",
        metadata,
        column("id", sa.String(36)),
        column("plugin_id", sa.String(33)),
        column("evidence_type", sa.String(7)),
        column("legacy_table", sa.String(63)),
        column("legacy_pk", sa.String(255)),
        column("channel", sa.String(64)),
        column("kind", sa.String(64)),
        column("source_key", sa.String(512)),
        column("content_hash", sa.String(64)),
        column("canonical_record_id", sa.String(128)),
        column("verified_count", sa.BigInteger()),
        column("verified_sha256", sa.String(64)),
        timestamp("created_at"),
        sa.CheckConstraint(
            "evidence_type IN ('payload','import','record','source')", name="evidence_type"
        ),
        sa.CheckConstraint("verified_count >= 0", name="verified_count"),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("canonical_record_id"),
        sa.UniqueConstraint("legacy_table", "legacy_pk"),
        sa.UniqueConstraint("plugin_id", "channel", "kind", "source_key", "content_hash"),
        sa.UniqueConstraint(
            "plugin_id", "evidence_type", "id", name="uq_plugin_legacy_archives_typed_owner"
        ),
    )
    sa.Table(
        "plugin_webhook_deliveries",
        metadata,
        column("plugin_id", sa.String(33)),
        column("source", sa.String(128)),
        column("delivery_id", sa.String(128)),
        column("payload_id", sa.String(36), nullable=True),
        column("import_id", sa.String(36), nullable=True),
        column("status", sa.String(16)),
        column("error_code", sa.String(64), nullable=True),
        timestamp("received_at"),
        sa.ForeignKeyConstraint(["plugin_id"], ["installed_plugins.id"]),
        sa.ForeignKeyConstraint(
            ["plugin_id", "import_id"],
            ["plugin_import_operations.plugin_id", "plugin_import_operations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["plugin_id", "payload_id"], ["plugin_payloads.plugin_id", "plugin_payloads.id"]
        ),
        sa.PrimaryKeyConstraint("plugin_id", "source", "delivery_id"),
    )


def configure_sqlite(connection: Connection) -> None:
    """Apply connection-local SQLite write requirements before a transaction begins."""
    if connection.dialect.name != "sqlite":
        return
    cursor = connection.connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA recursive_triggers = ON")
    finally:
        cursor.close()


def sqlite_guards(tables: Iterable[str]) -> dict[str, tuple[str, str]]:
    """Frozen guard statements, also installed by the SQLite metadata adapter."""
    definitions = {}
    for table in tables:
        for operation in ("UPDATE", "DELETE"):
            name = f"{table}_no_{operation.lower()}"
            definitions[name] = (
                table,
                f"CREATE TRIGGER {name} BEFORE {operation} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{table} keeps every record: {operation} refused'); "
                "END",
            )
        if table in STREAMS:
            name = f"{table}_stream_owner"
            definitions[name] = (
                table,
                f"""CREATE TRIGGER {name} BEFORE INSERT ON {table}
WHEN NEW.stream_id IS NOT NULL AND (
    EXISTS (SELECT 1 FROM (SELECT plugin_id,channel FROM plugin_payload_chunks
            WHERE stream_id=NEW.stream_id ORDER BY ordinal LIMIT 1) owner
            WHERE plugin_id<>NEW.plugin_id OR channel<>NEW.channel)
    OR EXISTS (SELECT 1 FROM plugin_payloads WHERE stream_id=NEW.stream_id
               AND (plugin_id<>NEW.plugin_id OR channel<>NEW.channel)))
BEGIN SELECT RAISE(ABORT, 'Plugin stream ownership mismatch'); END""",
            )
        if table == "plugin_payload_chunks":
            name = "plugin_payload_chunks_stream_closed"
            definitions[name] = (
                table,
                f"""CREATE TRIGGER {name}
BEFORE INSERT ON plugin_payload_chunks
WHEN EXISTS (SELECT 1 FROM plugin_payloads WHERE stream_id=NEW.stream_id
             AND plugin_id=NEW.plugin_id AND channel=NEW.channel)
BEGIN SELECT RAISE(ABORT, 'Plugin stream already finalized'); END""",
            )
    return definitions


def postgresql_guards() -> Iterable[str]:
    yield (
        "CREATE FUNCTION public.healthos_plugin_stream_owner() RETURNS trigger "
        "LANGUAGE plpgsql SET search_path TO pg_catalog, pg_temp AS $$"
        f"{PG_STREAM_BODY}$$"
    )
    for table in IMMUTABLE:
        stream = table in STREAMS
        events = "INSERT OR UPDATE OR DELETE" if stream else "UPDATE OR DELETE"
        function = "healthos_plugin_stream_owner" if stream else "healthos_refuse_change"
        for suffix, event, level, routine in (
            ("append_only", events, "ROW", function),
            ("no_truncate", "TRUNCATE", "STATEMENT", "healthos_refuse_change"),
        ):
            name = f"{table}_{suffix}"
            yield (
                f"CREATE TRIGGER {name} BEFORE {event} ON public.{table} "
                f"FOR EACH {level} EXECUTE FUNCTION public.{routine}()"
            )
            yield f"ALTER TABLE public.{table} ENABLE ALWAYS TRIGGER {name}"


def plugin_metadata(postgresql: bool) -> sa.MetaData:
    metadata = sa.MetaData(schema="public" if postgresql else None, naming_convention=NAMING)
    lifecycle_tables(metadata)
    archive_tables(metadata)
    return metadata


def upgrade() -> None:
    context = op.get_context()
    postgresql = context.dialect.name == "postgresql"
    if context.as_sql and not postgresql:
        op.execute("PRAGMA foreign_keys = ON")
        op.execute("PRAGMA recursive_triggers = ON")
    metadata = plugin_metadata(postgresql)
    for table in metadata.sorted_tables:
        op.execute(CreateTable(table))
        for index in sorted(table.indexes, key=lambda index: str(index.name)):
            op.execute(CreateIndex(index))
    statements = (
        postgresql_guards() if postgresql else (sql for _, sql in sqlite_guards(IMMUTABLE).values())
    )
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("Plugin evidence requires an online downgrade check")
    bind = op.get_bind()
    postgresql = bind.dialect.name == "postgresql"
    # A snapshot taken before the lock must not hide a writer's committed rows.
    if postgresql and (
        bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed"
    ):
        raise RuntimeError("Plugin downgrade requires READ COMMITTED transactions")
    tables = plugin_metadata(postgresql).sorted_tables
    if postgresql:
        targets = ", ".join(table.fullname for table in tables)
        op.execute(f"LOCK TABLE {targets} IN ACCESS EXCLUSIVE MODE")
    else:
        # A no-op write acquires SQLite's writer lock before checking for evidence.
        op.execute("UPDATE installed_plugins SET id = id WHERE 0")
    for table in tables:
        if bind.scalar(sa.select(sa.literal(1)).select_from(table).limit(1)) is not None:
            raise RuntimeError(f"{table.name} holds evidence; downgrade refused")
    for table in reversed(tables):
        op.drop_table(table.name, schema=table.schema)
    if postgresql:
        op.execute("DROP FUNCTION public.healthos_plugin_stream_owner()")
