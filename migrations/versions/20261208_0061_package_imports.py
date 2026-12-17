"""Create the append-only full-period package import receipt, with no backfill."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_0061_package_imports"
down_revision = "20261208_0060_no_replace"
branch_labels = None
depends_on = None

TABLE = "package_imports"
BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_PG_CHECKS = {
    "manifest_sha256": (
        "octet_length(manifest_sha256) = 64 AND manifest_sha256 COLLATE \"C\" ~ '^[0-9a-f]{64}$'"
    ),
    "format_version": "format_version > 0",
    "source_app_version": "char_length(source_app_version) BETWEEN 1 AND 128",
    "source_app_version_chars": "source_app_version !~ '[^A-Za-z0-9.!+_-]'",
    "source_alembic_heads": "json_typeof(source_alembic_heads) = 'array'",
    "table_counts": "json_typeof(table_counts) = 'object'",
}
_SQLITE_CHECKS = {
    "manifest_sha256": (
        "typeof(manifest_sha256) = 'text' AND length(manifest_sha256) = 64 "
        "AND length(CAST(manifest_sha256 AS BLOB)) = 64 "
        "AND manifest_sha256 NOT GLOB '*[^0-9a-f]*'"
    ),
    "format_version": "typeof(format_version) = 'integer' AND format_version > 0",
    "source_app_version": (
        "typeof(source_app_version) = 'text' AND instr(source_app_version, char(0)) = 0 "
        "AND length(source_app_version) BETWEEN 1 AND 128"
    ),
    "source_app_version_chars": "source_app_version NOT GLOB '*[^A-Za-z0-9.!+_-]*'",
    "source_alembic_heads": (
        "CASE WHEN typeof(source_alembic_heads) = 'text' AND json_valid(source_alembic_heads) "
        "THEN json_type(source_alembic_heads) = 'array' ELSE 0 END"
    ),
    "table_counts": (
        "CASE WHEN typeof(table_counts) = 'text' AND json_valid(table_counts) "
        "THEN json_type(table_counts) = 'object' ELSE 0 END"
    ),
}
PROTECTIVE_TRIGGERS = (
    (TABLE, "package_imports_append_only", "healthos_refuse_change"),
    (TABLE, "package_imports_no_truncate", "healthos_refuse_change"),
)
PG_TRIGGER_SQL = {
    "package_imports_append_only": (
        TABLE,
        "CREATE TRIGGER package_imports_append_only\n"
        "BEFORE UPDATE OR DELETE ON package_imports FOR EACH ROW\n"
        "EXECUTE FUNCTION healthos_refuse_change()",
    ),
    "package_imports_no_truncate": (
        TABLE,
        "CREATE TRIGGER package_imports_no_truncate\n"
        "BEFORE TRUNCATE ON package_imports FOR EACH STATEMENT\n"
        "EXECUTE FUNCTION healthos_refuse_change()",
    ),
}
_SQLITE_TRIGGERS = {
    f"package_imports_no_{operation.lower()}": (
        TABLE,
        f"CREATE TRIGGER package_imports_no_{operation.lower()} BEFORE {operation} "
        "ON package_imports BEGIN SELECT RAISE(ABORT, "
        f"'package_imports keeps every record: {operation} refused'); END",
    )
    for operation in ("UPDATE", "DELETE")
}
_SQLITE_TRIGGERS["package_imports_no_replace"] = (
    TABLE,
    "CREATE TRIGGER package_imports_no_replace BEFORE INSERT ON package_imports\n"
    "WHEN EXISTS (SELECT 1 FROM package_imports WHERE id = NEW.id)\n"
    "BEGIN SELECT RAISE(ABORT, 'package_imports keeps every record: "
    "conflicting insert refused'); END",
)


def upgrade() -> None:
    postgres = op.get_context().dialect.name == "postgresql"
    if postgres:
        op.execute("SET LOCAL lock_timeout = '2s'")
    checks = _PG_CHECKS if postgres else _SQLITE_CHECKS
    op.create_table(
        TABLE,
        sa.Column("id", BIGINT, autoincrement=True, nullable=False),
        sa.Column(
            "imported_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("format_version", sa.Integer(), nullable=False),
        sa.Column("source_app_version", sa.String(128), nullable=False),
        sa.Column("source_alembic_heads", sa.JSON(), nullable=False),
        sa.Column("table_counts", sa.JSON(), nullable=False),
        sa.Column("result", sa.String(16), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_package_imports")),
        sa.CheckConstraint("id > 0", name=op.f("ck_package_imports_id")),
        *(
            sa.CheckConstraint(sql, name=op.f(f"ck_package_imports_{name}"))
            for name, sql in checks.items()
        ),
        sa.CheckConstraint("result = 'passed'", name=op.f("ck_package_imports_result")),
    )
    for _, sql in (PG_TRIGGER_SQL if postgres else _SQLITE_TRIGGERS).values():
        op.execute(sql)
    if postgres:
        for table, trigger, _ in PROTECTIVE_TRIGGERS:
            op.execute(f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {trigger}")


def downgrade() -> None:
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError(
            "Package receipts require an online downgrade / Makbuz göçü çevrimiçi geri alınmalı"
        )
    bind = op.get_bind()
    if context.dialect.name == "postgresql":
        if bind.get_isolation_level() != "READ COMMITTED":
            raise RuntimeError(
                "Package receipt downgrade requires READ COMMITTED / "
                "Makbuz göçünü geri almak için READ COMMITTED gerekir"
            )
        op.execute("SET LOCAL lock_timeout = '2s'")
        op.execute("LOCK TABLE package_imports IN ACCESS EXCLUSIVE MODE")
        op.execute("SET LOCAL row_security = off")
    elif bind.connection.driver_connection.in_transaction:
        # A caller's open transaction must also reserve writes before counting.
        op.execute("UPDATE package_imports SET id = id WHERE 0")
    else:
        bind.exec_driver_sql("BEGIN IMMEDIATE")
    if bind.scalar(sa.text("SELECT count(*) FROM package_imports")):
        raise RuntimeError(
            "package_imports holds rows; downgrade refused / Makbuzlar varken göç geri alınamaz"
        )
    op.drop_table(TABLE)
