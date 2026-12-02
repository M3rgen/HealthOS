"""Compare core triggers with trusted definitions using the PostgreSQL server's own deparser."""

import re
from uuid import uuid4

from sqlalchemy import text

from app.db.guards import definitions
from scripts.plugin_migration_graph import SCHEMA, require

TRIGGERS = text("""
    SELECT c.relname,t.tgname,t.tgenabled::text,p.proname,p.prosrc,pg_get_triggerdef(t.oid),
           np.nspname,p.prosecdef FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
    JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_proc p ON p.oid=t.tgfoid
    JOIN pg_namespace np ON np.oid=p.pronamespace
    WHERE NOT t.tgisinternal AND n.nspname=:schema
""")
COLUMNS = text("""
    SELECT c.relname, string_agg(quote_ident(a.attname)||' '||format_type(a.atttypid,a.atttypmod),
           ', ' ORDER BY a.attnum)
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
    WHERE n.nspname='public' AND c.relname=ANY(:tables) GROUP BY c.relname
""")
FUNCTION = re.compile(r"EXECUTE FUNCTION \S+\(\)$")


def guard_state(conn):
    return frozenset(conn.execute(TRIGGERS, {"schema": "public"}))


def verify_guards(conn, actual):
    pg, functions, triggers = definitions()
    lookup = {
        (table, trigger): (enabled, fn, body, ddl, ns, definer)
        for table, trigger, enabled, fn, body, ddl, ns, definer in actual
    }
    declarations = {(table, name): fn for table, name, fn in triggers}
    watched = {table for table, _ in declarations}
    require({key for key in lookup if key[0] in watched} == declarations.keys(), "migration_guards")
    # The helper cannot SELECT/LIKE core tables. Build empty typed stand-ins using just
    # catalog metadata. All probe objects live in the writable projection schema and
    # disappear with this savepoint, even if a definition is missing or changed.
    sp = conn.begin_nested()
    try:
        probe = "p06_guard_" + uuid4().hex[:16]
        fake = f"{SCHEMA}.{probe}"
        conn.exec_driver_sql(
            f"CREATE FUNCTION {fake}() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'"
        )
        aliases = {}
        for index, (table, columns) in enumerate(
            conn.execute(COLUMNS, {"tables": sorted(watched)})
        ):
            aliases[table] = f"{probe}_{index}"
            conn.exec_driver_sql(f"CREATE TABLE {SCHEMA}.{aliases[table]} ({columns})")
        for (table, name), fn in declarations.items():
            enabled, actual_fn, body, _, schema, definer = lookup[table, name]
            require(
                (enabled, actual_fn, body, schema, definer)
                == ("A", fn, functions[fn], "public", False),
                "migration_guards",
            )
            sql = pg[name][1].replace(f" ON {table} ", f" ON {SCHEMA}.{aliases[table]} ", 1)
            conn.exec_driver_sql(FUNCTION.sub(f"EXECUTE FUNCTION {fake}()", sql))
        expected = {
            (table, name): ddl
            for table, name, _, _, _, ddl, _, _ in conn.execute(TRIGGERS, {"schema": SCHEMA})
            if table in aliases.values()
        }
        for table, name in declarations:
            alias = f"{SCHEMA}.{aliases[table]}"
            wanted = expected[aliases[table], name]
            observed = lookup[table, name][3].replace(f" ON public.{table} ", f" ON {alias} ", 1)
            observed = FUNCTION.sub(f"EXECUTE FUNCTION {fake}()", observed)
            require(matches_restored(conn, alias, name, wanted, observed), "migration_guards")
    finally:
        sp.rollback()


def matches_restored(conn, table, name, expected, observed):
    # pg_dump/restore may flatten a predicate. Only accept forms the server obtains
    # by re-parsing the trusted trigger, as in the host raw verification operation.
    for _ in range(4):
        if observed == expected:
            return True
        conn.exec_driver_sql(expected.replace("CREATE TRIGGER ", "CREATE OR REPLACE TRIGGER ", 1))
        rebuilt = conn.scalar(
            text("""
            SELECT pg_get_triggerdef(oid) FROM pg_trigger
            WHERE tgrelid=CAST(:table AS regclass) AND tgname=:name
            """),
            {"table": table, "name": name},
        )
        if rebuilt == expected:
            break
        expected = rebuilt
    return observed == expected
