"""Prove restored projection columns, indexes and history table against applied signed revisions."""

from collections import defaultdict
from uuid import uuid4

from sqlalchemy import Column, Index, MetaData, String, Table, text

from scripts.plugin_migration_graph import SCHEMA, require, schema_column

COLUMNS = text("""
    SELECT c.relname,a.attname,c.relkind::text,a.atttypid,a.atttypmod,a.attnotnull,
           a.attcollation,a.attidentity::text,a.attgenerated::text,
           CASE WHEN seq.name IS NOT NULL AND pg_get_expr(d.adbin,d.adrelid) =
                     format('nextval(%L::regclass)',seq.name) THEN '<owned sequence>'
                ELSE pg_get_expr(d.adbin,d.adrelid) END
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
    LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
    CROSS JOIN LATERAL (
        SELECT pg_get_serial_sequence(format('%I.%I',n.nspname,c.relname),a.attname) AS name
    ) seq WHERE n.nspname=:schema AND c.relname=ANY(:names)
""")
INDEXES = text("""
    SELECT t.relname,i.relname,x.indisprimary,x.indisunique,x.indisvalid,x.indisready,
           x.indnkeyatts,x.indnatts,am.amname,pg_get_expr(x.indpred,x.indrelid),
           i.reloptions::text,ARRAY(SELECT pg_get_indexdef(x.indexrelid,k,false)
                                   FROM generate_series(1,x.indnatts) k)::text
    FROM pg_index x JOIN pg_class i ON i.oid=x.indexrelid JOIN pg_class t ON t.oid=x.indrelid
    JOIN pg_namespace n ON n.oid=t.relnamespace JOIN pg_am am ON am.oid=i.relam
    WHERE n.nspname=:schema AND t.relname=ANY(:names)
""")


def deployed_objects(conn, tables, indexes):
    params = {"schema": SCHEMA, "names": list(tables)}
    cols = {(tables[table], *definition) for table, *definition in conn.execute(COLUMNS, params)}
    keys = {
        (tables[table], indexes.get(name, name), *definition)
        for table, name, *definition in conn.execute(INDEXES, params)
    }
    return cols, keys


def check_applied_shape(conn, graph, applied, version_table):
    columns = defaultdict(list)
    expected_indexes = []
    for script, item in graph:
        if item["revision"] in applied:
            for table, call in script.changes.columns:
                columns[table].append(schema_column(call))
            expected_indexes.extend(script.changes.indexes)
    columns[version_table].append(Column("version_num", String(32), primary_key=True))
    # Use this PostgreSQL version's type/default/index canonicalization. The helper creates only
    # empty stand-ins under a savepoint. Its SQL never reads or alters deployment data.
    actual = deployed_objects(conn, {t: t for t in columns}, {})
    sp = conn.begin_nested()
    try:
        stem = "p06_shape_" + uuid4().hex[:16]
        scratch, table_names, index_names = {}, {}, {}
        for i, (name, fields) in enumerate(columns.items()):
            alias = f"{stem}_{i}"
            tmp = Table(alias, MetaData(), *fields, schema=SCHEMA)
            tmp.create(conn)
            scratch[name] = tmp
            table_names[alias] = name
            index_names[alias + "_pkey"] = name + "_pkey"
        for i, (name, table, fields) in enumerate(expected_indexes):
            alias = f"{stem}_i{i}"
            Index(alias, *(scratch[table].c[c] for c in fields)).create(conn)
            index_names[alias] = name
        expected = deployed_objects(conn, table_names, index_names)
        require(expected == actual, "migration_history")
    finally:
        sp.rollback()
