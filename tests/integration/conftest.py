"""PostgreSQL-only integration fixtures.

The tests in this directory run only when ``DATABASE_URL`` points at PostgreSQL (CI's
service container); otherwise they skip. Set ``HEALTHOS_REQUIRE_POSTGRES=1`` to turn the
skip into a failure, so a CI step cannot pass by silently skipping everything.

``DATABASE_URL`` is only used to reach the server: every test gets a dedicated, freshly
created database that is dropped afterwards, so the shared CI database (where the
workflow runs ``alembic upgrade head``/``check`` itself) is never touched.

Tests that act on the whole server (hold a package reservation, make a candidate and assert
none exists anywhere, end every reservation holder) carry ``pytest.mark.server_wide(role)``
and take turns across xdist workers by role; everything else stays parallel. See
``tests/support/pg_server_wide.py``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support import pg_server_wide as server_wide

from app.core.config import get_settings
from app.db.engine import ASYNCPG_SERVER_SETTINGS

# A server time zone other than UTC proves the application never relies on it.
SESSION_TIME_ZONE = "America/Los_Angeles"
_TURN = pytest.StashKey["server_wide.Turn | None"]()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        f"{server_wide.MARKER}(role): acts on the whole PostgreSQL server; takes turns by role "
        f"({', '.join(server_wide.ROLES)})",
    )


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    """Hold the server's turn around setup, call and teardown of a marked test.

    Outermost, so the wait for the turn is outside pytest-timeout's per-test budget (which
    covers setup and teardown): a test queued behind other workers' tests does not spend its
    own budget waiting.
    """
    role = server_wide.role_of(item)
    if role is None:
        return (yield)
    with server_wide.server_turn(role) as turn:
        item.stash[_TURN] = turn
        return (yield)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    item.stash.setdefault(server_wide.REPORTS, {})[report.when] = report
    return report


@pytest.fixture(autouse=True)
def _server_turn(request) -> Iterator[None]:
    """Report honestly on a marked test: its turn is held, and what an earlier test left."""
    turn = request.node.stash.get(_TURN, None)
    if turn is None:
        yield  # unmarked, or no PostgreSQL server configured (the database fixtures decide)
        return
    if turn.failure is not None or not turn.held():
        pytest.fail(
            f"no {turn.role!r} turn on the shared server after {turn.waited:.0f}s: "
            f"{turn.failure or 'locks not granted'}",
            pytrace=False,
        )
    if turn.owns_candidates():
        databases, roles = turn.debris()
        if databases or roles:
            # Not removed here: whatever left them failed (or should have failed) on its own.
            pytest.fail(
                "the server is not clean before this test: an earlier test left candidate "
                f"databases {databases} and roles {roles}",
                pytrace=False,
            )
    yield
    if not turn.held():
        pytest.fail(f"the {turn.role!r} turn was lost during this test", pytrace=False)


def _server_url() -> URL:
    raw = os.environ.get("DATABASE_URL", "")
    url = make_url(raw) if raw else None
    if url is None or url.get_backend_name() != "postgresql":
        message = "integration tests need DATABASE_URL pointing at PostgreSQL"
        if os.environ.get("HEALTHOS_REQUIRE_POSTGRES") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return url


def _render(url: URL, driver: str) -> str:
    return url.set(drivername=f"postgresql+{driver}").render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def pg_server() -> URL:
    """For tests that reach the server through support.pg_backend, which fails without one."""
    return _server_url()


@contextmanager
def _temporary_database() -> Iterator[str]:
    server = _server_url()
    name = f"healthos_it_{uuid.uuid4().hex[:12]}"
    admin = create_engine(_render(server, "psycopg"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        yield _render(server.set(database=name), "asyncpg")
    finally:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def database_url(monkeypatch) -> Iterator[str]:
    """Create a throwaway database; yields its asyncpg URL and points the app at it."""
    with _temporary_database() as url:
        monkeypatch.setenv("DATABASE_URL", url)
        get_settings.cache_clear()
        try:
            yield url
        finally:
            get_settings.cache_clear()


@pytest.fixture
def other_database_url(database_url) -> Iterator[str]:
    """A database on the same server, without changing the app's configured database."""
    with _temporary_database() as url:
        yield url


@pytest.fixture
def alembic_config(database_url) -> Config:
    # migrations/env.py reads DATABASE_URL through get_settings(), patched above. The
    # loggers its fileConfig() disables are restored by tests/conftest.py's autouse
    # preserved_loggers fixture.
    return Config("alembic.ini")


@pytest.fixture
def migrated(alembic_config) -> Config:
    command.upgrade(alembic_config, "head")
    return alembic_config


@pytest_asyncio.fixture
async def pg_sessions(database_url, migrated) -> AsyncIterator[async_sessionmaker]:
    engine = create_async_engine(
        database_url,
        # The application's own session settings (JIT off), as its engine sends them.
        connect_args={
            "server_settings": {"TimeZone": SESSION_TIME_ZONE, **ASYNCPG_SERVER_SETTINGS}
        },
    )
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
