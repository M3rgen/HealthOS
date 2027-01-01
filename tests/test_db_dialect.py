"""The shared UPSERT helper retains both dialects and caller-owned transactions."""

import asyncio
import io
import signal
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event, literal, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.dialects.postgresql.asyncpg import (
    AsyncAdapt_asyncpg_cursor,
    AsyncAdapt_asyncpg_ss_cursor,
    PGDialect_asyncpg,
)
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from app.cli import package_commands
from app.db.dialect import PostgreSQL, database, dialect_insert
from app.models.state import FetchRound, fetch_round_start


@pytest.mark.parametrize("dialect", [postgresql.dialect(), sqlite.dialect()])
def test_dialect_insert_supports_both_conflict_actions(dialect):
    session = Mock(spec=AsyncSession)
    session.get_bind.return_value.dialect = dialect
    statement = dialect_insert(session, FetchRound.__table__).values(
        kind="sync", key="steps", started_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    ignored = statement.on_conflict_do_nothing(index_elements=["kind", "key"])
    updated = statement.on_conflict_do_update(
        index_elements=["kind", "key"], set_={"started_at": statement.excluded.started_at}
    )
    target = f"(kind, {dialect.identifier_preparer.quote('key')})"
    assert f"ON CONFLICT {target} DO NOTHING" in str(ignored.compile(dialect=dialect))
    assert f"ON CONFLICT {target} DO UPDATE SET started_at = excluded.started_at" in str(
        updated.compile(dialect=dialect)
    )


def test_dialect_insert_rejects_unsupported_database():
    session = Mock(spec=AsyncSession)
    session.get_bind.return_value.dialect.name = "unsupported"
    with pytest.raises(RuntimeError, match="^Unsupported database dialect: unsupported$"):
        dialect_insert(session, FetchRound.__table__)


def _recording_pg_engine(portal):
    dialect = PGDialect_asyncpg(dbapi=PGDialect_asyncpg.import_dbapi())
    driver = Mock(_execute_mutex=asyncio.Lock())
    statement = SimpleNamespace(
        cursor=AsyncMock(return_value=portal),
        fetch=AsyncMock(return_value=[(1,)]),
        get_statusmsg=lambda: "SELECT 1",
    )
    column = SimpleNamespace(name="n", type=SimpleNamespace(oid=23))
    driver._prepare = AsyncMock(return_value=(statement, [column]))
    driver.cursor.side_effect = lambda *, server_side=False: (
        AsyncAdapt_asyncpg_ss_cursor(driver) if server_side else AsyncAdapt_asyncpg_cursor(driver)
    )
    engine = Engine(StaticPool(lambda: driver), dialect, make_url("postgresql+asyncpg://"))
    return AsyncEngine(engine), driver


@pytest.mark.parametrize("single_row", [False, True])
@pytest.mark.parametrize("close_fails", [False, True])
async def test_archive_first_fetch_error_closes_the_portal(single_row, close_fails):
    decode_error = ValueError("synthetic decoder error on first fetch")
    portal = SimpleNamespace(
        _portal_name="synthetic",
        fetch=AsyncMock(side_effect=decode_error),
        _close_portal=AsyncMock(
            side_effect=OSError("synthetic close error") if close_fails else None
        ),
    )
    engine, _ = _recording_pg_engine(portal)
    try:
        async with (
            AsyncSession(engine) as session,
            session.begin(),
            PostgreSQL().archive_streams(session),
        ):
            statement = select(literal(1).label("n"))
            transaction = session.get_transaction()
            with pytest.raises(ValueError) as caught:
                await session.stream(
                    statement,
                    execution_options={
                        "yield_per": 1 if single_row else 2,
                        "single_row_stream": single_row,
                    },
                )
            assert caught.value is decode_error
            portal.fetch.assert_awaited_once_with(1 if single_row else 50)
            portal._close_portal.assert_awaited_once()
            assert session.get_transaction() is transaction
            assert await session.scalar(statement) == 1
    finally:
        await engine.dispose()


async def test_sigterm_bounds_stalled_archive_portal_close(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def stalled_close(seconds):
        entered.set()
        async with asyncio.timeout(seconds):
            await release.wait()

    portal = SimpleNamespace(
        _portal_name="synthetic",
        fetch=AsyncMock(return_value=[(1,)]),
        _close_portal=AsyncMock(side_effect=stalled_close),
    )
    engine, driver = _recording_pg_engine(portal)
    invalidated = Mock()
    event.listen(engine.sync_engine, "invalidate", invalidated)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        async with AsyncSession(engine) as session:

            async def close_stream(sink, options, *, plan):
                async with session.begin(), PostgreSQL().archive_streams(session):
                    result = await session.stream(select(literal(1).label("n")))
                    await result.close()

            monkeypatch.setattr(package_commands, "_export", close_stream)
            task = asyncio.create_task(
                package_commands._export_until_term(
                    io.BytesIO(),
                    package_commands.ExportOptions(),
                    plan=False,
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), 2)
                signal.raise_signal(signal.SIGTERM)
                done, _ = await asyncio.wait({task}, timeout=3)
                assert task in done, "export was still waiting for the portal-close reply"
                with pytest.raises(package_commands._ExportTerminated):
                    task.result()
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
            assert not session.in_transaction()
        portal._close_portal.assert_awaited_once_with(1)
        driver._connection.terminate.assert_called_once()
        invalidated.assert_called_once()
        assert signal.getsignal(signal.SIGTERM) is previous
    finally:
        await engine.dispose()


async def test_fetch_round_resume_restart_and_rollback(sessions):
    first = datetime(2026, 1, 1, tzinfo=UTC)
    later = first + timedelta(hours=1)
    async with sessions.begin() as session:
        assert await fetch_round_start(session, "sync", "steps", fresh=True, now=first) == first
    async with sessions() as session:
        resumed = await fetch_round_start(session, "sync", "steps", fresh=False, now=later)
        assert resumed.replace(tzinfo=UTC) == first
        assert await fetch_round_start(session, "sync", "steps", fresh=True, now=later) == later
        await session.flush()
        await fetch_round_start(session, "sync", "heart_rate", fresh=True, now=later)
        await session.rollback()
    async with sessions() as session:
        stored = await session.get(FetchRound, ("sync", "steps"))
        assert stored.started_at.replace(tzinfo=UTC) == first
        assert await session.get(FetchRound, ("sync", "heart_rate")) is None


async def test_cancelled_sqlite_readonly_query_preserves_the_in_memory_database():
    engine = create_async_engine("sqlite+aiosqlite://")
    statement = "SELECT value FROM fixture_data"

    def cancel_query(conn, cursor, sql, params, ctx, many):
        if sql == statement:
            assert (task := asyncio.current_task()) is not None
            task.cancel("fixture deadline")

    async def read():
        async with (
            AsyncSession(engine) as session,
            database(session).readonly(session, repeatable=True),
        ):
            await session.execute(text(statement))

    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("CREATE TABLE fixture_data (value INTEGER)")
            await connection.exec_driver_sql("INSERT INTO fixture_data VALUES (17)")
        event.listen(engine.sync_engine, "before_cursor_execute", cancel_query)
        try:
            with pytest.raises(asyncio.CancelledError, match="^fixture deadline$"):
                await asyncio.create_task(read())
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", cancel_query)
        async with engine.begin() as connection:
            assert (await connection.exec_driver_sql(statement)).scalar_one() == 17
            assert (await connection.exec_driver_sql("PRAGMA query_only")).scalar_one() == 0
            await connection.exec_driver_sql("INSERT INTO fixture_data VALUES (23)")
    finally:
        await engine.dispose()


def test_production_imports_do_not_install_sqlite():
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from types import SimpleNamespace
from sqlalchemy import create_mock_engine
import app.models
from app.db.base import Base
from app.db.dialect import DATABASES, for_bind

def ddl(backend):
    statements = []
    engine = create_mock_engine(backend + '://', lambda sql, *a, **k:
                statements.append(str(sql.compile(dialect=engine.dialect))))
    Base.metadata.create_all(engine, checkfirst=False)
    return statements

before = ddl('postgresql')
assert not any(sql.startswith(('CREATE TRIGGER', 'CREATE VIEW')) for sql in ddl('sqlite'))
assert set(DATABASES) == {'postgresql'}
try:
    for_bind(SimpleNamespace(dialect=SimpleNamespace(name='sqlite')))
except RuntimeError as exc:
    assert str(exc) == 'Unsupported database dialect: sqlite'
else:
    raise AssertionError('SQLite was installed by production imports')
sys.path.insert(0, 'tests')
from support.sqlite_database import install
install()
assert ddl('postgresql') == before
from app.models import apple, plugin_archive, plugin_metric_history, plugins, sleep_choices
from app.models import apple_packages, archive_redactions, context_journal, package_imports
from support import sqlite_guards
from support.migration_chain import (
    DAILY_VALIDITY_MIGRATION, NO_REPLACE_MIGRATION, PLUGIN_NO_REPLACE_MIGRATION, SELECTED_MIGRATION,
)
triggers = {sql for sql in ddl('sqlite') if sql.startswith('CREATE TRIGGER')}
plugin_triggers = {sql for model in (plugin_archive, plugins) for sql in sqlite_guards.ddl(model)}
assert len(plugin_triggers) == 21 and plugin_triggers <= triggers
apple_triggers = {sql for _, sql in sqlite_guards.definitions(apple.GUARDS).values()}
assert len(apple_triggers) == 4 and apple_triggers <= triggers
metric_triggers = {
    sql for _, sql in sqlite_guards.definitions(plugin_metric_history.GUARDS).values()
}
assert len(metric_triggers) == 3 and metric_triggers <= triggers
choice_triggers = {sql for _, sql in sqlite_guards.definitions(sleep_choices.GUARDS).values()}
assert len(choice_triggers) == 2 and choice_triggers <= triggers
package_triggers = {sql for _, sql in sqlite_guards.definitions(apple_packages.GUARDS).values()}
assert len(package_triggers) == 4 and package_triggers <= triggers
journal_triggers = {sql for _, sql in sqlite_guards.definitions(context_journal.GUARDS).values()}
assert len(journal_triggers) == 7 and journal_triggers <= triggers
receipt_triggers = {sql for _, sql in sqlite_guards.definitions(package_imports.GUARDS).values()}
assert len(receipt_triggers) == 3 and receipt_triggers <= triggers
ledger_triggers = {sql for _, sql in sqlite_guards.definitions(archive_redactions.GUARDS).values()}
assert len(ledger_triggers) == 3 and ledger_triggers <= triggers
selected_triggers = {
    sql for table, sql in DAILY_VALIDITY_MIGRATION.IMMEDIATE_TRIGGERS.values()
    if table in SELECTED_MIGRATION.EXTRA_OPERATIONS
}
assert len(selected_triggers) == 8 and selected_triggers <= triggers
replacement_triggers = {sql for _, sql in NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL.values()}
assert len(replacement_triggers) == 28 and replacement_triggers <= triggers
plugin_replacement_triggers = {
    sql for _, sql in PLUGIN_NO_REPLACE_MIGRATION.SQLITE_TRIGGER_SQL.values()
}
assert len(plugin_replacement_triggers) == 5 and plugin_replacement_triggers <= triggers
assert len(
    triggers - plugin_triggers - apple_triggers - metric_triggers - choice_triggers
    - package_triggers - journal_triggers - selected_triggers - replacement_triggers
    - receipt_triggers - plugin_replacement_triggers - ledger_triggers
) == 104
""",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


async def test_postgres_controls_and_retry_scope_keep_the_callers_transaction():
    from unittest.mock import AsyncMock

    from sqlalchemy import Integer, column, text

    from app.db.dialect import database

    session = Mock(spec=AsyncSession)
    session.get_bind.return_value.dialect = postgresql.dialect()
    session.execute = AsyncMock()
    adapter = database(session)
    statement = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    await adapter.control(session, statement)
    session.execute.assert_awaited_once_with(statement, None)
    assert adapter.attempt_scope(session, 8) == (8, session.begin_nested)
    criterion = adapter.among(column("value", Integer()), list(range(5_000)))
    compiled = criterion.compile(dialect=postgresql.dialect())
    assert "ANY" in str(compiled) and len(compiled.params) == 1
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


@pytest.mark.parametrize(
    "row, expected",
    [
        ((True, True, True, True), "superuser"),
        ((False, True, False, False), "privileged_role"),
        ((False, False, True, False), "privileged_role"),
        ((False, True, True, True), "privileged_role"),
        ((False, False, False, True), "schema_owner"),
        ((False, False, False, False), None),
        (None, None),
    ],
    ids=["superuser", "attribute", "borrowed", "precedence", "owner", "restricted", "no-role"],
)
async def test_database_dispatch_accepts_keyword_sessions(row, expected):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.db.role_check import database_role_risk

    session = Mock(spec=AsyncSession)
    session.get_bind.return_value.dialect = postgresql.dialect()
    session.execute = AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: row))
    assert await database_role_risk(session=session) == expected
    session.execute.assert_awaited_once()


async def test_database_clock_shares_the_application_test_clock(monkeypatch):
    from support.clock import freeze_app_clock

    from app.services.identities.source_chain_repository import database_now

    session = Mock(spec=AsyncSession)
    session.get_bind.return_value.dialect = sqlite.dialect()
    at = datetime(2026, 1, 1, tzinfo=UTC)
    freeze_app_clock(monkeypatch, at)
    assert await database_now(session) == at
