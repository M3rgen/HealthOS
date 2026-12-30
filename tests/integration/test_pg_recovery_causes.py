"""The names of a failed recovery step, from what PostgreSQL, Alembic and psql really write."""

import json
import os
import subprocess
import sys
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from support.pg_client import DOCKER
from support.pg_client import client_tools as client_tools

from scripts import restore_archive as restore
from scripts.recovery_limits import StepLimit, explain
from scripts.recovery_resources import Engine, RecoveryError

pytestmark = pytest.mark.integration
BEFORE = "20261211_0062_plugin_no_replace"
TABLE = "raw_health_data"


@contextmanager
def _engine(database_url):
    engine = create_engine(database_url.replace("+asyncpg", "+psycopg"))
    try:
        yield engine
    finally:
        engine.dispose()


@contextmanager
def _held(engine, mode):
    """Another session's lock on one table, as a vacuum or a lock taken by hand."""
    with engine.connect() as conn:
        conn.exec_driver_sql(f"LOCK TABLE public.{TABLE} IN {mode} MODE")
        yield
        conn.rollback()


def _target(client):
    """A real target whose ``docker exec`` reaches the test server's own client."""

    def run(*argv, data, timeout, errors=None):
        options = argv[3].removeprefix("PGOPTIONS=")
        stop = ("-v", "ON_ERROR_STOP=1")
        return _psql(client, client.user, options, data, *stop, timeout=timeout).stdout

    receipts = SimpleNamespace(plan=None, get=lambda _role: SimpleNamespace(id="a" * 64))
    target = restore.Target(SimpleNamespace(run=run), receipts)
    target.check = lambda: "a" * 64
    return target


def _core(client, database_url, tables, at_verify=lambda: None):
    """``verify_core`` with the migration run for real in a process of its own."""

    def job(task, **kwargs):
        if task.role == "release":
            heads = subprocess.check_output([sys.executable, "-m", "alembic", "heads"], text=True)
            return json.dumps([[heads.split()[0]], tables, []]).encode()
        if task.role == "verify":
            at_verify()
        if task.role != "migrate":
            return b""
        local = object.__new__(Engine)
        local.id, local.command = "engine", [sys.executable, "-m"]
        local.env = os.environ | {"DATABASE_URL": database_url}
        local._identity = lambda: "engine"
        return local.run("alembic", *task.arguments, timeout=240, errors=kwargs["errors"])

    target = _target(client)
    target.job = job
    # The settings file is the recovery container's own; this server has none.
    target.resume_autovacuum = lambda: None
    return restore.verify_core(target, [BEFORE], restore.Credentials("owner", "runtime"))


def test_a_migration_refused_by_a_table_lock_says_so(database_url, alembic_config, client_tools):
    command.upgrade(alembic_config, BEFORE)
    with _engine(database_url) as engine:
        with _held(engine, "SHARE UPDATE EXCLUSIVE"):
            with pytest.raises(RecoveryError, match="migrate_failed") as refused:
                _core(client_tools, database_url, [TABLE])
        named, nature, advice, hidden = explain(refused.value)
        assert named.startswith("Migration, exit 1: a table it needs is locked by another session")
        assert "autovacuum" not in named and " / Göç, çıkış 1: " in named
        # Whoever holds it, it is not automatic vacuum: recovery keeps that off by itself.
        assert nature.startswith("Temporary: a new attempt can pass")
        assert advice.startswith("Recovery keeps automatic vacuum off until the migrations end")
        assert hidden.startswith("Unrecognized lines, not shown")
        assert TABLE not in named + nature + hidden
        with engine.connect() as conn:
            stamp = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert stamp == BEFORE
        # Nothing but the lock was in the way.
        assert _core(client_tools, database_url, [TABLE]) is None
        with pytest.raises(RecoveryError, match="migrate_failed") as missing:
            _core(client_tools, database_url, [TABLE, "synthetic_missing"])
    assert explain(missing.value)[0].startswith("The migrated database differs from the release")


def _psql(client, user, options, data, *variables, timeout=60, password=None):
    """The client's own psql with the options of the caller; both streams are captured."""
    settings = {"PGOPTIONS": options, "PGUSER": user}
    if password is not None:
        # Another login than the client's: over TCP the server asks for that login's password.
        settings["PGPASSWORD"] = password
    arguments = ["-XqAtw", "-d", client.database, *client.address, *variables, "-f", "-"]
    if client.container:
        passed = [item for key, value in settings.items() for item in ("-e", f"{key}={value}")]
        argv = [DOCKER, "exec", "-i", *passed, client.container, "psql"]
    else:
        argv = [f"{client.bin_dir}/psql"]
    return subprocess.run(
        [*argv, *arguments],
        input=data,
        env=client.env | settings,
        capture_output=True,
        check=True,
        timeout=timeout,
    )


STATISTICS = """
SELECT count(DISTINCT s.starelid) FROM pg_statistic s JOIN pg_class c ON c.oid = s.starelid
JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'
"""


@pytest.mark.parametrize("revision", [BEFORE, "head"])
def test_a_restored_database_has_statistics_before_it_is_read(
    database_url, other_database_url, alembic_config, client_tools, revision
):
    command.upgrade(alembic_config, revision)
    copy = make_url(other_database_url).database
    with _engine(database_url) as source:
        with source.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE sample AS SELECT generate_series(1, 200) AS id")
            conn.exec_driver_sql("ANALYZE")
            assert conn.exec_driver_sql(STATISTICS).scalar_one() > 0
    archive = f"/tmp/healthos-{uuid.uuid4().hex}.dump"
    source_name = make_url(database_url).database
    client_tools.run("pg_dump", *client_tools.address, "-d", source_name, "-Fc", "-f", archive)
    client_tools.run(
        "pg_restore", *client_tools.address, "-d", copy, *restore.RESTORE_FLAGS, archive
    )
    client_tools.database = copy
    with _engine(other_database_url) as engine:

        def collected():
            with engine.connect() as conn:
                return conn.exec_driver_sql(STATISTICS).scalar_one()

        # pg_restore of PostgreSQL 17 brings none; no other step would collect them.
        assert collected() == 0
        if revision == "head":
            _target(client_tools).analyze(restore.Capacity(1, 1))
            assert collected() > 0
            return
        # Statistics from before a migration would not describe what it rewrote.
        at_verify = []
        _core(client_tools, other_database_url, [TABLE], lambda: at_verify.append(collected()))
        assert at_verify[0] > 0


@pytest.mark.parametrize("paired", [True, False])
def test_row_counts_cancelled_by_the_server_are_a_time_limit(
    database_url, migrated, client_tools, paired
):
    target = _target(client_tools)

    def query(statement):
        return target.sql(statement, checked=True, limit=StepLimit("snapshot", 1))

    inventory = {"tables": [], "alembic_heads": []} if paired else None
    with _engine(database_url) as engine:
        with _held(engine, "ACCESS EXCLUSIVE"):
            with pytest.raises(RecoveryError, match="counts_timeout") as late:
                restore.check_snapshot(query, inventory)
    assert "Time limit reached: restored row counts did not finish in 1 s" in explain(late.value)[0]
    # Without the lock the same call reads the counts and blames only what it compared.
    if paired:
        with pytest.raises(RecoveryError, match="inventory_invalid"):
            restore.check_snapshot(query, inventory)
    else:
        assert restore.check_snapshot(query, inventory)[0]


@pytest.fixture
def observer(database_url, client_tools, tmp_path, monkeypatch, capsys):
    """`compare_live` with a login of its own; only its psql is the test server's client."""
    role = f"observer_{uuid.uuid4().hex[:12]}"
    connection = tmp_path / "compare.json"
    settings = {"host": "db.example", "port": 5432, "database": "health", "user": role}
    connection.write_text(json.dumps(settings | {"password": "synthetic"}))
    connection.chmod(0o600)

    def psql(argv, *, env, **kwargs):
        assert argv[:2] == ["psql", "-XqAtw"] and argv[-2:] == ["-f", "-"]
        options, data, limit = env["PGOPTIONS"], kwargs["input"], kwargs["timeout"]
        login = env["PGPASSWORD"]
        return _psql(client_tools, role, options, data, *argv[2:-2], timeout=limit, password=login)

    module = SimpleNamespace(
        run=psql,
        CalledProcessError=subprocess.CalledProcessError,
        TimeoutExpired=subprocess.TimeoutExpired,
    )
    monkeypatch.setattr(restore, "subprocess", module)

    with _engine(database_url) as engine:

        def run(*statements):
            with engine.begin() as conn:
                for statement in statements:
                    conn.exec_driver_sql(statement)

        def compare(tables=(), *, seconds=60, target="1"):
            summary = restore.Summary(snapshot=(list(tables), []))
            identity = SimpleNamespace(identity=(target, "health", "1"))
            capsys.readouterr()  # what a migration printed before
            restore.compare_live(connection, identity, summary, StepLimit("compare", seconds))
            start, line = capsys.readouterr().out.splitlines()
            assert start.startswith(f"Counting the live rows for at most {seconds + 15} s; ")
            return line

        run(
            f"CREATE ROLE {role} LOGIN PASSWORD 'synthetic'",
            f"GRANT EXECUTE ON FUNCTION pg_control_system() TO {role}",
        )
        try:
            yield SimpleNamespace(role=role, run=run, compare=compare, engine=engine)
        finally:
            run(f"DROP OWNED BY {role}", f"DROP ROLE {role}")


@pytest.mark.parametrize("tables", [0, 1, 2, 3, 40])
def test_live_comparison_gives_a_result_for_any_number_of_tables(observer, tables):
    for number in range(tables):
        observer.run(
            f"CREATE TABLE sample_{number:02} AS SELECT generate_series(1, {number}) AS id",
            f"GRANT SELECT ON sample_{number:02} TO {observer.role}",
        )
    restored = [
        {"schema": "public", "name": f"sample_{number:02}", "kind": "r", "rows": number}
        for number in range(tables)
    ]
    assert observer.compare(restored).startswith("Live counts match / ")
    other = [{"schema": "public", "name": "z", "kind": "r", "rows": 0}]
    if tables:
        other = [*restored[:-1], restored[-1] | {"rows": tables}]
    assert observer.compare(other).startswith("Live counts differ / ")


def test_live_comparison_counts_the_tables_of_this_release(observer, database_url, migrated):
    observer.run(
        f"GRANT USAGE ON SCHEMA public TO {observer.role}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {observer.role}",
    )
    with observer.engine.connect() as conn:

        def query(statement):
            return json.dumps(conn.exec_driver_sql(statement).scalar_one())

        restored, _ = restore.read_snapshot(query)
    assert len(restored) > 20
    assert observer.compare(restored).startswith("Live counts match / ")


def test_live_comparison_names_the_limit_it_met(observer, migrated, monkeypatch):
    observer.run(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {observer.role}")
    with _held(observer.engine, "ACCESS EXCLUSIVE"):
        assert "a table stayed locked for 3 s" in observer.compare()
        monkeypatch.setattr(restore, "COMPARE_LOCK", 9)
        line = observer.compare(seconds=1)
    assert "the live row counts did not finish in 1 s; --time-limit-factor raises" in line
    assert "identity" not in line and "read-only" not in line


def test_live_comparison_names_each_refusal(observer):
    observer.run("CREATE TABLE sample (id int)", f"REVOKE ALL ON sample FROM {observer.role}")
    assert "the login may not read every row of every table" in observer.compare()
    observer.run(f"GRANT SELECT, INSERT ON sample TO {observer.role}")
    assert "access is not read-only: the login may change a table" in observer.compare()
    observer.run(
        f"REVOKE INSERT ON sample FROM {observer.role}",
        f"GRANT UPDATE (id) ON sample TO {observer.role}",
    )
    # A right on one column is a right to write, although the table itself shows none.
    assert "access is not read-only: the login may change a table" in observer.compare()
    observer.run(
        f"REVOKE UPDATE (id) ON sample FROM {observer.role}",
        f"ALTER ROLE {observer.role} CREATEDB",
    )
    assert "access is not read-only: the login holds a server-wide right" in observer.compare()
    observer.run(f"ALTER ROLE {observer.role} NOCREATEDB")
    with observer.engine.connect() as conn:
        same = conn.exec_driver_sql("SELECT system_identifier::text FROM pg_control_system()")
        line = observer.compare(target=same.scalar_one())
    assert "server identity could not be verified: it is the restored copy itself" in line
    assert observer.compare().startswith("Live counts differ / ")
