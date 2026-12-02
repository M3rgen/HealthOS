"""Apply the approved additive graph under the worker's fenced PostgreSQL transaction."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Column, MetaData, String, Table, inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from app.core.plugin_paths import sql_name
from app.core.plugin_types import AppliedRevision, Manifest, Release
from scripts.plugin_migration_catalog import (
    catalog,
    check_additions,
    check_authority,
    privileges,
)
from scripts.plugin_migration_graph import SCHEMA, MigrationRefused, approved_graph, require
from scripts.plugin_migration_guards import guard_state, verify_guards
from scripts.plugin_migration_shape import check_applied_shape

if TYPE_CHECKING:
    from scripts.plugin_migration_protocol import MigrationRequest


def history(conn, plugin, graph, version_table):
    expected = {e["revision"]: e for _, e in graph}
    rows = (
        conn.execute(
            text("""
        SELECT revision,parents,path,sha256 FROM public.plugin_applied_revisions
        WHERE plugin_id=:plugin LIMIT 1025
        """),
            {"plugin": plugin},
        )
        .mappings()
        .all()
    )
    applied = {row["revision"] for row in rows}
    parents = set()
    for row in rows:
        require(dict(row) == expected.get(row["revision"]), "migration_history")
        parents.update(row["parents"])
    require(parents <= applied, "migration_history")
    exists = inspect(conn).has_table(version_table.name, schema=SCHEMA)
    require(exists == bool(applied), "migration_history")
    if exists:
        require(
            set(conn.scalars(select(version_table.c.version_num).limit(1025))) == applied - parents,
            "migration_history",
        )
    # Official prefixes are injective but overlap (e.g. ab.cd and ab.cd-ef).
    # Only exact signed CREATE declarations prove which tables this plugin owns.
    created = {
        name
        for script, item in graph
        if item["revision"] in applied
        for name in script.changes.tables
    }
    declared = {name for script, _ in graph for name in script.changes.tables}
    found = set(
        conn.scalars(
            text("""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=:schema AND c.relname=ANY(:names)
        """),
            {"schema": SCHEMA, "names": sorted(declared)},
        )
    )
    require(found == created, "migration_history")
    if applied:
        check_applied_shape(conn, graph, applied, version_table.name)
    return applied


def apply_revision(conn, request, item, script, version_table):
    with Operations.context(MigrationContext.configure(conn)):
        script.module.upgrade()
    if item["parents"]:
        conn.execute(version_table.delete().where(version_table.c.version_num.in_(item["parents"])))
    conn.execute(version_table.insert().values(version_num=item["revision"]))
    conn.execute(
        text("""
        INSERT INTO public.plugin_applied_revisions
            (plugin_id,revision,parents,path,sha256,operation_id)
        VALUES (:plugin,:revision,CAST(:parents AS json),:path,:sha256,:operation)
        """),
        {
            **item,
            "parents": json.dumps(item["parents"]),
            "plugin": request.plugin_id,
            "operation": str(request.operation_id),
        },
    )


def grant_projections(conn, runtime, created, version):
    quote = conn.dialect.identifier_preparer.quote_identifier
    for _, name, _, _, kind, *_ in created:
        if kind not in {"S", "r"}:
            continue
        target = f"{quote(SCHEMA)}.{quote(name)}"
        if kind == "S":
            rights = "USAGE, SELECT ON SEQUENCE"
        else:
            rights = (
                "SELECT ON TABLE" if name == version else "SELECT, INSERT, UPDATE, DELETE ON TABLE"
            )
        conn.exec_driver_sql(f"GRANT {rights} {target} TO {quote(runtime)}")


def check_projection_rights(conn, runtime, owned, version):
    for name, owner, kind, outside in conn.execute(
        text("""
        SELECT c.relname,pg_get_userbyid(c.relowner),c.relkind::text,
          EXISTS(SELECT FROM aclexplode(c.relacl) a
                 WHERE a.grantee NOT IN
                    (c.relowner,(SELECT oid FROM pg_roles WHERE rolname=:runtime))
                    OR a.is_grantable)
            OR EXISTS(SELECT FROM pg_attribute att CROSS JOIN LATERAL aclexplode(att.attacl) a
                WHERE att.attrelid=c.oid AND att.attnum>0 AND NOT att.attisdropped
                    AND (a.is_grantable OR a.grantee NOT IN
                        (c.relowner,(SELECT oid FROM pg_roles WHERE rolname=:runtime))))
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=:schema AND c.relname=ANY(:names) AND c.relkind IN ('r','p','S')
        """),
        {"runtime": runtime, "schema": SCHEMA, "names": sorted(owned)},
    ):
        require(
            not outside and owner == conn.scalar(text("SELECT current_user")),
            "migration_projection_acl",
        )
        table = f"{SCHEMA}.{name}"
        if name == version and conn.dialect.server_version_info >= (17,):
            require(
                not conn.scalar(
                    text("SELECT has_table_privilege(:r,:t,'MAINTAIN')"), {"r": runtime, "t": table}
                ),
                "migration_projection_acl",
            )
        if kind == "S":
            allowed = conn.scalar(
                text(
                    """SELECT has_sequence_privilege(:r,:t,'USAGE')
                         AND has_sequence_privilege(:r,:t,'SELECT')
                         AND NOT has_sequence_privilege(:r,:t,'UPDATE')"""
                ),
                {"r": runtime, "t": table},
            )
        else:
            allowed = conn.scalar(
                text("""SELECT has_table_privilege(:r,:t,'SELECT')
                AND NOT has_table_privilege(:r,:t,'TRIGGER,TRUNCATE,REFERENCES')
                AND CASE WHEN :version THEN NOT (has_table_privilege(:r,:t,'DELETE')
                    OR has_any_column_privilege(:r,:t,'INSERT,UPDATE,REFERENCES'))
                    ELSE has_table_privilege(:r,:t,'INSERT')
                        AND has_table_privilege(:r,:t,'UPDATE')
                        AND has_table_privilege(:r,:t,'DELETE') END"""),
                {"r": runtime, "t": table, "version": name == version},
            )
        require(allowed, "migration_projection_acl")


def run_migrations(
    connection: Connection,
    root: Path,
    request: MigrationRequest,
    release: Release,
    manifest: Manifest,
    runtime_role: str,
) -> tuple[AppliedRevision, ...]:
    require(
        connection.dialect.name == "postgresql" and connection.in_transaction(),
        "migration_transaction",
    )
    require(request.plugin_id == manifest["id"], "migration_identity")
    descriptor = manifest.get("migrations")
    require(
        request.target_revision == (descriptor["head"] if descriptor else None), "migration_graph"
    )
    try:
        # A savepoint also protects callers that need to catch a refusal inside the outer fence.
        with connection.begin_nested():
            connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '15s'")
            check_authority(connection, runtime_role)
            with approved_graph(root, release, manifest) as graph:
                return migrate(connection, request, graph, runtime_role)
    except MigrationRefused:
        raise
    except (SQLAlchemyError, ValueError, TypeError, OverflowError):
        raise MigrationRefused("migration_failed") from None


def migrate(conn, request, graph, runtime):
    baseline, guards, acls = catalog(conn), guard_state(conn), privileges(conn)
    verify_guards(conn, guards)
    version = sql_name(request.plugin_id, "alembic_version")
    table = Table(
        version, MetaData(), Column("version_num", String(32), primary_key=True), schema=SCHEMA
    )
    owned = {version, version + "_pkey"}
    owned.update(name for script, _ in graph for name in script.changes.relations)
    applied = history(conn, request.plugin_id, graph, table)
    check_projection_rights(conn, runtime, owned, version)
    if graph and not applied:
        table.create(conn)
    for script, item in graph:
        if item["revision"] not in applied:
            apply_revision(conn, request, item, script, table)
    created = check_additions(baseline, catalog(conn), owned)
    grant_projections(conn, runtime, created, version)
    check_authority(conn, runtime)
    check_projection_rights(conn, runtime, owned, version)
    require(guards == guard_state(conn) and acls == privileges(conn), "migration_catalog")
    require(
        history(conn, request.plugin_id, graph, table) == {e["revision"] for _, e in graph},
        "migration_history",
    )
    return tuple(item for _, item in graph)
