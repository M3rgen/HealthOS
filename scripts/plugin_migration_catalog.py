"""PostgreSQL authority and catalog evidence for the local plugin DDL login."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.models import plugins  # noqa: F401 -- register trusted core guard definitions
from scripts.plugin_migration_graph import SCHEMA, MigrationRefused, require

LEDGER = "plugin_applied_revisions"
INTENT_COLUMNS = {
    "plugin_activation_slot": {
        "id",
        "operation_id",
        "candidate",
        "boot_generation",
        "fencing_token",
    },
    "plugin_operations": {
        "id",
        "plugin_id",
        "candidate",
        "desired_generation",
        "action",
        "status",
        "stage",
    },
    "installed_plugins": {
        "id",
        "operation_id",
        "generation",
        "desired_version",
        "current_version",
        "state",
        "registry_identity",
    },
    "plugin_versions": {
        "plugin_id",
        "version",
        "repository",
        "tag",
        "commit",
        "archive_sha256",
        "manifest_sha256",
        "manifest",
        "migrations",
        "publisher",
    },
    "plugin_catalog_snapshots": {
        "registry_identity",
        "generation",
        "digest",
        "generated_at",
        "verified_at",
        "raw",
    },
}
USER_SCHEMAS = "n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"
ROLE_AUTHORITY = """
SELECT r.rolcanlogin AND NOT EXISTS (
    SELECT FROM pg_roles m WHERE pg_has_role(r.oid,m.oid,'MEMBER') AND (
       m.rolsuper OR m.rolcreatedb OR m.rolcreaterole OR m.rolreplication OR m.rolbypassrls
       OR has_database_privilege(m.oid,current_database(),'CREATE')
       OR has_parameter_privilege(m.oid,'session_replication_role','SET,ALTER SYSTEM')
       OR EXISTS (SELECT FROM pg_namespace n WHERE n.nspname !~ '^pg_temp_'
                  AND (n.nspname <> 'healthos_plugins' OR NOT :helper)
                  AND has_schema_privilege(m.oid,n.oid,'CREATE'))
       OR EXISTS (SELECT FROM pg_proc f JOIN pg_namespace n ON n.oid=f.pronamespace
                  WHERE f.prosecdef AND n.nspname !~ '^pg_' AND n.nspname<>'information_schema'
                  AND has_function_privilege(m.oid,f.oid,'EXECUTE'))
       OR (:helper AND m.oid<>r.oid AND EXISTS (
           SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')
             AND (has_table_privilege(m.oid,c.oid,'TRIGGER,TRUNCATE,DELETE') OR
                  has_any_column_privilege(m.oid,c.oid,'UPDATE,REFERENCES') OR
                  (c.relname<>'plugin_applied_revisions' AND
                   has_any_column_privilege(m.oid,c.oid,'INSERT')))))
       OR m.rolname LIKE 'pg\\_%'
       OR m.oid = (SELECT datdba FROM pg_database WHERE datname=current_database())
       OR EXISTS (SELECT FROM pg_namespace WHERE nspowner=m.oid AND nspname !~ '^pg_temp_')
       OR EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                  WHERE c.relowner=m.oid AND n.nspname='public')
       OR EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                  WHERE p.proowner=m.oid AND n.nspname='public')))
    AND has_database_privilege(r.oid,current_database(),'CONNECT')
    AND NOT pg_has_role(r.oid,CAST(:other AS name),'MEMBER')
    AND NOT EXISTS (SELECT FROM pg_auth_members membership
        WHERE membership.member=r.oid AND membership.admin_option)
    AND has_schema_privilege(r.oid,'healthos_plugins','USAGE')
    AND has_schema_privilege(r.oid,'public','USAGE')
    AND (:helper = has_schema_privilege(r.oid,'healthos_plugins','CREATE'))
FROM pg_roles r WHERE r.rolname=:role
"""
CORE_RELATIONS = """
SELECT c.relname,
       has_table_privilege(current_user,c.oid,'UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES'),
       has_any_column_privilege(current_user,c.oid,'UPDATE,REFERENCES'),
       has_any_column_privilege(current_user,c.oid,'INSERT'),
       has_table_privilege(current_user,c.oid,'SELECT')
           AND has_table_privilege(current_user,c.oid,'INSERT')
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')
"""


def check_authority(conn: Connection, runtime: str) -> str:
    helper, login, path = conn.execute(
        text("SELECT current_user, session_user, current_setting('search_path')")
    ).one()
    require(path.replace(" ", "") == "pg_catalog,pg_temp", "migration_search_path")
    require(helper == login and helper != runtime, "migration_role")
    for role, other, is_helper in ((helper, runtime, True), (runtime, helper, False)):
        require(
            conn.scalar(text(ROLE_AUTHORITY), {"role": role, "other": other, "helper": is_helper}),
            "migration_role",
        )
    for table, changing, column_update, inserting, read_insert in conn.execute(
        text(CORE_RELATIONS)
    ):
        require(
            not changing and not column_update and (not inserting or table == LEDGER),
            "migration_core_acl",
        )
        if table == LEDGER:
            require(read_insert, "migration_core_acl")
    protected = ("public.alembic_version", f"public.{LEDGER}")
    version = conn.dialect.server_version_info
    if version is None:
        raise MigrationRefused("migration_role")
    for table in protected:
        require(
            not conn.scalar(
                text("""
                SELECT has_table_privilege(:r,:t,'DELETE,TRUNCATE,TRIGGER')
                    OR has_any_column_privilege(:r,:t,'UPDATE,INSERT,REFERENCES')
                """),
                {"r": runtime, "t": table},
            ),
            "migration_ledger_acl",
        )
        if version >= (17,):
            require(
                not conn.scalar(
                    text("SELECT has_table_privilege(:r,:t,'MAINTAIN')"), {"r": runtime, "t": table}
                ),
                "migration_ledger_acl",
            )
    check_intent_columns(conn)
    check_extra_privileges(conn)
    require(
        conn.scalar(
            text(
                """SELECT has_table_privilege(:r,:ledger,'SELECT') AND NOT
                    has_table_privilege(current_user,:ledger,
                                        'SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION')"""
            ),
            {"r": runtime, "ledger": f"public.{LEDGER}"},
        ),
        "migration_ledger_acl",
    )
    return helper


def check_extra_privileges(conn):
    require(
        not conn.scalar(
            text("""
            SELECT EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname NOT IN ('public','healthos_plugins','information_schema')
                  AND n.nspname !~ '^pg_' AND c.relkind IN ('r','p','v','m','f')
                  AND (has_table_privilege(current_user,c.oid,'DELETE,TRUNCATE,TRIGGER')
                       OR has_any_column_privilege(current_user,c.oid,
                                                  'SELECT,UPDATE,INSERT,REFERENCES')))
        """)
        ),
        "migration_core_acl",
    )
    version = conn.dialect.server_version_info
    if version is None:
        raise MigrationRefused("migration_role")
    if version >= (17,):
        require(
            not conn.scalar(
                text("""
                SELECT EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='public' AND c.relkind IN ('r','p','m')
                          AND has_table_privilege(current_user,c.oid,'MAINTAIN'))
            """)
            ),
            "migration_core_acl",
        )


def check_intent_columns(conn):
    rows = conn.execute(
        text("""
        SELECT c.relname, a.attname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
        WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f') AND c.relname<>:ledger
          AND has_column_privilege(current_user,c.oid,a.attnum,'SELECT')
        """),
        {"ledger": LEDGER},
    )
    require(
        set(rows) == {(table, col) for table, cols in INTENT_COLUMNS.items() for col in cols},
        "migration_intent_acl",
    )
    require(
        not conn.scalar(
            text(
                """SELECT EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                     WHERE n.nspname='public' AND c.relkind='S' AND
                       has_sequence_privilege(current_user,c.oid,'SELECT,UPDATE,USAGE'))"""
            )
        ),
        "migration_core_acl",
    )


# Columns and constraints are keyed by the containing relation so that only additive
# objects in the active plugin's namespace may appear. Existing identities are immutable.
CATALOG_ROWS = (
    """SELECT n.nspname,c.relname,c.oid,c.relowner,c.relkind::text,c.relacl::text,c.reloptions::text
       FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE """,
    """SELECT n.nspname,c.relname,a.attnum,a.attname,a.atttypid,a.atttypmod,a.attnotnull,
              a.attacl::text,pg_get_expr(d.adbin,d.adrelid) FROM pg_attribute a
       JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
       LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
       WHERE a.attnum>0 AND NOT a.attisdropped AND """,
    """SELECT n.nspname,c.relname,k.conname,k.oid,pg_get_constraintdef(k.oid) FROM pg_constraint k
       JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE """,
    """SELECT n.nspname,c.relname,c.oid,pg_get_indexdef(c.oid) FROM pg_class c
       JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relkind='i' AND """,
)


def catalog(conn):
    return tuple(frozenset(conn.execute(text(query + USER_SCHEMAS))) for query in CATALOG_ROWS)


def privileges(conn):
    return tuple(
        frozenset(conn.execute(text(query)))
        for query in (
            "SELECT oid,nspname,nspowner,nspacl::text FROM pg_namespace n WHERE " + USER_SCHEMAS,
            """SELECT oid,defaclrole,defaclnamespace,defaclobjtype::text,defaclacl::text
               FROM pg_default_acl""",
            """SELECT p.oid,p.proowner,p.proacl::text,p.prosecdef,p.proconfig::text,p.prosrc
               FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE """
            + USER_SCHEMAS,
        )
    )


def check_additions(before, after, owned: set[str]) -> set:
    for old, new in zip(before, after, strict=True):
        require(old <= new, "migration_catalog")
        require(
            all(row[0] == SCHEMA and row[1] in owned for row in new - old),
            "migration_catalog",
        )
    return after[0] - before[0]
