"""Synthetic rows and snapshots shared by the two archive migration suites."""

import json
from datetime import UTC, datetime
from hashlib import sha256

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from support import apple_a001
from support.migration_chain import APPLE_TABLES

BRIDGE = "20261109_p001"
CORE_0041 = "20261116_0041"
LEGACY_PLACEHOLDER = "20261107_a001"
LEGACY_STAMPS = {
    LEGACY_PLACEHOLDER: "20261107_0025",
    "20261111_a002": "20261109_0029",
    "20261112_a003": "20261111_0033",
    "20261112_a004": "20261112_0034",
    "20261114_a005": "20261114_0036",
    "20261115_a006": "20261115_0039",
    "20261115_a007": "20261115_0040",
    "20261116_a008": "20261116_0041",
    "20261120_a009": "20261120_0042",
}

STAMP = datetime(2099, 1, 2, 3, 4, tzinfo=UTC)
MARKER = "fixture-source-omega"
BODY = b"apple archive test bytes"
RECORD_BODY = {"test_marker": "omega"}
ROWS = {
    "apple_payloads": {
        "id": 7101,
        "received_at": STAMP,
        "channel": "hae",
        "headers": {"automation-name": "fixture-omega"},
        "body": BODY,
        "body_sha256": sha256(BODY).hexdigest(),
        "body_size": len(BODY),
    },
    "apple_imports": {
        "id": 7201,
        "channel": "hae",
        "origin": "receiver",
        "status": "done",
        "started_at": STAMP,
        "bytes_read": len(BODY),
        "records_read": 1,
        "records_new": 1,
        "rows_written": 0,
        "summary": {"fixture": "omega"},
        "updated_at": STAMP,
    },
    "apple_raw_records": {
        "id": 7301,
        "channel": "hae",
        "kind": "fixture-kind",
        "type": "FixtureNotAMeasurement",
        "key": sha256(b"fixture identifier").hexdigest(),
        "body": RECORD_BODY,
        "body_sha256": sha256(json.dumps(RECORD_BODY).encode()).hexdigest(),
        "source_name": MARKER,
        "first_seen_at": STAMP,
    },
    "apple_sources": {
        "source_name": MARKER,
        "first_seen_at": STAMP,
        "last_seen_at": STAMP,
        "data_types": ["FixtureNotAMeasurement"],
        "channels": ["hae"],
        "records": 1,
    },
}


def install_historical(connection):
    with Operations.context(MigrationContext.configure(connection)):
        apple_a001.upgrade()


def set_stamp(connection, revision):
    connection.execute(sa.text("UPDATE alembic_version SET version_num = :rev"), {"rev": revision})


def seed(connection, *names):
    for name, row in ROWS.items():
        if name not in names:
            continue
        if name == "apple_raw_records":
            row = row | {
                fk: ROWS[table]["id"]
                for fk, table in (("payload_id", "apple_payloads"), ("import_id", "apple_imports"))
                if table in names
            }
        target = sa.Table(name, sa.MetaData(), autoload_with=connection)
        connection.execute(target.insert(), row)


def rows_snapshot(connection):
    values = {}
    for name in sorted(APPLE_TABLES & set(sa.inspect(connection).get_table_names())):
        # Include PostgreSQL's row text so JSON whitespace and bytea survive the comparison.
        raw_row = ", archive_row::text" if connection.dialect.name == "postgresql" else ""
        rows = connection.exec_driver_sql(
            f"SELECT archive_row.*{raw_row} FROM {name} AS archive_row ORDER BY 1"
        ).all()
        digest = sha256(
            json.dumps([list(row) for row in rows], sort_keys=True, default=str).encode()
        ).hexdigest()
        values[name] = (len(rows), tuple(row[0] for row in rows), digest)
    return values


def upgrade_snapshot(connection):
    """Capture all version rows, schema objects, and retained Apple rows."""
    versions = connection.exec_driver_sql(
        "SELECT version_num FROM alembic_version ORDER BY version_num"
    ).all()
    if connection.dialect.name == "postgresql":
        objects = _postgresql_catalog(connection)
    else:
        objects = connection.exec_driver_sql(
            "SELECT * FROM main.sqlite_schema ORDER BY type, name"
        ).all()
    return versions, objects, rows_snapshot(connection)


def _postgresql_catalog(connection):
    return connection.exec_driver_sql("""
        WITH relations AS (
            SELECT * FROM pg_class WHERE relnamespace = 'public'::regnamespace
        )
        SELECT 'relation', relname, oid::text,
            concat_ws('|', relkind, relpersistence, relfilenode, relrowsecurity)
        FROM relations
        UNION ALL
        SELECT 'column', c.relname, a.attnum::text,
            concat_ws('|', a.attname, a.atttypid, a.atttypmod, a.attnotnull,
                a.attisdropped, pg_get_expr(d.adbin, d.adrelid))
        FROM relations c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0
        LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        UNION ALL
        SELECT 'constraint', c.relname, k.conname, pg_get_constraintdef(k.oid)
        FROM relations c JOIN pg_constraint k ON k.conrelid = c.oid
        UNION ALL
        SELECT 'index', c.relname, idx.relname, concat_ws('|',
            i.indisvalid, i.indisready, i.indislive, pg_get_indexdef(i.indexrelid))
        FROM relations c JOIN pg_index i ON i.indrelid = c.oid
        JOIN pg_class idx ON idx.oid = i.indexrelid
        UNION ALL
        SELECT 'trigger', c.relname, t.tgname,
            concat_ws('|', t.oid, t.tgenabled, pg_get_triggerdef(t.oid))
        FROM relations c JOIN pg_trigger t ON t.tgrelid = c.oid
        UNION ALL
        SELECT 'sequence', c.relname, s.seqrelid::text, to_jsonb(s)::text
        FROM relations c JOIN pg_sequence s ON s.seqrelid = c.oid
        UNION ALL
        SELECT 'function', p.proname, p.oid::text, pg_get_functiondef(p.oid)
        FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'f'
        UNION ALL
        SELECT 'statistics', s.stxname, s.oid::text, pg_get_statisticsobjdef(s.oid)
        FROM pg_statistic_ext s WHERE s.stxnamespace = 'public'::regnamespace
        ORDER BY 1, 2, 3
    """).all()
