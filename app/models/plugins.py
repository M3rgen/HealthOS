"""Core-owned plugin lifecycle state; immutable release, audit and revision evidence."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime

from sqlalchemy import (
    CHAR,
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    CheckFirst,
    Connection,
    DateTime,
    Engine,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    UniqueConstraint,
    Uuid,
    false,
    func,
    text,
)
from sqlalchemy.engine.mock import MockConnection
from sqlalchemy.orm import Mapped, mapped_column, validates

from app.core.plugin_types import OperationAction, OperationStatus, PluginState
from app.core.plugin_versions import MAX_PLUGIN_VERSION_LENGTH
from app.db.base import Base, TimestampMixin
from app.db.dialect import for_bind, for_dialect
from app.db.guards import GuardSet

_TAG_LENGTH = MAX_PLUGIN_VERSION_LENGTH + 1  # Required v prefix.


class InstalledPlugin(TimestampMixin, Base):
    __tablename__ = "installed_plugins"
    __table_args__ = (
        CheckConstraint("length(registry_identity) <= 1024", name="registry_identity_length"),
        CheckConstraint(
            f"length(desired_version) <= {MAX_PLUGIN_VERSION_LENGTH}", name="desired_version_length"
        ),
        CheckConstraint(
            f"length(current_version) <= {MAX_PLUGIN_VERSION_LENGTH}", name="current_version_length"
        ),
        CheckConstraint("generation >= 0", name="generation"),
        CheckConstraint(
            "state IN ('staged','migrating','pending_restart','starting','active',"
            "'disabled','failed','removed')",
            name="state",
        ),
    )

    id: Mapped[str] = mapped_column(String(33), primary_key=True)
    desired_version: Mapped[str | None] = mapped_column(String(MAX_PLUGIN_VERSION_LENGTH))
    current_version: Mapped[str | None] = mapped_column(String(MAX_PLUGIN_VERSION_LENGTH))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    state: Mapped[PluginState] = mapped_column(String(24), default="staged")
    error_code: Mapped[str | None] = mapped_column(String(64))
    registry_identity: Mapped[str] = mapped_column(String(1024))
    operation_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    generation: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")

    @validates("registry_identity")
    def validate_registry_identity(self, key: str, value: str) -> str:
        if len(value) > 1024:
            raise ValueError("Registry identity exceeds storage limit")
        return value


class PluginVersion(Base):
    __tablename__ = "plugin_versions"
    __table_args__ = (
        CheckConstraint("length(repository) <= 512", name="repository_length"),
        CheckConstraint(f"length(version) <= {MAX_PLUGIN_VERSION_LENGTH}", name="version_length"),
        CheckConstraint(f"length(tag) <= {_TAG_LENGTH}", name="tag_length"),
        CheckConstraint(
            f"length(previous_version) <= {MAX_PLUGIN_VERSION_LENGTH}",
            name="previous_version_length",
        ),
        ForeignKeyConstraint(
            ["plugin_id", "previous_version"],
            ["plugin_versions.plugin_id", "plugin_versions.version"],
        ),
    )

    @validates("repository")
    def validate_repository(self, key: str, value: str) -> str:
        if len(value) > 512:
            raise ValueError("Repository exceeds storage limit")
        return value

    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"), primary_key=True)
    version: Mapped[str] = mapped_column(String(MAX_PLUGIN_VERSION_LENGTH), primary_key=True)
    repository: Mapped[str] = mapped_column(String(512))
    tag: Mapped[str] = mapped_column(String(_TAG_LENGTH))
    commit: Mapped[str] = mapped_column(String(40))
    archive_sha256: Mapped[str] = mapped_column(String(64))
    manifest_sha256: Mapped[str] = mapped_column(String(64))
    manifest: Mapped[dict] = mapped_column(JSON)
    migrations: Mapped[list] = mapped_column(JSON)
    publisher: Mapped[dict] = mapped_column(JSON)
    directory_generation: Mapped[int] = mapped_column(BigInteger)
    checker_version: Mapped[str] = mapped_column(String(64))
    previous_version: Mapped[str | None] = mapped_column(String(MAX_PLUGIN_VERSION_LENGTH))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginOperation(TimestampMixin, Base):
    __tablename__ = "plugin_operations"
    __table_args__ = (
        UniqueConstraint("plugin_id", "id", name="uq_plugin_operations_owner"),
        UniqueConstraint("actor", "action", "plugin_id", "idempotency_key"),
        CheckConstraint("before_generation >= 0 AND desired_generation >= 0", name="generations"),
        CheckConstraint(
            "action IN ('install','update','enable','disable','remove','settings','secret')",
            name="action",
        ),
        CheckConstraint(
            "status IN ('pending','running','succeeded','failed','cancelled','incomplete')",
            name="status",
        ),
    )

    id: Mapped[str] = mapped_column(Uuid(as_uuid=False), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    actor: Mapped[str] = mapped_column(String(128))
    action: Mapped[OperationAction] = mapped_column(String(16))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_sha256: Mapped[str] = mapped_column(String(64))
    candidate: Mapped[dict] = mapped_column(JSON)
    before_generation: Mapped[int] = mapped_column(BigInteger)
    desired_generation: Mapped[int] = mapped_column(BigInteger)
    stage: Mapped[str] = mapped_column(String(32))
    status: Mapped[OperationStatus] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PluginAudit(Base):
    __tablename__ = "plugin_audit"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plugin_id", "operation_id"], ["plugin_operations.plugin_id", "plugin_operations.id"]
        ),
        CheckConstraint("operation_id IS NULL OR plugin_id IS NOT NULL", name="operation_owner"),
        CheckConstraint(f"length(version) <= {MAX_PLUGIN_VERSION_LENGTH}", name="version_length"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    operation_id: Mapped[str | None] = mapped_column(ForeignKey("plugin_operations.id"))
    plugin_id: Mapped[str | None] = mapped_column(ForeignKey("installed_plugins.id"))
    actor_category: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(32))
    result: Mapped[str] = mapped_column(String(16))
    version: Mapped[str | None] = mapped_column(String(MAX_PLUGIN_VERSION_LENGTH))
    archive_sha256: Mapped[str | None] = mapped_column(String(64))
    grant_sha256: Mapped[str | None] = mapped_column(String(64))
    read_source_host: Mapped[str | None] = mapped_column(String(253))
    old_state: Mapped[str | None] = mapped_column(String(24))
    new_state: Mapped[str | None] = mapped_column(String(24))
    error_code: Mapped[str | None] = mapped_column(String(64))
    changed_keys: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginSettings(Base):
    __tablename__ = "plugin_settings"
    __table_args__ = (CheckConstraint("generation >= 0", name="generation"),)

    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"), primary_key=True)
    schema_version: Mapped[int] = mapped_column(Integer)
    values: Mapped[dict] = mapped_column(JSON)
    generation: Mapped[int] = mapped_column(BigInteger)


class PluginActivationSlot(Base):
    __tablename__ = "plugin_activation_slot"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("boot_generation >= 0 AND fencing_token > 0", name="generations"),
        UniqueConstraint("operation_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    operation_id: Mapped[str] = mapped_column(ForeignKey("plugin_operations.id"))
    candidate: Mapped[dict] = mapped_column(JSON)
    boot_generation: Mapped[int] = mapped_column(BigInteger)
    fencing_token: Mapped[int] = mapped_column(BigInteger)


class PluginCatalogSnapshot(Base):
    __tablename__ = "plugin_catalog_snapshots"
    __table_args__ = (
        CheckConstraint("generation > 0", name="generation"),
        CheckConstraint("length(registry_identity) <= 1024", name="registry_identity_length"),
    )

    registry_identity: Mapped[str] = mapped_column(String(1024), primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger)
    digest: Mapped[str] = mapped_column(String(64))
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    security_notices: Mapped[list] = mapped_column(JSON)
    raw: Mapped[bytes] = mapped_column(LargeBinary)

    @validates("registry_identity")
    def validate_registry_identity(self, key: str, value: str) -> str:
        if len(value) > 1024:
            raise ValueError("Registry identity exceeds storage limit")
        return value


class PluginAppliedRevision(Base):
    __tablename__ = "plugin_applied_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plugin_id", "operation_id"], ["plugin_operations.plugin_id", "plugin_operations.id"]
        ),
    )

    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"), primary_key=True)
    revision: Mapped[str] = mapped_column(String(32), primary_key=True)
    parents: Mapped[list] = mapped_column(JSON)
    path: Mapped[str] = mapped_column(String(240))
    sha256: Mapped[str] = mapped_column(String(64))
    operation_id: Mapped[str] = mapped_column(ForeignKey("plugin_operations.id"))
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginEventOutbox(Base):
    __tablename__ = "plugin_event_outbox"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source: Mapped[str] = mapped_column(String(128))
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    window_stop: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    counts: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginEventDelivery(Base):
    __tablename__ = "plugin_event_deliveries"
    __table_args__ = (
        CheckConstraint("attempts >= 0", name="attempts"),
        Index(
            "ix_plugin_event_delivery_queue",
            "plugin_id",
            "subscriber",
            "status",
            "lease_expires_at",
        ),
    )

    event_id: Mapped[str] = mapped_column(ForeignKey("plugin_event_outbox.id"), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"), primary_key=True)
    subscriber: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lease_owner: Mapped[str | None] = mapped_column(String(36))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PluginEventCursor(Base):
    __tablename__ = "plugin_event_cursors"
    __table_args__ = (CheckConstraint("skipped >= 0", name="skipped"),)

    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"), primary_key=True)
    subscriber: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[str] = mapped_column(String(MAX_PLUGIN_VERSION_LENGTH))
    skipped: Mapped[int] = mapped_column(BigInteger, server_default="0")
    last_skipped_id: Mapped[str | None] = mapped_column(String(36))


class PluginRuntimeCapacity(Base):
    __tablename__ = "plugin_runtime_capacity"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("used_rows >= 0 AND used_bytes >= 0", name="reservation"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    used_rows: Mapped[int] = mapped_column(BigInteger)
    used_bytes: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16))


class PluginJobRun(Base):
    __tablename__ = "plugin_job_runs"
    __table_args__ = (
        UniqueConstraint("plugin_id", "local_id", "dedupe_sha256"),
        Index("ix_plugin_job_run_queue", "plugin_id", "local_id", "status", "lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    local_id: Mapped[str] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(MAX_PLUGIN_VERSION_LENGTH))
    dedupe_sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    lease_owner: Mapped[str | None] = mapped_column(String(36))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginReadSourceGrant(Base):
    __tablename__ = "plugin_read_source_grants"
    __table_args__ = (
        CheckConstraint("generation >= 0", name="generation"),
        CheckConstraint(
            "(approved_release_sha256 IS NULL) = (approved_descriptor_sha256 IS NULL)",
            name="approval_pair",
        ),
    )

    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"), primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(2048))
    generation: Mapped[int] = mapped_column(BigInteger)
    approved_release_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    approved_descriptor_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    approved_addresses: Mapped[list[str]] = mapped_column(JSON)


class PluginSendGrant(Base):
    __tablename__ = "plugin_send_grants"

    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"), primary_key=True)
    sender: Mapped[str] = mapped_column(String(64), primary_key=True)
    epoch: Mapped[str] = mapped_column(String(36))
    authority_sha256: Mapped[str] = mapped_column(String(64))
    triggers: Mapped[list] = mapped_column(JSON)
    enabled: Mapped[bool] = mapped_column(Boolean)


class PluginSendDelivery(Base):
    __tablename__ = "plugin_send_deliveries"
    __table_args__ = (
        UniqueConstraint("plugin_id", "sender", "dedupe_sha256"),
        CheckConstraint("attempts > 0 AND request_bytes >= 0", name="counts"),
        CheckConstraint("status IN ('issuing','delivered','ambiguous','refused')", name="status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plugin_id: Mapped[str] = mapped_column(ForeignKey("installed_plugins.id"))
    sender: Mapped[str] = mapped_column(String(64))
    dedupe_sha256: Mapped[str] = mapped_column(String(64))
    selection_sha256: Mapped[str] = mapped_column(String(64))
    request_sha256: Mapped[str] = mapped_column(String(64))
    grant_epoch: Mapped[str] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    destination: Mapped[str] = mapped_column(String(253))
    attempts: Mapped[int] = mapped_column(Integer)
    request_bytes: Mapped[int] = mapped_column(BigInteger)
    lease_owner: Mapped[str] = mapped_column(String(36))
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginRestartSession(Base):
    """Single-use, initiating-session handoff; never stores the cookie or bearer."""

    __tablename__ = "plugin_restart_sessions"
    __table_args__ = (
        UniqueConstraint("operation_id", "boot_generation"),
        CheckConstraint("deadline <= original_expiry", name="expiry_cap"),
        CheckConstraint("deadline > armed_at", name="positive_window"),
    )

    session_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    operation_id: Mapped[str] = mapped_column(ForeignKey("plugin_operations.id"))
    boot_generation: Mapped[int] = mapped_column(BigInteger)
    armed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    original_expiry: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PluginGuardSet(GuardSet):
    def postgresql(self, name: str, table: str, definition: str, function: str) -> None:
        # The registry keeps bare identities for the archive verifier's temporary probes.
        self.pg[name] = (
            table,
            f"CREATE TRIGGER {name}\n{definition}\nEXECUTE FUNCTION public.{function}()",
        )
        self.triggers += ((table, name, function),)

    @property
    def function_ddl(self) -> tuple[str, ...]:
        return tuple(
            sql.replace("CREATE FUNCTION ", "CREATE FUNCTION public.", 1)
            for sql in super().function_ddl
        )


GUARDS = PluginGuardSet()
for _table in (
    "plugin_versions",
    "plugin_audit",
    "plugin_applied_revisions",
    "plugin_event_outbox",
):
    GUARDS.append_only(_table)

_create_all = Base.metadata.create_all


def _create_all_in_public(
    bind: Engine | Connection | MockConnection,
    tables: Sequence[Table] | None = None,
    checkfirst: bool | CheckFirst = CheckFirst.ALL,
) -> None:
    if isinstance(bind, MockConnection) or for_bind(bind) is not for_dialect("postgresql"):
        _create_all(bind, tables=tables, checkfirst=checkfirst)
        return

    # SQLAlchemy checks for tables before firing before_create. Qualify these checks
    # and the model DDL explicitly, including when only a temporary namesake exists.
    with bind.begin() if isinstance(bind, Engine) else nullcontext(bind) as connection:
        schema_map = connection.get_execution_options().get("schema_translate_map")
        connection.execution_options(schema_translate_map={**(schema_map or {}), None: "public"})
        try:
            with connection.begin_nested():
                # The shared guard registry emits unqualified DDL. Keep it in public
                # and use the savepoint to restore the caller's path even if DDL fails.
                search_path = connection.exec_driver_sql("SHOW search_path").scalar_one()
                connection.exec_driver_sql("SET LOCAL search_path TO public, pg_temp")
                if (
                    connection.exec_driver_sql(
                        "SELECT pg_catalog.current_schema() = 'public' "
                        "AND pg_catalog.current_setting('search_path') = 'public, pg_temp'"
                    ).scalar_one()
                    is not True
                ):
                    raise RuntimeError(
                        "Model creation requires a transaction with the public search path"
                    )
                _create_all(connection, tables=tables, checkfirst=checkfirst)
                connection.execute(
                    text("SELECT pg_catalog.set_config('search_path', :path, true)"),
                    {"path": search_path},
                )
        finally:
            connection.execution_options(schema_translate_map=schema_map)


Base.metadata.create_all = _create_all_in_public

TABLES = (
    Base.metadata.tables[InstalledPlugin.__tablename__],
    Base.metadata.tables[PluginVersion.__tablename__],
    Base.metadata.tables[PluginOperation.__tablename__],
    Base.metadata.tables[PluginAudit.__tablename__],
    Base.metadata.tables[PluginSettings.__tablename__],
    Base.metadata.tables[PluginActivationSlot.__tablename__],
    Base.metadata.tables[PluginCatalogSnapshot.__tablename__],
    Base.metadata.tables[PluginAppliedRevision.__tablename__],
    Base.metadata.tables[PluginEventOutbox.__tablename__],
    Base.metadata.tables[PluginEventDelivery.__tablename__],
    Base.metadata.tables[PluginRestartSession.__tablename__],
)
