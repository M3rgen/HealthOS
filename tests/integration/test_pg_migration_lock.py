"""Exercise the database-scoped advisory lock over real migration commands."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from alembic import command
from alembic.util import CommandError
from sqlalchemy import Engine, create_engine, event, pool, text
from support.apple_migration import (
    install_historical,
    rows_snapshot,
    seed,
    set_stamp,
    upgrade_snapshot,
)
from support.migration_chain import APPLE_TABLES, HEAD

from app.db import migration_lock

pytestmark = pytest.mark.integration

CORE_0040 = "20261115_0040"


@pytest.fixture
def engine(database_url):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        yield engine
    finally:
        engine.dispose()


def _run_upgrade(url, *, timeout):
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env=os.environ | {"DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _await_autocommit(process, barrier):
    deadline = time.monotonic() + 10
    while not (barrier / "inside-autocommit").exists():
        assert process.poll() is None, "first migration exited before the autocommit block"
        assert time.monotonic() < deadline, "first migration did not reach the autocommit block"
        time.sleep(0.02)


def _stamp(connection):
    return connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()


def _call_lock(connection, function):
    return connection.scalar(
        text(f"SELECT pg_catalog.{function}(:key)"), {"key": migration_lock.MIGRATION_LOCK_KEY}
    )


def test_session_lock_survives_0041_and_only_blocks_same_database(
    engine, alembic_config, database_url, other_database_url, tmp_path
):
    command.upgrade(alembic_config, CORE_0040)
    with engine.begin() as connection:
        install_historical(connection)
        seed(connection, *APPLE_TABLES)
        set_stamp(connection, "20261115_a007")
        retained = rows_snapshot(connection)

    worker = Path(__file__).resolve().parents[1] / "support" / "pg_migration_barrier.py"
    with subprocess.Popen(
        [sys.executable, str(worker), str(tmp_path)],
        env=os.environ | {"PYTHONPATH": str(Path.cwd())},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as first:
        try:
            _await_autocommit(first, tmp_path)
            _assert_only_same_database_is_blocked(
                engine, alembic_config, database_url, other_database_url
            )
            assert first.poll() is None
            (tmp_path / "resume").touch()
            first.communicate(timeout=12)
            assert first.returncode == 0
        finally:
            if first.poll() is None:
                first.kill()
                first.wait(timeout=5)

    with engine.connect() as connection:
        assert _stamp(connection) == HEAD
        assert rows_snapshot(connection) == retained
        assert _call_lock(connection, "pg_try_advisory_lock") is True
        assert _call_lock(connection, "pg_advisory_unlock") is True


def _assert_only_same_database_is_blocked(engine, alembic_config, database_url, other_database_url):
    with engine.connect() as connection:
        before = upgrade_snapshot(connection)
        assert _stamp(connection) == CORE_0040
    command.current(alembic_config)
    other = _run_upgrade(other_database_url, timeout=10)
    assert other.returncode == 0
    other_engine = create_engine(
        other_database_url.replace("+asyncpg", "+psycopg"), poolclass=pool.NullPool
    )
    with other_engine.connect() as connection:
        assert _stamp(connection) == HEAD
    second = _run_upgrade(database_url, timeout=migration_lock.MIGRATION_LOCK_WAIT + 5)
    assert second.returncode != 0
    assert "Another migration is running on this database (waited 30 seconds)" in second.stderr
    assert "Running upgrade" not in second.stderr
    with engine.connect() as connection:
        assert upgrade_snapshot(connection) == before


@pytest.mark.parametrize(
    ("operation", "args", "kwargs"),
    [
        (command.downgrade, ("base",), {}),
        (command.stamp, ("base",), {"purge": True}),
        (command.ensure_version, (), {}),
    ],
    ids=["downgrade", "stamp-purge", "ensure-version"],
)
def test_other_migration_writers_take_the_lock_before_inspecting_the_stamp(
    engine, migrated, monkeypatch, operation, args, kwargs
):
    def reject_version_access(_conn, _cursor, statement, _params, _context, _many):
        assert "alembic_version" not in statement

    monkeypatch.setattr(migration_lock, "MIGRATION_LOCK_WAIT", 0.2)
    with engine.connect() as holder:
        assert _call_lock(holder, "pg_try_advisory_lock") is True
        holder.rollback()
        try:
            event.listen(Engine, "before_cursor_execute", reject_version_access)
            with pytest.raises(RuntimeError, match="Another migration is running"):
                operation(migrated, *args, **kwargs)
        finally:
            event.remove(Engine, "before_cursor_execute", reject_version_access)
            assert _call_lock(holder, "pg_advisory_unlock") is True
        assert _stamp(holder) == HEAD


def test_read_only_commands_ignore_the_migration_lock(engine, migrated, monkeypatch):
    monkeypatch.setattr(migration_lock, "MIGRATION_LOCK_WAIT", 0.2)
    with engine.connect() as holder:
        assert _call_lock(holder, "pg_try_advisory_lock") is True
        holder.rollback()
        try:
            command.current(migrated, check_heads=True)
            command.history(migrated, indicate_current=True)
            command.heads(migrated)
            command.check(migrated)
        finally:
            assert _call_lock(holder, "pg_advisory_unlock") is True


def test_failed_migration_releases_the_session_lock(engine, alembic_config):
    with pytest.raises(CommandError, match="Can't locate revision"):
        command.upgrade(alembic_config, "fixture_unknown_revision")
    with engine.connect() as connection:
        assert _call_lock(connection, "pg_try_advisory_lock") is True
        assert _call_lock(connection, "pg_advisory_unlock") is True
    command.upgrade(alembic_config, "head")
    with engine.connect() as connection:
        assert _stamp(connection) == HEAD
