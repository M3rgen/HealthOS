"""Replay H1's storage cases on PostgreSQL 17 in each destination column's local type."""

import json
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import CheckConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from test_package_preflight import STORAGE_CASES

from app.db.base import Base
from app.services.archive.package.encode import _JsonCompactor
from app.services.archive.package.receipts import RECEIPT_TABLES

pytestmark = pytest.mark.integration

_JSON_TYPES = frozenset({"JSON", "JSONB"})
_TEXT_PREFIXES = ("TEXT", "VARCHAR", "CHAR")


def _uri(raw, database=None):
    url = make_url(raw).set(drivername="postgresql")
    if database:
        url = url.set(database=database)
    return url.render_as_string(hide_password=False)


@pytest.fixture
def clean_database(database_url):
    name = f"healthos_types_{uuid4().hex[:12]}"
    with psycopg.connect(_uri(database_url, "postgres"), autocommit=True) as maintenance:
        maintenance.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name))
        )
        try:
            yield _uri(database_url, name)
        finally:
            maintenance.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


def _destination(table, column):
    return Base.metadata.tables[table].c[column].type.compile(dialect=postgresql.dialect())


def _insert(kind):
    # JSON columns receive the package's lexical JSON. Every other column receives the
    # value decoded by PostgreSQL's own JSON parser, as text into a text column and cast
    # through the column's base type otherwise. Assignment then applies the type modifier.
    if kind in _JSON_TYPES:
        return sql.SQL("INSERT INTO probe (v) VALUES (CAST(%s AS {}))").format(sql.SQL(kind))
    decoded = sql.SQL("CAST(%s AS json) #>> '{}'")
    if kind.startswith(_TEXT_PREFIXES):
        return sql.SQL("INSERT INTO probe (v) SELECT {}").format(decoded)
    base = kind.split("(", 1)[0]
    return sql.SQL("INSERT INTO probe (v) SELECT CAST({} AS {})").format(decoded, sql.SQL(base))


def _store(connection, kind, token):
    connection.execute(sql.SQL("CREATE TABLE probe (v {})").format(sql.SQL(kind)))
    try:
        with connection.transaction():
            connection.execute(_insert(kind), (token.decode(),))
    except psycopg.Error as error:
        return "rejected", error.sqlstate
    # A text cast drops character(n) padding; read that type's own output instead.
    shown = "v" if kind.startswith("CHAR") else "v::text"
    stored = connection.execute(sql.SQL("SELECT {} FROM probe").format(sql.SQL(shown))).fetchone()[
        0
    ]
    if kind == "JSONB":
        # Stored either way; H2 reads back PostgreSQL's spelling, compacted like the writer.
        printed = _JsonCompactor().feed(stored.encode())
        return ("stored" if printed == token else "reformatted"), None
    if kind in _JSON_TYPES:
        original = token.decode() if kind == "JSON" else stored
    else:
        decoded = json.loads(token)
        original = decoded if isinstance(decoded, str) else token.decode()
        if not kind.startswith(_TEXT_PREFIXES):
            same = connection.execute(
                sql.SQL("SELECT v = CAST(%s AS {}) FROM probe").format(sql.SQL(kind)), (original,)
            ).fetchone()[0]
            original = stored if same else original
    return ("stored" if stored == original else "altered"), None


@pytest.mark.timeout(300)
def test_storage_cases_match_postgresql(clean_database):
    observed = {}
    with psycopg.connect(clean_database, autocommit=True) as connection:
        for case, table, column, token, _ in STORAGE_CASES:
            kind = _destination(table, column)
            observed[case] = _store(connection, kind, token)
            connection.execute("DROP TABLE probe")
    mismatches = {
        case: (expected, observed[case])
        for case, _, _, _, expected in STORAGE_CASES
        if observed[case][0] != expected
    }
    assert not mismatches
    # Each refusal is a data exception or a program limit, never an unrelated SQL error.
    reasons = {case: state for case, (outcome, state) in observed.items() if outcome == "rejected"}
    assert all(state and state[:2] in {"22", "54"} for state in reasons.values()), reasons


@pytest.mark.timeout(300)
def test_retained_check_constraints_are_those_of_the_model(migrated, database_url):
    # Admission does not evaluate CHECK expressions. Their inventory on the migrated head
    # must equal the local model's, which the H1 report lists with source locations.
    retained = RECEIPT_TABLES[max(RECEIPT_TABLES)]
    model = {
        (table.name, str(constraint.name))
        for table in Base.metadata.tables.values()
        if table.name in retained
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    with psycopg.connect(_uri(database_url)) as connection:
        rows = connection.execute(
            "SELECT c.relname, k.conname FROM pg_constraint k "
            "JOIN pg_class c ON c.oid = k.conrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE k.contype = 'c' AND n.nspname = 'public'"
        ).fetchall()
    head = {(table, name) for table, name in rows if table in retained}
    assert model and head == model, (sorted(head - model), sorted(model - head))
