"""PostgreSQL: migration 0065 leaves no replaced token body in the live database files."""

import asyncio
import time
import uuid
from hashlib import sha256

import psycopg
import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.migration_chain import (
    DAILY_VALIDITY,
    HEAD,
    TOKEN_PLACEHOLDER,
    TOKEN_REWRITE,
    TOKEN_REWRITE_MIGRATION,
)
from support.pg_client import client_tools as client_tools
from support.token_placeholder import (
    EXCHANGES,
    assert_guarded,
    execute,
    garmin_checks,
    revision,
    rows,
    seed,
    sync_engine,
    trigger_rows,
)
from test_package_verify_export import copied_cli as copied_cli
from test_package_verify_export import snapshot, verified
from test_pg_drill_evidence import _archive, _restore

from app.garmin.exchange import REDACTED_BODY
from app.services.archive.archive_verification import verify_archive
from app.services.archive.package import load
from app.services.archive.raw_history_verification import verify_guards
from scripts import package_target as target

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
BUSY = "another transaction has been open since before this step"
RESPONSES = "garmin_api_responses"
LEDGER = "archive_redactions"


def _invented(name: str, size: int) -> bytes:
    """Invented bytes nothing can compress, so that a stored copy can be found again."""
    blocks = (sha256(f"{name}/{n}".encode()).digest() for n in range(size // 32 + 1))
    return b"".join(blocks)[:size]


def _exchange(kind: str, body: bytes):
    return (kind, 200, body, sha256(body).hexdigest(), len(body))


# One body in the row itself and one in the TOAST table, at least one piece of each chunk.
INLINE, TOASTED = _invented("inline", 1000), _invented("toasted", 6000)
OLD = {"inline": INLINE[500:548]} | {
    f"toast chunk {n}": TOASTED[1996 * n + 200 : 1996 * n + 248] for n in range(3)
}
KEPT = _invented("kept", 6000)
REPLACED = {11: _exchange("token", INLINE), 12: _exchange("token", TOASTED)}
ARCHIVE = {
    **{key: EXCHANGES[key] for key in (2, 3)},
    **REPLACED,
    13: _exchange("sleep", KEPT),
}
FILES = text(
    "SELECT name FROM (SELECT oid FROM pg_database WHERE datname = current_database()) d, "
    "LATERAL pg_ls_dir('base/' || d.oid) name WHERE position(CAST(:piece AS bytea) IN "
    "pg_read_binary_file('base/' || d.oid || '/' || name, true)) > 0"
)
WRITING = "SELECT pg_snapshot_xmin(pg_current_snapshot()) < CAST(:start AS xid8)"
OWN_FILES = text(
    "SELECT pg_relation_filenode(oid)::text, pg_relation_filenode(reltoastrelid)::text "
    f"FROM pg_class WHERE oid = '{RESPONSES}'::regclass"
)


def _files_with(engine, pieces=OLD) -> dict[str, set[str]]:
    """Which files of this database, of any relation, hold each piece on disk."""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.exec_driver_sql("CHECKPOINT")
        return {
            name: set(connection.execute(FILES, {"piece": piece}).scalars())
            for name, piece in pieces.items()
        }


def _own_files(engine) -> tuple[str, str]:
    with engine.connect() as connection:
        heap, toast = connection.execute(OWN_FILES).one()
        return heap, toast


def _own_triggers(engine) -> list[tuple]:
    return [row for row in trigger_rows(engine) if row[0] in (RESPONSES, LEDGER)]


def _vacuum(engine, statement: str) -> None:
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.exec_driver_sql(statement)


def _until_quiet(step):
    """``step``, again while another test's open transaction on this shared server refuses it.

    Any transaction on the server holds old row versions back, also one in another database."""
    deadline = time.monotonic() + 200
    while True:
        try:
            return step()
        except RuntimeError as error:
            if BUSY not in str(error) or time.monotonic() > deadline:
                raise


def _assert_old_bodies_on_disk(engine) -> None:
    heap, toast = _own_files(engine)
    assert _files_with(engine) == {name: {heap if name == "inline" else toast} for name in OLD}


def _assert_finished(engine, before, expected=HEAD) -> None:
    assert revision(engine) == expected
    assert _files_with(engine) == dict.fromkeys(OLD, set())
    # Not vacuous: the body nothing replaced is still found, in the new files.
    assert _files_with(engine, {"kept": KEPT[200:248]}) == {"kept": {_own_files(engine)[1]}}
    assert rows(engine) == [
        {**row, "body": REDACTED_BODY} if row["id"] in REPLACED else row for row in before
    ]
    assert [row["row_id"] for row in rows(engine, LEDGER)] == list(REPLACED)


@pytest.fixture
def archive(database_url, alembic_config):
    """(engine, alembic config, rows as seeded) of a database at 0064 with two replaced bodies."""
    command.upgrade(alembic_config, DAILY_VALIDITY)
    engine = sync_engine(database_url)
    try:
        seed(engine, ARCHIVE)
        before = rows(engine)
        command.upgrade(alembic_config, TOKEN_PLACEHOLDER)
        yield engine, alembic_config, before
    finally:
        engine.dispose()


def test_pg_rewrite_leaves_no_old_body_in_the_database_files(archive, database_url, capsys):
    engine, config, before = archive
    triggers = trigger_rows(engine)
    _assert_old_bodies_on_disk(engine)
    _vacuum(engine, f"VACUUM {RESPONSES}")
    # A plain VACUUM may write over the heap page's free space; the TOAST pages keep all of it.
    left = {name for name, files in _files_with(engine).items() if files}
    assert left >= OLD.keys() - {"inline"}, "a plain VACUUM erased the bodies after all"
    capsys.readouterr()

    _until_quiet(lambda: command.upgrade(config, TOKEN_REWRITE))

    _assert_finished(engine, before, TOKEN_REWRITE)
    assert (
        f"{TOKEN_REWRITE}: {RESPONSES} rewritten without the replaced bodies"
        in capsys.readouterr().out
    )
    assert trigger_rows(engine) == triggers
    assert_guarded(engine, RESPONSES)
    checks = garmin_checks(database_url)
    assert (checks.checked, checks.mismatches, checks.unavailable) == (2, 0, 3)


def test_pg_one_upgrade_replaces_and_rewrites(database_url, alembic_config):
    command.upgrade(alembic_config, DAILY_VALIDITY)
    engine = sync_engine(database_url)
    try:
        seed(engine, ARCHIVE)
        before = rows(engine)
        _until_quiet(lambda: command.upgrade(alembic_config, "head"))
        _assert_finished(engine, before)
    finally:
        engine.dispose()


def test_pg_without_a_replaced_body_nothing_is_rewritten(database_url, alembic_config, capsys):
    command.upgrade(alembic_config, DAILY_VALIDITY)
    engine = sync_engine(database_url)
    try:
        seed(engine, {key: EXCHANGES[key] for key in (2, 3, 4)})
        files = _own_files(engine)
        _until_quiet(lambda: command.upgrade(alembic_config, TOKEN_REWRITE))
        # A ledger whose rows are not here, as a package import leaves it.
        command.downgrade(alembic_config, TOKEN_PLACEHOLDER)
        execute(
            engine,
            f"INSERT INTO {LEDGER} (table_name, row_id, revision, body_sha256, body_size, reason) "
            f"VALUES ('{RESPONSES}', 900, '{TOKEN_PLACEHOLDER}', repeat('a', 64), 1, 'invented')",
        )
        _until_quiet(lambda: command.upgrade(alembic_config, TOKEN_REWRITE))
        assert revision(engine) == TOKEN_REWRITE and _own_files(engine) == files
        assert "rewritten" not in capsys.readouterr().out
    finally:
        engine.dispose()


@pytest.mark.parametrize("held", ["lock", "snapshot"])
def test_pg_interrupted_rewrite_finishes_on_the_next_upgrade(archive, held):
    engine, config, before = archive
    triggers, ledger, files = trigger_rows(engine), rows(engine, LEDGER), _own_files(engine)
    with engine.connect() as other:
        if held == "lock":
            other.execute(text(f"SELECT count(*) FROM {RESPONSES}"))
            message = rf"could not be rewritten \(LockNotAvailable\).*{TOKEN_PLACEHOLDER}"
        else:
            other.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            other.execute(text("SELECT count(*) FROM steps"))
            # Give this read an older snapshot, as when 0064 commits with a reader open.
            # Without another writer an idle server may still have the same xid horizon.
            with engine.begin() as advance:
                advance.execute(text("SELECT pg_current_xact_id()"))
            message = rf"another transaction has been open.*{TOKEN_PLACEHOLDER}"
        with pytest.raises(RuntimeError, match=message):
            if held == "lock":
                _until_quiet(lambda: command.upgrade(config, "head"))
            else:
                command.upgrade(config, "head")
        assert revision(engine) == TOKEN_PLACEHOLDER and _own_files(engine) == files
        assert trigger_rows(engine) == triggers and rows(engine, LEDGER) == ledger
        _assert_old_bodies_on_disk(engine)
    _until_quiet(lambda: command.upgrade(config, "head"))
    _assert_finished(engine, before)
    assert trigger_rows(engine) == triggers and rows(engine, LEDGER) == ledger


def test_pg_old_snapshot_is_why_the_step_waits(archive):
    """Control: with a snapshot from before the change open, VACUUM FULL copies the old bodies."""
    engine, config, _ = archive
    command.downgrade(config, TOKEN_PLACEHOLDER)
    with engine.connect() as reader:
        reader.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        reader.execute(text("SELECT count(*) FROM steps"))
        execute(
            engine,
            f"ALTER TABLE {RESPONSES} DISABLE TRIGGER {RESPONSES}_append_only",
            f"UPDATE {RESPONSES} SET body = 'x' WHERE id = 13",
            f"ALTER TABLE {RESPONSES} ENABLE ALWAYS TRIGGER {RESPONSES}_append_only",
        )
        _vacuum(engine, f"VACUUM FULL {RESPONSES}")
        assert _files_with(engine, {"kept": KEPT[200:248]})["kept"]
    deadline = time.monotonic() + 200
    while _files_with(engine, {"kept": KEPT[200:248]})["kept"]:
        assert time.monotonic() < deadline
        _vacuum(engine, f"VACUUM FULL {RESPONSES}")


@pytest.mark.parametrize("arm", ["snapshot", "writer", "writer-elsewhere"])
@pytest.mark.parametrize(
    ("backend_type", "query", "expected"),
    [
        (None, None, "session"),
        ("autovacuum worker", "autovacuum: ANALYZE public.steps", "autovacuum"),
        ("autovacuum worker", "autovacuum: VACUUM ANALYZE public.steps", "autovacuum"),
        ("autovacuum worker", "autovacuum: VACUUM public.steps", "nobody"),
    ],
)
def test_pg_holder_query_tells_sessions_from_autovacuum(
    database_url, other_database_url, arm, backend_type, query, expected
):
    """A real transaction of each kind; only its row in pg_stat_activity is relabelled."""
    engine, other = sync_engine(database_url), sync_engine(other_database_url)
    try:
        with (
            (other if arm == "writer-elsewhere" else engine).connect() as holder,
            engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection,
        ):
            if arm == "snapshot":
                holder.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                holder.execute(text("SELECT 1"))
            else:
                holder.execute(text("SELECT pg_current_xact_id()"))
            pid = holder.scalar(text("SELECT pg_backend_pid()"))
            # Something commits after the holder began, as 0064 does.
            connection.execute(text("SELECT pg_current_xact_id()"))
            start = connection.scalar(text(TOKEN_REWRITE_MIGRATION.NOW_SQL))
            if arm == "snapshot":
                # Other tests' writers on this shared server would count as sessions.
                deadline = time.monotonic() + 200
                while connection.scalar(text(WRITING), {"start": start}):
                    assert time.monotonic() < deadline
                    time.sleep(0.1)
            # Before pg_catalog on the search path; the shared server's other backends stay out.
            connection.exec_driver_sql(
                "CREATE TEMP TABLE pg_stat_activity AS SELECT pid, datid, datname, backend_xid, "
                "backend_xmin, backend_type, query FROM pg_catalog.pg_stat_activity "
                f"WHERE pid = {pid}"
            )
            if backend_type is not None:
                connection.execute(
                    text(
                        "UPDATE pg_temp.pg_stat_activity SET backend_type = :type, query = :query"
                    ),
                    {"type": backend_type, "query": query},
                )
            found = TOKEN_REWRITE_MIGRATION._holders(connection, start)
            if expected == "nobody" and arm != "snapshot":
                # Not found as a holder, yet something wrote: never mistaken for autovacuum.
                assert found == (True, False)
            else:
                assert found == (expected == "session", expected == "autovacuum")
    finally:
        engine.dispose()
        other.dispose()


def test_pg_rewrite_without_its_stamp_runs_again(archive):
    """Stopped between the rewrite and the stamp: the step repeats, the ledger does not."""
    engine, config, before = archive
    ledger = rows(engine, LEDGER)
    _until_quiet(lambda: command.upgrade(config, TOKEN_REWRITE))
    command.stamp(config, TOKEN_PLACEHOLDER)
    _until_quiet(lambda: command.upgrade(config, "head"))
    _assert_finished(engine, before)
    assert rows(engine, LEDGER) == ledger


def test_pg_skipped_rewrite_is_an_error(archive, database_url):
    """Without the right to it PostgreSQL only warns and leaves the table as it was."""
    engine, _, _ = archive
    role = f"healthos_it_{uuid.uuid4().hex[:12]}"
    execute(engine, f"CREATE ROLE {role}", f"GRANT SELECT ON {RESPONSES} TO {role}")
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(f"SET ROLE {role}")
            with pytest.raises(RuntimeError, match="PostgreSQL skipped the rewrite"):
                _until_quiet(lambda: TOKEN_REWRITE_MIGRATION._rewrite(connection))
            connection.exec_driver_sql("RESET ROLE")
    finally:
        execute(engine, f"DROP OWNED BY {role}", f"DROP ROLE {role}")


def _catalogue(url: str) -> tuple:
    """The definitions the package target check compares, and the pinned guard inventory."""
    with target.inspection_connection(make_url(url)) as connection:
        found = target._raw(connection)[0], target._catalogue_digest(connection)
    with psycopg.connect(url.replace("+asyncpg", "")) as connection:
        load._check_guards(connection, TOKEN_REWRITE)
        missing = connection.execute(
            "SELECT count(*) FROM pg_attribute WHERE atthasmissing "
            f"AND attrelid = '{RESPONSES}'::regclass"
        ).fetchone()
    return *found, missing


def test_pg_rewrite_changes_no_definition_verification_reads(
    archive, database_url, other_database_url, client_tools, copied_cli, tmp_path
):
    engine, config, _ = archive
    before = _catalogue(database_url)
    _until_quiet(lambda: command.upgrade(config, TOKEN_REWRITE))
    assert _catalogue(database_url) == before and before[-1] == (0,)

    dump = tmp_path / "archive.dump"
    dump.write_bytes(_archive(client_tools, schema_only=False))
    with dump.open("rb") as spool:
        _restore(client_tools, make_url(other_database_url).database, spool)
    restored = sync_engine(other_database_url)
    try:
        assert rows(restored) == rows(engine) and rows(restored, LEDGER) == rows(engine, LEDGER)
        # A restore respells some WHEN clauses elsewhere; verify_guards below reads those.
        assert _own_triggers(restored) == _own_triggers(engine) != []
        assert _files_with(restored) == dict.fromkeys(OLD, set())
    finally:
        restored.dispose()

    async def check(url):
        sessions = create_async_engine(url)
        try:
            maker = async_sessionmaker(sessions, expire_on_commit=False)
            async with maker() as session:
                assert await verify_guards(session) == []
            async with maker() as session:
                *_, errors, _notes, _failed = await verify_archive(session)
                assert errors == []
            path = tmp_path / f"{make_url(url).database}.zip"
            await verified(copied_cli, path, await snapshot(maker, path))
        finally:
            await sessions.dispose()

    for url in (database_url, other_database_url):
        asyncio.run(check(url))
