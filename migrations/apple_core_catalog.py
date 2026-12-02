"""Inspect the historical archive without creating or changing database objects."""

import sqlalchemy as sa
from sqlalchemy.schema import CreateIndex, CreateTable

from migrations.apple_core_postgresql import validate_postgresql
from migrations.apple_core_schema import NAMES, SQLITE_TRIGGERS, TABLES

SQLITE_DEFINITION_GUIDE = ' See "SQLite archive definition checks" in docs/MIGRATIONS.md.'


def existing_tables(bind: sa.Connection) -> set[str]:
    schema = "public" if bind.dialect.name == "postgresql" else "main"
    inspector = sa.inspect(bind)
    # A view (or another relation occupying a table name) must also prevent creation.
    return {name for name in NAMES if inspector.has_table(name, schema=schema)}


def lock_tables(bind: sa.Connection, *, dropping: bool = False) -> None:
    if bind.dialect.name == "postgresql":
        if dropping and bind.get_isolation_level() != "READ COMMITTED":
            raise RuntimeError("Apple archive downgrade requires READ COMMITTED")
        mode = "ACCESS EXCLUSIVE" if dropping else "SHARE ROW EXCLUSIVE"
        tables = ", ".join(f"public.{name}" for name in NAMES)
        bind.exec_driver_sql(f"LOCK TABLE {tables} IN {mode} MODE")
        if dropping:
            # Refuse the presence query if a row policy could hide retained evidence.
            bind.exec_driver_sql("SET LOCAL row_security = off")
    elif not bind.connection.driver_connection.in_transaction:
        # The sqlite3 driver's legacy transaction mode does not begin on SELECT or DDL.
        bind.exec_driver_sql("BEGIN IMMEDIATE")


def validate_existing_archive(bind: sa.Connection) -> bool:
    """Lock and validate an archive in place, returning false if it is absent."""
    pg = bind.dialect.name == "postgresql"
    if not pg:
        lock_tables(bind)
    present = existing_tables(bind)
    if not present:
        return False
    if missing := set(NAMES) - present:
        raise RuntimeError(
            "Apple archive is incomplete. Missing tables: " + ", ".join(sorted(missing))
        )
    if pg:
        lock_tables(bind)
    validate(bind)
    return True


def validate(bind: sa.Connection) -> None:
    if bind.dialect.name == "postgresql":
        validate_postgresql(bind)
    else:
        _validate_sqlite(bind)


def _validate_sqlite(bind: sa.Connection) -> None:
    expected = {}
    for table in TABLES:
        expected[("table", table.name)] = str(CreateTable(table).compile(dialect=bind.dialect))
        for index in table.indexes:
            expected[("index", index.name)] = str(CreateIndex(index).compile(dialect=bind.dialect))
    expected.update({("trigger", name): sql for name, sql in SQLITE_TRIGGERS.items()})
    statement = sa.text(
        "SELECT type, name, sql FROM main.sqlite_schema "
        "WHERE tbl_name IN :tables AND sql IS NOT NULL"
    ).bindparams(sa.bindparam("tables", NAMES, expanding=True))
    actual = {(kind, name): sql for kind, name, sql in bind.execute(statement)}
    for kind, name in sorted(expected.keys() | actual.keys()):
        key = (kind, name)
        if key not in actual:
            raise RuntimeError(f"Apple archive is missing {kind} {name}")
        if key not in expected:
            raise RuntimeError(f"Apple archive has unexpected {kind} {name}")
        if expected[key].strip() != actual[key].strip():
            if kind == "table":
                _describe_sqlite_columns(bind, name)
            raise RuntimeError(
                f"Apple archive {kind} {name} definition differs "
                f"(stored SQL text in sqlite_schema).{SQLITE_DEFINITION_GUIDE}"
            )


def _describe_sqlite_columns(bind: sa.Connection, name: str) -> None:
    table = next(table for table in TABLES if table.name == name)
    actual = set(bind.exec_driver_sql(f"PRAGMA main.table_xinfo({name})").columns("name").scalars())
    expected = set(table.c.keys())
    if missing := expected - actual:
        raise RuntimeError(
            f"Apple archive table {name} stored SQL is missing columns: "
            f"{', '.join(sorted(missing))}.{SQLITE_DEFINITION_GUIDE}"
        )
    if extra := actual - expected:
        raise RuntimeError(
            f"Apple archive table {name} stored SQL has unexpected columns: "
            f"{', '.join(sorted(extra))}.{SQLITE_DEFINITION_GUIDE}"
        )
