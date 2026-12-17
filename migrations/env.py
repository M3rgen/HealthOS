from __future__ import annotations

import os
import sys
from logging import getLogger
from logging.config import fileConfig

from alembic import context
from alembic.runtime.migration import MigrationStep, RevisionStep
from sqlalchemy import Connection, Engine, engine_from_config, event, pool
from sqlalchemy.engine import make_url

import app.models  # noqa: F401
from app.core.config import get_settings
from app.db.base import Base
from app.db.downgrade_guard import install as install_downgrade_guard
from app.db.downgrade_guard import refuse_lossy_plan
from app.db.migration_lock import migration_session_lock
from migrations.apple_core_catalog import existing_tables, validate_existing_archive
from migrations.apple_legacy_stamp import translate_legacy_apple_stamp
from migrations.command_scope import alembic_command_name
from migrations.versions.plugin_v1_tables import configure_sqlite

config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name)
# The option goes through ConfigParser interpolation: a literal % (a percent-encoded socket
# path, an IPv6 address or a password) must be doubled to arrive unchanged.
config.set_main_option(
    "sqlalchemy.url",
    get_settings().database_url.replace("+asyncpg", "+psycopg").replace("%", "%%"),
)
target_metadata = Base.metadata
POSTGRESQL_WRITERS = {"upgrade", "downgrade", "stamp", "ensure_version"}
# A downgrade that would lose rows refuses here, for every revision (no migration is edited).
install_downgrade_guard()


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_sqlite_steps(connection: Connection, steps: list[MigrationStep]) -> None:
    # 0043 refuses to drop populated plugin tables. Keep its predecessor step (dropping
    # the 0044 digest) in that same transaction, while older revisions keep their boundaries.
    revisions = [
        step.revision.revision if isinstance(step, RevisionStep) and step.is_downgrade else None
        for step in steps
    ]
    pair = ["20261121_0044", "20261121_0043"]
    for index in range(len(revisions) - 1):
        if revisions[index : index + 2] != pair:
            continue
        # Plan discovery only read the current stamp. End that implicit SQLAlchemy
        # transaction before configuring Alembic's own transaction for each range.
        connection.rollback()
        for group, atomic in (
            (steps[:index], False),
            (steps[index : index + 2], True),
            (steps[index + 2 :], False),
        ):
            if group:
                context.configure(
                    connection=connection,
                    target_metadata=target_metadata,
                    compare_type=True,
                    transactional_ddl=atomic,
                    fn=lambda heads, migration, group=group: group,
                )
                with context.begin_transaction():
                    context.run_migrations()
        return
    context.run_migrations()


def preflight_apple_archive(connection: Connection, steps: list[MigrationStep]) -> None:
    if not any(
        isinstance(step, RevisionStep)
        and step.is_upgrade
        and step.revision.revision == "20261125_0048_apple_core"
        for step in steps
    ):
        return
    # Avoid starting a SQLite write transaction early on installations without an archive.
    if connection.dialect.name == "sqlite" and not existing_tables(connection):
        return
    validate_existing_archive(connection)


def run_online_steps(connection: Connection, *, atomic_sqlite_upgrade: bool = False) -> None:
    with context.begin_transaction():
        migration = context.get_context()
        translation = translate_legacy_apple_stamp(migration)
        steps = refuse_lossy_plan(migration)
        if translation:
            getLogger("alembic.runtime.migration").info(
                "Translated legacy Apple stamp %s -> %s", *translation
            )
        else:
            # Historical translation already checked the archive before updating its stamp.
            preflight_apple_archive(connection, steps)
        if connection.dialect.name == "sqlite" and not atomic_sqlite_upgrade:
            run_sqlite_steps(connection, steps)
        else:
            context.run_migrations()


CANDIDATE_IDENTITY = "HEALTHOS_CANDIDATE_IDENTITY"
CANDIDATE_OPTIONS = "HEALTHOS_CANDIDATE_OPTIONS"
CANDIDATE_MISMATCH = 3
EMPTY_IDENTITY = (
    f"{CANDIDATE_IDENTITY} is set but empty: unset it for an ordinary migration / "
    f"{CANDIDATE_IDENTITY} tanımlı ama boş: sıradan bir göç için tanımını kaldırın"
)


def _identity(connection: Connection) -> str:
    if connection.dialect.name != "postgresql":
        return ""
    row = connection.exec_driver_sql(
        "SELECT system_identifier::text || ':' || current_database() || ':' || d.oid::text "
        "FROM pg_catalog.pg_control_system(), pg_catalog.pg_database d "
        "WHERE d.datname = current_database()"
    ).scalar()
    connection.rollback()
    return row or ""


def run_migrations_online() -> None:
    url = make_url(config.get_main_option("sqlalchemy.url", ""))
    # Shipped revisions use unqualified core objects. Resolve them in public.
    # A package import's private candidate: its lifecycle supplies fixed private logging options
    # and the identity this connection must prove before any statement of the migration.
    candidate = os.environ.get(CANDIDATE_IDENTITY)
    if candidate is not None and not candidate:
        # Set but empty is a broken lifecycle, never "no candidate". The lifecycle discards
        # this output; a direct caller learns what to change.
        sys.stderr.write(EMPTY_IDENTITY + "\n")
        raise SystemExit(CANDIDATE_MISMATCH)
    options = "-csearch_path=public,pg_temp"
    if candidate:
        options += " " + os.environ.get(CANDIDATE_OPTIONS, "")
    connect_args = {"options": options} if url.get_backend_name() == "postgresql" else {}
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )
    if connectable.dialect.name == "sqlite" and not event.contains(
        Engine, "engine_connect", configure_sqlite
    ):
        event.listen(connectable, "engine_connect", configure_sqlite)
    with connectable.connect() as connection:
        if candidate and _identity(connection) != candidate:
            # Not the candidate the lifecycle recorded: no migration statement is sent.
            raise SystemExit(CANDIDATE_MISMATCH)
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        operation = alembic_command_name(context.get_context().opts.get("fn"))
        dialect = connection.dialect.name
        if dialect == "sqlite" and operation == "upgrade":
            # sqlite3 does not physically begin for SELECT or DDL in legacy mode.
            # Open the writer transaction before Alembic reads the starting stamp.
            with connection.begin():
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                # Let Alembic observe and respect the externally owned transaction.
                context.configure(
                    connection=connection,
                    target_metadata=target_metadata,
                    compare_type=True,
                    transactional_ddl=True,
                )
                run_online_steps(connection, atomic_sqlite_upgrade=True)
        elif dialect == "postgresql" and operation in POSTGRESQL_WRITERS:
            with migration_session_lock(connection):
                run_online_steps(connection)
        else:
            run_online_steps(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
