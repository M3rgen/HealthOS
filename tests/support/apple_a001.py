"""Frozen a001 upgrade DDL for SQLite and PostgreSQL, independent of the core migration."""

import sqlalchemy as sa
from alembic import op

PAYLOADS = "apple_payloads"
RECORDS = "apple_raw_records"
IMPORTS = "apple_imports"
SOURCES = "apple_sources"
GUARDED = (PAYLOADS, RECORDS)
POSTGRESQL_DDL = []
SQLITE_DDL = []
for _table in GUARDED:
    POSTGRESQL_DDL += [
        f"CREATE TRIGGER {_table}_append_only\nBEFORE UPDATE OR DELETE ON {_table} "
        "FOR EACH ROW\nEXECUTE FUNCTION healthos_refuse_change()",
        f"CREATE TRIGGER {_table}_no_truncate\nBEFORE TRUNCATE ON {_table} "
        "FOR EACH STATEMENT\nEXECUTE FUNCTION healthos_refuse_change()",
    ]
    SQLITE_DDL += [
        f"CREATE TRIGGER {_table}_no_{operation.lower()}\nBEFORE {operation} ON {_table}\n"
        f"BEGIN\n    SELECT RAISE(ABORT, '{_table} keeps every record: {operation} refused');"
        "\nEND"
        for operation in ("UPDATE", "DELETE")
    ]
POSTGRESQL_DDL += [
    f"ALTER TABLE {_table} ENABLE ALWAYS TRIGGER {_table}_{suffix}"
    for _table in GUARDED
    for suffix in ("append_only", "no_truncate")
]


def _id() -> sa.types.TypeEngine:
    return sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def _json() -> sa.types.TypeEngine:
    return sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        PAYLOADS,
        sa.Column("id", _id(), autoincrement=True, nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("headers", sa.JSON(), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column("body_sha256", sa.String(64), nullable=False),
        sa.Column("body_size", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{PAYLOADS}")),
        sa.UniqueConstraint("body_sha256", name=op.f(f"uq_{PAYLOADS}_body_sha256")),
    )
    op.create_table(
        IMPORTS,
        sa.Column("id", _id(), autoincrement=True, nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("filename", sa.String(255), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("bytes_read", sa.BigInteger(), nullable=False),
        sa.Column("records_read", sa.BigInteger(), nullable=False),
        sa.Column("records_new", sa.BigInteger(), nullable=False),
        sa.Column("rows_written", sa.BigInteger(), nullable=False),
        sa.Column("export_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{IMPORTS}")),
    )
    op.create_index("ix_apple_imports_started", IMPORTS, ["started_at"])
    op.create_table(
        RECORDS,
        sa.Column("id", _id(), autoincrement=True, nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("type", sa.String(128), nullable=False),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("body", _json(), nullable=False),
        sa.Column("body_sha256", sa.String(64), nullable=False),
        sa.Column("source_name", sa.String(255), nullable=True),
        sa.Column("device", sa.String(255), nullable=True),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payload_id", _id(), nullable=True),
        sa.Column("import_id", _id(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["payload_id"], [f"{PAYLOADS}.id"], name=op.f(f"fk_{RECORDS}_payload_id_{PAYLOADS}")
        ),
        sa.ForeignKeyConstraint(
            ["import_id"], [f"{IMPORTS}.id"], name=op.f(f"fk_{RECORDS}_import_id_{IMPORTS}")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{RECORDS}")),
        sa.UniqueConstraint("channel", "kind", "key", "body_sha256", name=f"uq_{RECORDS}_version"),
    )
    op.create_index(f"ix_{RECORDS}_key", RECORDS, ["channel", "kind", "key"])
    op.create_index(f"ix_{RECORDS}_type_start", RECORDS, ["type", "start_time"])
    op.create_table(
        SOURCES,
        sa.Column("source_name", sa.String(255), nullable=False),
        sa.Column("device", sa.String(255), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_data_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("data_types", sa.JSON(), nullable=False),
        sa.Column("channels", sa.JSON(), nullable=False),
        sa.Column("records", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("source_name", name=op.f(f"pk_{SOURCES}")),
    )
    dialect = op.get_context().dialect.name
    for statement in POSTGRESQL_DDL if dialect == "postgresql" else SQLITE_DDL:
        op.execute(statement)
