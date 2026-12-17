"""Server-wide package tests take turns on the shared PostgreSQL server.

The package import tests (H1 reservation, H2 candidate, I rebuild) act on the whole server by
design: some end every reservation holder on it the way a restart would, and the candidate
tests assert that no candidate database or loader role exists anywhere on it. Under
pytest-xdist they must not overlap where those actions meet: one worker's holder termination
ends another worker's reservation, and one worker's live candidate (or a failed test's debris)
fails another worker's cleanliness check.

A test marked ``server_wide(role)`` holds session-level advisory locks in the server's
maintenance database for its whole run (setup, call and teardown), by role:

``reserves``           holds package reservations only (H1)       holders: shared
``candidates``         makes candidates, asserts none elsewhere   holders: shared, candidates: excl.
``ends_reservations``  ends every reservation holder by name      holders: excl.,  candidates: excl.

So ``reserves`` tests stay parallel with each other and with ``candidates`` tests, the
``candidates`` tests run one at a time, and a test that ends holders runs alone among all of
them. Unmarked tests never hold a reservation or make a candidate
(``tests/test_pg_server_wide.py`` keeps it so) and stay fully parallel. Locks are always
taken in the same order, holders then candidates.

The lock session carries its own application name, so a test that ends reservation holders by
name cannot end it; the server releases its locks when the session closes, so a test that dies
holding them cannot block the next one.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass

import psycopg
import pytest
from sqlalchemy.engine import make_url

MARKER = "server_wide"
APPLICATION_NAME = "healthos-test-server-wide"
# Single-bigint keys; the product's advisory locks use the two-int4 form, a separate key space.
HOLDERS = int.from_bytes(b"HOSresv1", "big")
CANDIDATES = int.from_bytes(b"HOScand1", "big")
ROLES: dict[str, tuple[tuple[int, bool], ...]] = {
    # (key, exclusive), in acquisition order
    "reserves": ((HOLDERS, False),),
    "candidates": ((HOLDERS, False), (CANDIDATES, True)),
    "ends_reservations": ((HOLDERS, True), (CANDIDATES, True)),
}
# A worker waits behind at most one test per other worker, each bounded by its own timeout.
# Past this the wait itself is the failure, reported with the holders, never an endless hang.
WAIT = "30min"
# Candidate databases and loader roles carry the 32-hex invocation (scripts/package_candidate.py).
CANDIDATE = "^healthos_package_[0-9a-f]{32}"
# Each phase's report of the running test, kept by tests/integration/conftest.py.
REPORTS = pytest.StashKey[dict]()

_HELD = """
SELECT mode FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()
AND classid = %s::oid AND objid = %s::oid AND objsubid = 1 AND granted
"""
_HOLDERS = """
SELECT a.pid, a.application_name, l.mode, l.granted, (now() - a.backend_start)::text
FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.locktype = 'advisory' AND l.objsubid = 1 AND l.classid = %s::oid AND l.objid = %s::oid
AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""


def role_of(node: pytest.Item) -> str | None:
    marker = node.get_closest_marker(MARKER)
    if marker is None:
        return None
    (role,) = marker.args
    if role not in ROLES:
        raise ValueError(f"unknown {MARKER} role {role!r}")
    return role


def failed(node: pytest.Item) -> bool:
    """True once the test's setup or call has failed; read from a fixture's teardown."""
    reports = node.stash.get(REPORTS, {})
    return any(reports[when].failed for when in ("setup", "call") if when in reports)


def _maintenance_uri() -> str | None:
    raw = os.environ.get("DATABASE_URL", "")
    url = make_url(raw) if raw else None
    if url is None or url.get_backend_name() != "postgresql":
        return None  # the integration fixtures skip or fail on their own
    url = url.set(drivername="postgresql", database="postgres")
    return url.render_as_string(hide_password=False)


def _halves(key: int) -> tuple[int, int]:
    return key >> 32, key & 0xFFFFFFFF


@dataclass
class Turn:
    """What the lock session found; never raises, so the run protocol around a test stays."""

    role: str
    connection: psycopg.Connection | None = None
    failure: str | None = None
    waited: float = 0.0

    def held(self) -> bool:
        if self.connection is None:
            return False
        try:
            for key, exclusive in ROLES[self.role]:
                modes = self.connection.execute(_HELD, _halves(key)).fetchall()
                if modes != [("ExclusiveLock" if exclusive else "ShareLock",)]:
                    return False
        except psycopg.Error:
            return False
        return True

    def owns_candidates(self) -> bool:
        """No other candidate-making test can run while this one does."""
        return any(key == CANDIDATES and exclusive for key, exclusive in ROLES[self.role])

    def debris(self) -> tuple[list[str], list[str]]:
        """Candidate databases and loader roles present anywhere on the server."""
        assert self.connection is not None
        databases = self.connection.execute(
            "SELECT datname FROM pg_database WHERE datname ~ %s ORDER BY 1", (CANDIDATE,)
        ).fetchall()
        roles = self.connection.execute(
            "SELECT rolname FROM pg_roles WHERE rolname ~ %s ORDER BY 1", (CANDIDATE,)
        ).fetchall()
        return [name for (name,) in databases], [name for (name,) in roles]


def _take(connection: psycopg.Connection, role: str) -> None:
    connection.execute(f"SET lock_timeout = '{WAIT}'")
    for key, exclusive in ROLES[role]:
        call = "pg_advisory_lock" if exclusive else "pg_advisory_lock_shared"
        connection.execute(f"SELECT {call}(%s::bigint)", (key,))
    connection.execute("RESET lock_timeout")


@contextmanager
def server_turn(role: str) -> Iterator[Turn | None]:
    """Hold the server for one test in its role; None when no PostgreSQL server is configured."""
    uri = _maintenance_uri()
    if uri is None:
        yield None
        return
    turn = Turn(role)
    started = time.monotonic()
    try:
        turn.connection = psycopg.connect(
            uri, autocommit=True, application_name=APPLICATION_NAME, connect_timeout=30
        )
        _take(turn.connection, role)
    except psycopg.Error as error:
        turn.failure = f"{type(error).__name__}: {error}".strip()
        if turn.connection is not None and not turn.connection.closed:
            with suppress(psycopg.Error):
                turn.connection.execute("RESET lock_timeout")
                for key, _ in ROLES[role]:
                    found = turn.connection.execute(_HOLDERS, _halves(key)).fetchall()
                    turn.failure += (
                        f"; lock {key:#x} (pid, application, mode, granted, age): {found}"
                    )
    turn.waited = time.monotonic() - started
    try:
        yield turn
    finally:
        if turn.connection is not None:
            # Closing the session releases its locks, whatever happened in the test.
            with suppress(psycopg.Error):
                turn.connection.close()
