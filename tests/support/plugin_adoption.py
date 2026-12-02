"""A synthetic source adapter for the generic archive contract on SQLite and PostgreSQL."""

from datetime import UTC, datetime
from hashlib import sha256

import sqlalchemy as sa

from app.core.plugin_types import LegacySourceBinding
from app.services.archive.plugin_adoption import (
    LegacyAdapter,
    LegacyRelation,
    VerifiedMapping,
    content_hash,
)
from app.services.archive.plugin_payloads import PluginArchiveError

BINDING = LegacySourceBinding("example.retained", "RETAINED", "retained:", "SYNTHETIC")
BODY = b'{"sample":1}'
STAMP = datetime(2026, 1, 1, tzinfo=UTC)
META = sa.MetaData()
PAYLOAD = sa.Table(
    "old_packets",
    META,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("channel", sa.Text),
    sa.Column("body", sa.LargeBinary),
    sa.Column("body_sha256", sa.Text),
    sa.Column("body_size", sa.Integer),
)
IMPORT = sa.Table(
    "old_jobs",
    META,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("channel", sa.Text),
    sa.Column("summary", sa.JSON),
)
RECORD = sa.Table(
    "old_samples",
    META,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("channel", sa.Text),
    sa.Column("kind", sa.Text),
    sa.Column("key", sa.Text),
    sa.Column("body", sa.JSON),
    sa.Column("body_sha256", sa.Text),
    sa.Column("source_name", sa.Text),
    sa.Column("device", sa.Text),
    sa.Column("start_time", sa.DateTime(timezone=True)),
    sa.Column("end_time", sa.DateTime(timezone=True)),
    sa.Column("payload_id", sa.Integer),
    sa.Column("import_id", sa.Integer),
    sa.Column("first_seen_at", sa.DateTime(timezone=True)),
)
SOURCE = sa.Table(
    "old_devices",
    META,
    sa.Column("source_name", sa.Text, primary_key=True),
    sa.Column("records", sa.Integer),
)
RELATIONS = {"payload": PAYLOAD, "import": IMPORT, "record": RECORD, "source": SOURCE}


def receipt(table, key):
    return f"legacy:{table.name}:{key}"


def insert_old_record(
    connection, *, key="same", row_id=1, body=None, digest=None, received_at=STAMP, linked=True
):
    value = {"value": 7} if body is None and linked else body
    connection.execute(
        RECORD.insert().values(
            id=row_id,
            channel="delivery" if key != "nullable" else "export",
            kind="quantity",
            key=key,
            body=value,
            body_sha256=digest if digest is not None else content_hash(value),
            source_name="Synthetic",
            device="Synthetic Watch",
            start_time=STAMP,
            first_seen_at=received_at,
            payload_id=1 if linked else None,
            import_id=1 if linked else None,
        )
    )


def seed_retained_archive(connection):
    META.create_all(connection)
    connection.execute(
        PAYLOAD.insert().values(
            id=1,
            channel="delivery",
            body=BODY,
            body_size=len(BODY),
            body_sha256=sha256(BODY).hexdigest(),
        )
    )
    connection.execute(IMPORT.insert().values(id=1, channel="delivery", summary={"skipped": 1}))
    insert_old_record(connection)
    insert_old_record(connection, row_id=2, key="nullable", linked=False)
    connection.execute(SOURCE.insert().values(source_name="Synthetic", records=2))


def legacy_rows(connection):
    return {
        table.name: connection.execute(sa.select(table).order_by(*table.primary_key)).all()
        for table in RELATIONS.values()
    }


def fingerprint(row):
    values = dict(row)
    for k, value in values.items():
        if isinstance(value, bytes):
            values[k] = sha256(value).hexdigest()
        elif isinstance(value, datetime):
            values[k] = value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC).isoformat()
    return content_hash(values)


async def verified_mappings(session):
    for role, table in RELATIONS.items():
        source_key = next(iter(table.primary_key)).name
        rows = (await session.execute(sa.select(table).order_by(table.c[source_key]))).mappings()
        for row in rows:
            pk = str(row[source_key])
            if role == "record" and content_hash(row["body"]) != row["body_sha256"]:
                raise PluginArchiveError("archive_legacy_record_integrity")
            if role == "payload" and (
                sha256(row["body"]).hexdigest() != row["body_sha256"]
                or len(row["body"]) != row["body_size"]
            ):
                raise PluginArchiveError("archive_legacy_payload_integrity")
            yield VerifiedMapping(
                table_name=table.name,
                legacy_pk=pk,
                channel=row.get("channel", "legacy"),
                kind=row.get("kind", role),
                source_key=row.get("key", pk),
                content_hash=row.get("body_sha256", content_hash(pk)),
                canonical_record_id=receipt(table, pk),
                verified_count=1,
                verified_sha256=fingerprint(row),
            )


ADAPTER = LegacyAdapter(
    binding=BINDING,
    relations={
        role: LegacyRelation(table.name, table, next(iter(table.primary_key)).name)
        for role, table in RELATIONS.items()
    },
    verified_mappings=verified_mappings,
)
