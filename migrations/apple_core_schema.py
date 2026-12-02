"""Frozen a001 Apple tables and trigger DDL for revision 0048."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

PAYLOADS = "apple_payloads"
RECORDS = "apple_raw_records"
IMPORTS = "apple_imports"
SOURCES = "apple_sources"
GUARDED = (PAYLOADS, RECORDS)
POSTGRESQL_DDL = []
SQLITE_TRIGGERS = {}
for _table in GUARDED:
    POSTGRESQL_DDL += [
        f"CREATE TRIGGER {_table}_append_only\nBEFORE UPDATE OR DELETE ON {_table} "
        "FOR EACH ROW\nEXECUTE FUNCTION healthos_refuse_change()",
        f"CREATE TRIGGER {_table}_no_truncate\nBEFORE TRUNCATE ON {_table} "
        "FOR EACH STATEMENT\nEXECUTE FUNCTION healthos_refuse_change()",
    ]
    for operation in ("UPDATE", "DELETE"):
        name = f"{_table}_no_{operation.lower()}"
        SQLITE_TRIGGERS[name] = (
            f"CREATE TRIGGER {name}\nBEFORE {operation} ON {_table}\n"
            f"BEGIN\n    SELECT RAISE(ABORT, '{_table} keeps every record: {operation} refused');"
            "\nEND"
        )
POSTGRESQL_DDL += [
    f"ALTER TABLE {_table} ENABLE ALWAYS TRIGGER {_table}_{suffix}"
    for _table in GUARDED
    for suffix in ("append_only", "no_truncate")
]


def _id() -> sa.types.TypeEngine:
    return sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def _json() -> sa.types.TypeEngine:
    return sa.JSON().with_variant(JSONB(), "postgresql")


def _schema() -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table(
        PAYLOADS,
        metadata,
        sa.Column("id", _id(), autoincrement=True, nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("headers", sa.JSON(), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column("body_sha256", sa.String(64), nullable=False),
        sa.Column("body_size", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=f"pk_{PAYLOADS}"),
        sa.UniqueConstraint("body_sha256", name=f"uq_{PAYLOADS}_body_sha256"),
    )
    sa.Table(
        IMPORTS,
        metadata,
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
        sa.PrimaryKeyConstraint("id", name=f"pk_{IMPORTS}"),
    )

    sa.Table(
        RECORDS,
        metadata,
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
            ["payload_id"], [f"{PAYLOADS}.id"], name=f"fk_{RECORDS}_payload_id_{PAYLOADS}"
        ),
        sa.ForeignKeyConstraint(
            ["import_id"], [f"{IMPORTS}.id"], name=f"fk_{RECORDS}_import_id_{IMPORTS}"
        ),
        sa.PrimaryKeyConstraint("id", name=f"pk_{RECORDS}"),
        sa.UniqueConstraint("channel", "kind", "key", "body_sha256", name=f"uq_{RECORDS}_version"),
    )
    sa.Table(
        SOURCES,
        metadata,
        sa.Column("source_name", sa.String(255), nullable=False),
        sa.Column("device", sa.String(255), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_data_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("data_types", sa.JSON(), nullable=False),
        sa.Column("channels", sa.JSON(), nullable=False),
        sa.Column("records", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("source_name", name=f"pk_{SOURCES}"),
    )
    imports, records = (metadata.tables[name].c for name in (IMPORTS, RECORDS))
    sa.Index("ix_apple_imports_started", imports.started_at)
    sa.Index(f"ix_{RECORDS}_key", records.channel, records.kind, records.key)
    sa.Index(f"ix_{RECORDS}_type_start", records.type, records.start_time)
    return metadata


TABLES = tuple(_schema().sorted_tables)
NAMES = tuple(table.name for table in TABLES)
