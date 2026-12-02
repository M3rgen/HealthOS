"""Owner bootstrap for the isolated projection worker. Only its private volume holds its login."""

import secrets
from pathlib import Path

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL, make_url

from app.core.plugin_code import configured_directory
from app.services.operations.plugin_state_storage import (
    atomic_file,
    private_directory,
    read_private_file,
)
from scripts.plugin_migration_catalog import INTENT_COLUMNS, check_authority
from scripts.plugin_migration_guards import guard_state, verify_guards
from scripts.plugin_migration_worker import helper_engine

HELPER_ROLE = "healthos_plugin_ddl"


def worker_credential(conn, owner_url: str, credential: Path, helper: str, *, exists: bool) -> URL:
    # Do not copy an administrator's SSL client key, passfile, service or startup
    # options into the worker credential. The helper uses its own SCRAM identity.
    source = make_url(owner_url)
    transport = {
        key: source.query[key] for key in ("sslmode", "sslrootcert") if key in source.query
    }
    url = URL.create(
        "postgresql+psycopg",
        username=helper,
        host=source.host,
        port=source.port,
        database=conn.info.dbname,
        query=transport,
    )
    if source.host is None and conn.info.host:
        url = url.update_query_dict({"host": conn.info.host, "port": str(conn.info.port)})
    with configured_directory(credential.parent), private_directory(credential.parent) as directory:
        try:
            saved = make_url(read_private_file(directory, credential.name, 8192).decode().strip())
        except FileNotFoundError:
            if exists:
                raise ValueError("existing helper role requires its private credential") from None
            saved = url.set(password=secrets.token_hex(32))
            atomic_file(
                directory,
                credential.name,
                saved.render_as_string(hide_password=False).encode(),
                replace=False,
            )
        if not saved.password or saved != url.set(password=saved.password):
            raise ValueError("invalid helper credential")
    return saved


def bootstrap(conn, owner_url: str, runtime: str, credential: Path, *, helper: str = HELPER_ROLE):
    if helper in {runtime, conn.info.user}:
        raise ValueError("dedicated role required")
    # Two invocations cannot race role creation or select different passwords.
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('healthos.provision.plugin-role'))")
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (helper,)).fetchone()
    saved = worker_credential(conn, owner_url, credential, helper, exists=exists is not None)
    role, app = sql.Identifier(helper), sql.Identifier(runtime)
    if exists:
        # Prove this bootstrap holds the original private login before adding grants.
        with psycopg.connect(
            saved.set(drivername="postgresql").render_as_string(hide_password=False),
            connect_timeout=5,
        ):
            pass
    else:
        verifier = conn.pgconn.encrypt_password(
            saved.password.encode(), helper.encode(), b"scram-sha-256"
        ).decode()
        conn.execute(
            sql.SQL(
                "CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOREPLICATION NOBYPASSRLS PASSWORD {}"
            ).format(role, sql.Literal(verifier))
        )
    unsafe = conn.execute(
        """SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls
           OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid OR roleid=r.oid)
           FROM pg_roles r WHERE rolname=%s""",
        (helper,),
    ).fetchone()
    if unsafe != (False,):
        raise ValueError("unsafe helper role or membership")
    # Projection grants are made per verified table by the worker. Broad defaults would also
    # grant writes to future plugin version tables or expose a new table to a third login.
    if (
        conn.execute(
            """SELECT FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a
           WHERE d.defaclrole=%s::regrole AND d.defaclobjtype IN ('r','S')
             AND (d.defaclnamespace=0 OR d.defaclnamespace=to_regnamespace('healthos_plugins'))
             AND a.grantee<>d.defaclrole LIMIT 1""",
            (helper,),
        ).fetchone()
        is not None
    ):
        raise ValueError("unsafe projection default privileges")
    conn.execute("CREATE SCHEMA IF NOT EXISTS healthos_plugins")
    if conn.execute(
        "SELECT nspowner=current_user::regrole FROM pg_namespace WHERE nspname='healthos_plugins'"
    ).fetchone() != (True,):
        raise ValueError("projection schema must be owned by bootstrap")
    unexpected = conn.execute(
        """SELECT FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) a
           WHERE n.nspname='healthos_plugins' AND a.grantee<>n.nspowner
             AND (a.is_grantable OR NOT (
                 (a.grantee=%s::regrole AND a.privilege_type IN ('USAGE','CREATE')) OR
                 (a.grantee=%s::regrole AND a.privilege_type='USAGE')))
           LIMIT 1""",
        (helper, runtime),
    ).fetchone()
    if unexpected is not None:
        raise ValueError("unexpected projection schema grant")
    conn.execute(
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(conn.info.dbname), role)
    )
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
    conn.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA healthos_plugins TO {}").format(role))
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA healthos_plugins TO {}").format(app))
    conn.execute(
        sql.SQL("GRANT SELECT, INSERT ON public.plugin_applied_revisions TO {}").format(role)
    )
    for table, columns in INTENT_COLUMNS.items():
        names = sql.SQL(", ").join(map(sql.Identifier, sorted(columns)))
        conn.execute(
            sql.SQL("GRANT SELECT ({}) ON public.{} TO {}").format(
                names, sql.Identifier(table), role
            )
        )


def verify(credential: Path, runtime: str) -> None:
    engine = helper_engine(credential)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL search_path TO pg_catalog, pg_temp")
            check_authority(connection, runtime)
            verify_guards(connection, guard_state(connection))
    finally:
        engine.dispose()
