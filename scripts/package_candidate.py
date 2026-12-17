"""Private candidate database for one package import invocation (H2 lifecycle).

All cluster statements run on the reservation's own maintenance session, after it has proven
that it still holds the target-name lock. The candidate is a sibling database named after the
invocation (``healthos_package_<invocation>``), created from ``template0``, never the
reserved target. Its intent is journaled before ``CREATE ROLE`` and ``CREATE DATABASE``; each
OID is journaled right after. Alembic runs in a child process whose only database URL is the
candidate's. Cleanup drops exactly the recorded objects by recorded OID, then restores the
reserved journal document.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import LiteralString

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL

from scripts.package_target import (
    OfflineInstallation,
    Reservation,
    TargetRefusal,
    cluster_statement,
    discard_candidate,
    drop_recorded,
)

ROOT = Path(__file__).resolve().parents[1]
# -B: the child writes no bytecode (the image disables it too), so nothing it creates escapes
# the private modes of the run, whatever the umask.
ALEMBIC = (sys.executable, "-B", "-m", "alembic", "-c", str(ROOT / "alembic.ini"))
MIGRATION_SECONDS = 1800
_POLL_SECONDS = 1.0
# Only the candidate's URL reaches the child: no libpq or application database fall-through.
_DROPPED_ENVIRONMENT = ("DATABASE_URL", "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE")
PRIVATE_LOGGING = (
    # No server log line for an error at all; terse and statement-free if one is logged.
    ("log_min_messages", "fatal"),
    # No notice or warning text reaches the client's own logging either; errors still arrive.
    ("client_min_messages", "error"),
    ("log_error_verbosity", "terse"),
    ("log_min_error_statement", "panic"),
    ("log_parameter_max_length", "0"),
    ("log_parameter_max_length_on_error", "0"),
)
_PRIVATE_SETTINGS = " ".join(f"-c {name}={value}" for name, value in PRIVATE_LOGGING)
_ROLE = (
    "CREATE ROLE {} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
)
_IDENTITY_MISMATCH = 3  # migrations/env.py CANDIDATE_MISMATCH
_DUPLICATE_OBJECT = "42710"
_DUPLICATE_DATABASE = "42P04"
_MESSAGES = {
    "migration": "Candidate migration failed / Aday göçü başarısız",
    "migration_timeout": "Candidate migration timed out / Aday göçü zaman aşımına uğradı",
}


class CandidateError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(_MESSAGES[code])


@dataclass(frozen=True, slots=True)
class Candidate:
    """The recorded candidate and the endpoint the reservation's own session resolved."""

    name: str
    role: str
    database_oid: int
    cluster_identifier: int
    url: URL = field(repr=False)
    endpoint: tuple[str, int, str | None] = ("", 0, None)

    @property
    def identity(self) -> str:
        return f"{self.cluster_identifier}:{self.name}:{self.database_oid}"


_PROOF = """
SELECT system_identifier::text || ':' || current_database() || ':' || d.oid::text
FROM pg_catalog.pg_control_system(), pg_catalog.pg_database d
WHERE d.datname = current_database()
"""


def prove(connection: psycopg.Connection, made: Candidate) -> None:
    """The connection reached exactly the recorded candidate on the reservation's cluster."""
    row = connection.execute(_PROOF).fetchone()
    if row is None or row[0] != made.identity:
        raise TargetRefusal("target_identity")


def _record(
    reservation: Reservation, name: str, database_oid: int | None, role_oid: int | None
) -> dict:
    # The candidate's owner is the maintenance login that creates it.
    return {
        "name": name,
        "role": f"{name}_loader",
        "database_oid": database_oid,
        "role_oid": role_oid,
        "owner": reservation.maintenance.info.user,
    }


def _oid(maintenance: psycopg.Connection, query: LiteralString, name: str) -> int:
    row = maintenance.execute(query, (name,)).fetchone()
    if row is None:
        raise TargetRefusal("journal")
    return row[0]


_LOCALE = """
SELECT datlocprovider::text, datcollate, datctype, datlocale, daticurules
FROM pg_catalog.pg_database WHERE oid = %s
"""
# Proved on PostgreSQL 17 by the tests: libc, and ICU without custom rules. A builtin provider
# or ICU rules are refused rather than reproduced unproved.
_PROVIDERS = {"c": ("libc", None), "i": ("icu", "ICU_LOCALE")}


def _create_database(reservation: Reservation, name: str) -> sql.Composed:
    """CREATE DATABASE with the reserved target's locale, so publication keeps its collation."""
    row = reservation.maintenance.execute(_LOCALE, (reservation.identity.oid,)).fetchone()
    if row is None or row[0] not in _PROVIDERS:
        raise TargetRefusal("target_schema")
    provider, collate, ctype, locale, rules = row
    kind, locale_option = _PROVIDERS[provider]
    options = [
        sql.SQL("LOCALE_PROVIDER {}").format(sql.SQL(kind)),
        sql.SQL("LC_COLLATE {}").format(sql.Literal(collate)),
        sql.SQL("LC_CTYPE {}").format(sql.Literal(ctype)),
    ]
    if locale is not None:
        if locale_option is None:
            raise TargetRefusal("target_schema")
        options.append(sql.SQL(locale_option + " {}").format(sql.Literal(locale)))
    if rules is not None:
        raise TargetRefusal("target_schema")
    # Closed until PUBLIC's rights are revoked and private logging is set (see _create).
    return sql.SQL(
        "CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8' ALLOW_CONNECTIONS false {}"
    ).format(sql.Identifier(name), sql.SQL(" ").join(options))


def _create(reservation: Reservation, name: str, role: str) -> int:
    journal = reservation.journal
    if journal is None or journal.private_namespace != name:
        raise TargetRefusal("journal")
    journal.advance(_record(reservation, name, None, None))
    maintenance = reservation.maintenance
    try:
        cluster_statement(maintenance, sql.SQL(_ROLE).format(sql.Identifier(role)))
    except psycopg.Error as error:
        if error.sqlstate != _DUPLICATE_OBJECT:
            raise
        # Someone else's role: this invocation created nothing.
        journal.advance(None)
        raise TargetRefusal("collision") from None
    role_oid = _oid(maintenance, "SELECT oid FROM pg_catalog.pg_roles WHERE rolname = %s", role)
    journal.advance(_record(reservation, name, None, role_oid))
    maintenance = reservation.maintenance
    try:
        cluster_statement(maintenance, _create_database(reservation, name))
    except psycopg.Error as error:
        if error.sqlstate != _DUPLICATE_DATABASE:
            raise
        # The database under this name is not ours: keep it, drop only our own role.
        if not drop_recorded(reservation.maintenance, "role", role, role_oid):
            raise TargetRefusal("journal") from None
        journal.advance(None)
        raise TargetRefusal("collision") from None
    database_oid = _oid(
        maintenance, "SELECT oid FROM pg_catalog.pg_database WHERE datname = %s", name
    )
    journal.advance(_record(reservation, name, database_oid, role_oid))
    # Private: only the owning operator (and superusers) may connect to the candidate.
    cluster_statement(
        reservation.maintenance,
        sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name)),
    )
    # Every later session inherits private logging, including the Alembic child (which sets
    # its own connection options) and the verifier: a failing statement over personal rows
    # logs no DETAIL, CONTEXT, STATEMENT or parameter values. K resets these on publication.
    for setting, value in PRIVATE_LOGGING:
        cluster_statement(
            reservation.maintenance,
            sql.SQL("ALTER DATABASE {} SET {} = {}").format(
                sql.Identifier(name), sql.Identifier(setting), sql.Literal(value)
            ),
        )
    cluster_statement(
        reservation.maintenance,
        sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS true").format(sql.Identifier(name)),
    )
    return database_oid


def _pinned(reservation: Reservation, config: OfflineInstallation, name: str) -> tuple:
    """The endpoint the holder session actually resolved, never the environment's defaults."""
    info = reservation.maintenance.info
    endpoint = (info.host, int(info.port), info.hostaddr or None)
    query = {"host": endpoint[0], "port": str(endpoint[1])}
    if endpoint[2]:
        query["hostaddr"] = endpoint[2]
    url = (
        config.url.set(drivername="postgresql", database=name)
        ._replace(host=None, port=None)
        .update_query_dict(query)
    )
    return url, endpoint


def migrate(reservation: Reservation, made: Candidate, revision: str) -> None:
    """Run the installed Alembic to an exact revision in a child bound to the candidate only.

    The maintenance session is checked while waiting; on its loss the child is killed.
    Child output is discarded: it may contain database text.
    """
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _DROPPED_ENVIRONMENT and not key.startswith("PGSERVICE")
    }
    environment["DATABASE_URL"] = (
        made.url.set(drivername="postgresql+psycopg")
        .update_query_dict({"connect_timeout": "10"})
        .render_as_string(hide_password=False)
    )
    # migrations/env.py proves this identity on its connection before any migration statement.
    environment["HEALTHOS_CANDIDATE_IDENTITY"] = made.identity
    environment["HEALTHOS_CANDIDATE_OPTIONS"] = _PRIVATE_SETTINGS
    if not reservation.holds():
        raise TargetRefusal("lock_lost")
    child = subprocess.Popen(  # noqa: S603 - fixed argument vector, no shell
        [*ALEMBIC, "upgrade", revision],
        cwd=ROOT,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + MIGRATION_SECONDS
    try:
        while True:
            with suppress(subprocess.TimeoutExpired):
                status = child.wait(timeout=_POLL_SECONDS)
                if status == _IDENTITY_MISMATCH:
                    raise TargetRefusal("target_identity")
                if status != 0:
                    raise CandidateError("migration")
                # A child that finished at once was never watched: prove the holder now.
                if not reservation.holds():
                    raise TargetRefusal("lock_lost")
                return
            if not reservation.holds():
                raise TargetRefusal("lock_lost")
            if time.monotonic() > deadline:
                raise CandidateError("migration_timeout")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@contextmanager
def owner_connection(made: Candidate) -> Iterator[psycopg.Connection]:
    """The operator's own session in the candidate, with private logging and UTC.

    Its first statement proves cluster, name and OID of the recorded candidate.
    """
    with psycopg.connect(
        made.url.render_as_string(hide_password=False),
        # READ COMMITTED whatever the server default: loaded rows fire the daily invalidation
        # triggers, which refuse any other isolation (SQLSTATE 25000, 0063).
        options=(
            r"-c search_path=public -c TimeZone=UTC -c jit=off "
            r"-c default_transaction_isolation=read\ committed "
            f"{_PRIVATE_SETTINGS}"
        ),
        connect_timeout=10,
        autocommit=True,
        application_name="healthos-package-load",
    ) as connection:
        prove(connection, made)
        yield connection


@contextmanager
def candidate(
    reservation: Reservation, config: OfflineInstallation, source_head: str
) -> Iterator[Candidate]:
    """Create, migrate to the exact source revision, yield, then discard the private candidate.

    A crash leaves the journal record in phase ``candidate``; ``reconcile_reservation`` handles it.
    """
    journal = reservation.journal
    if journal is None:
        raise TargetRefusal("journal")
    name = journal.private_namespace
    role = f"{name}_loader"
    try:
        database_oid = _create(reservation, name, role)
        url, endpoint = _pinned(reservation, config, name)
        made = Candidate(
            name, role, database_oid, reservation.identity.cluster_identifier, url, endpoint
        )
        migrate(reservation, made, source_head)
        yield made
    except BaseException:
        # Keep the caller's error. Without the lock, or if cleanup fails, the objects stay
        # recorded in the journal for reconcile_reservation.
        with suppress(TargetRefusal, psycopg.Error, OSError):
            _discard(reservation)
        raise
    _discard(reservation)


def _discard(reservation: Reservation) -> None:
    journal = reservation.journal
    if journal is None:
        raise TargetRefusal("journal")
    record = journal.current.get("candidate")
    if record is not None:
        discard_candidate(reservation.maintenance, record)
        journal.advance(None)
