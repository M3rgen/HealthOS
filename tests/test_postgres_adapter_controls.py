"""The PostgreSQL adapter's transaction controls: the SQL it sends and the limits it derives.

A recording session stands in for the connection; it answers only the settings query, so
each test states which statements the adapter emits and in what order. What PostgreSQL then
does with them is covered against a server in tests/integration.
"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import Integer, column, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.plugin_sdk_protocol import CheckoutUnavailable
from app.db import dialect
from app.db.dialect import PostgreSQL, database, first_plugin_checkout
from app.db.postgres import CREDENTIAL_LOCK_KEY
from app.models.state import fetch_round_start

MOMENT = datetime(2026, 1, 1, tzinfo=UTC)


class Result:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return list(self.rows)

    def one(self):
        (row,) = self.rows
        return row


class Recorder:
    """A session that records statements; ``settings`` answers the pg_settings query."""

    def __init__(self, settings=(), scalar=None, snapshot=None):
        self.sql, self.settings, self.value, self.snapshot = [], list(settings), scalar, snapshot
        self.bind = object()

    async def execute(self, statement, parameters=None):
        sql = str(statement)
        self.sql.append((sql, parameters))
        if "pg_settings" in sql:
            return Result(self.settings)
        if "pg_current_snapshot" in sql:
            return Result([self.snapshot])
        return Result([])

    async def scalar(self, statement):
        self.sql.append((str(statement), None))
        return self.value

    def get_bind(self):
        return self.bind


def statements(session):
    return [sql for sql, _ in session.sql]


async def test_readonly_sets_the_transaction_read_only_and_optionally_repeatable():
    adapter = PostgreSQL()
    for repeatable, expected in (
        (False, "SET TRANSACTION READ ONLY"),
        (True, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"),
    ):
        session = Recorder()
        async with adapter.readonly(session, repeatable=repeatable):
            pass
        assert statements(session) == [expected]


async def test_plugin_limits_tighten_to_the_remaining_deadline():
    adapter = PostgreSQL()
    loop = asyncio.get_running_loop()
    session = Recorder(settings=[("statement_timeout", 0), ("lock_timeout", 500)])
    await adapter.plugin_transaction_limits(session, loop.time() + 100)
    sql = statements(session)
    assert "pg_settings" in sql[0]
    # An unset (zero) timeout gets the plugin bound; a tighter existing one is kept.
    assert sql[1:] == ["SET LOCAL statement_timeout = 30000"]
    near = Recorder()
    await adapter.plugin_transaction_limits(near, loop.time() - 5, initial=True)
    # A past deadline still leaves one millisecond, never zero (which means "no limit").
    assert statements(near) == ["SET LOCAL statement_timeout = 1", "SET LOCAL lock_timeout = 1"]


async def test_borrowed_limits_restore_the_original_settings_afterwards():
    adapter = PostgreSQL()
    session = Recorder(settings=[("statement_timeout", 60_000), ("lock_timeout", 2_000)])
    deadline = asyncio.get_running_loop().time() + 100
    async with adapter.plugin_borrowed_limits(session, deadline):
        assert statements(session)[1:] == ["SET LOCAL statement_timeout = 30000"]
    assert statements(session)[2:] == [
        "SET LOCAL statement_timeout = 60000",
        "SET LOCAL lock_timeout = 2000",
    ]


async def test_sql_scope_applies_limits_only_with_a_deadline():
    adapter = PostgreSQL()
    session = Recorder(settings=[("statement_timeout", 1_000), ("lock_timeout", 1_000)])
    async with adapter.plugin_sql_scope(session, None):
        pass
    assert session.sql == []
    async with adapter.plugin_sql_scope(session, asyncio.get_running_loop().time() + 100):
        pass
    assert len(session.sql) == 1  # both existing limits are already tighter
    async with adapter.plugin_connection_scope(session):
        pass
    await adapter.plugin_borrowed_transaction(session)
    assert len(session.sql) == 1


@pytest.mark.parametrize(
    ("sqlstate", "code"),
    [
        ("25006", "transaction_readonly"),
        ("57014", "transaction_timeout"),
        ("55P03", "transaction_busy"),
        ("23505", "sql_execution_failed"),
        (None, "sql_execution_failed"),
    ],
)
def test_plugin_sql_errors_map_by_sqlstate_also_when_wrapped(sqlstate, code):
    adapter = PostgreSQL()
    error = SimpleNamespace(sqlstate=sqlstate) if sqlstate else ValueError()
    assert adapter.plugin_sql_error(error) == code
    assert adapter.plugin_sql_error(SimpleNamespace(orig=error)) == code


async def test_clock_and_credential_lock_use_server_functions():
    adapter = PostgreSQL()
    session = Recorder(scalar="server-time")
    assert await adapter.clock(session) == "server-time"
    await adapter.credential_lock(session, 42)
    assert statements(session) == [
        "SELECT clock_timestamp()",
        "SELECT pg_advisory_xact_lock(:namespace, :key)",
    ]
    assert session.sql[1][1] == {"namespace": 42, "key": CREDENTIAL_LOCK_KEY}


async def test_read_revision_bypasses_the_cache_for_writers_and_huge_snapshots():
    adapter = PostgreSQL()
    reading = Recorder(snapshot=("10:12:", None))
    assert await adapter.read_revision(reading) == (reading.bind, "10:12:")
    assert await adapter.read_revision(Recorder(snapshot=("10:12:", "11"))) is None
    huge = "1:" + "9" * 4096 + ":"
    assert await adapter.read_revision(Recorder(snapshot=(huge, None))) is None


def test_pool_and_scope_choices_are_the_production_ones():
    adapter = PostgreSQL()
    assert adapter.pool_options(2, False, url=None) == {"pool_size": 9, "max_overflow": 0}
    assert adapter.pool_options(2, True, url=None) == {"pool_size": 11, "max_overflow": 0}
    assert adapter.concurrency(7) == 7
    assert adapter.setup_scope(["slot"]) is None
    assert list(adapter.value_blocks([1, 2, 3])) == [[1, 2, 3]]
    assert list(adapter.value_blocks([])) == []
    assert adapter.plugin_sql_options() == {
        "stream_results": True,
        "max_row_buffer": 16,
        "plugin_pg_stream": True,
    }
    criterion = adapter.among(column("value", Integer()), [1, 2])
    assert "= ANY (" in str(criterion.compile(dialect=postgresql.dialect()))


async def test_write_marker_reads_the_checkout_counters_on_its_connection():
    adapter = PostgreSQL()
    queries = []

    class Connection:
        def scalar(self, statement):
            queries.append(str(statement))
            return 3

        async def run_sync(self, function):
            return function(self)

    session = Mock(spec=AsyncSession)

    async def connection():
        return Connection()

    session.connection = connection
    assert await adapter.plugin_write_marker(session) == 3
    (query,) = queries
    assert "pg_stat_xact_all_tables" in query and "pg_current_xact_id_if_assigned" in query


def test_unbound_targets_use_the_production_adapter():
    assert database(SimpleNamespace(kw={})) is dialect.DATABASES["postgresql"]
    factory = async_sessionmaker()
    assert database(factory) is dialect.DATABASES["postgresql"]
    with pytest.raises(RuntimeError, match="Unsupported database dialect: other"):
        dialect.for_dialect("other")


def test_a_non_server_side_cursor_has_no_portal_cleanup():
    assert dialect.plugin_portal_cleanup(object()) is None


async def test_cleanup_finishes_despite_repeated_cancellation():
    finished = asyncio.Event()

    async def cleanup():
        await asyncio.sleep(0.01)
        finished.set()
        return "closed"

    assert await dialect.finish_plugin_cleanup(cleanup()) == "closed"
    finished.clear()
    owner = asyncio.create_task(dialect.finish_plugin_cleanup(cleanup()))
    await asyncio.sleep(0)
    owner.cancel()
    await asyncio.sleep(0)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert finished.is_set()  # the cleanup ran to its end before the cancellation surfaced

    async def failing():
        raise OSError("synthetic close failure")

    owner = asyncio.create_task(dialect.finish_plugin_cleanup(failing()))
    await asyncio.sleep(0)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError) as caught:
        await owner
    assert isinstance(caught.value.__cause__, OSError)


async def test_checkout_refuses_a_spent_deadline_and_maps_its_own_timeouts():
    loop = asyncio.get_running_loop()
    with pytest.raises(CheckoutUnavailable):
        async with first_plugin_checkout(None, loop.time()):
            pytest.fail("a spent deadline must not start a checkout")
    with pytest.raises(CheckoutUnavailable):
        async with first_plugin_checkout(None, loop.time() + 0.01):
            await asyncio.sleep(1)
    with pytest.raises(CheckoutUnavailable):
        async with first_plugin_checkout(None, loop.time() + 60):
            raise PoolTimeout("synthetic pool exhaustion")
    # Another timeout than the checkout's own passes through unchanged.
    with pytest.raises(TimeoutError, match="inner"):
        async with first_plugin_checkout(None, loop.time() + 60):
            raise TimeoutError("inner")


async def test_checkout_timer_stops_at_the_first_connection():
    engine = create_async_engine("sqlite+aiosqlite://")
    loop = asyncio.get_running_loop()
    try:
        async with first_plugin_checkout(engine, loop.time() + 0.2):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            await asyncio.sleep(0.3)  # past the deadline: the timer no longer applies
        with pytest.raises(PoolTimeout):
            async with first_plugin_checkout(engine, loop.time() + 60):
                async with engine.connect():
                    raise PoolTimeout("after the checkout: not the acquisition")
    finally:
        await engine.dispose()


class Limits(PostgreSQL):
    def __init__(self):
        self.applied = []

    async def _set_plugin_timeout(self, session, name, value):
        self.applied.append((name, value))


async def test_port_limits_apply_to_sessions_of_the_bounded_engine_only():
    engine = create_async_engine("sqlite+aiosqlite://")
    other = create_async_engine("sqlite+aiosqlite://")
    adapter = Limits()
    deadline = asyncio.get_running_loop().time() + 100
    try:
        with adapter.plugin_port_limits(engine, deadline):
            async with AsyncSession(other) as session:
                await session.execute(text("SELECT 1"))
            assert adapter.applied == []
            async with AsyncSession(engine) as session:
                await session.execute(text("SELECT 1"))
        assert adapter.applied == [("statement_timeout", 30_000), ("lock_timeout", 2_000)]
        async with AsyncSession(engine) as session:  # outside the scope: unbounded
            await session.execute(text("SELECT 1"))
        assert len(adapter.applied) == 2
    finally:
        await engine.dispose()
        await other.dispose()


async def test_port_commits_confirm_only_a_transaction_that_wrote(sessions):
    engine = sessions.kw["bind"]
    rounds = "SELECT count(*) FROM fetch_rounds"
    reading = dialect.PluginPortCommits(engine)
    with reading.observe():
        async with sessions.begin() as session:
            await session.execute(text(rounds))
    assert reading.observed and not reading.confirmed
    writing = dialect.PluginPortCommits(engine)
    with writing.observe():
        async with sessions.begin() as session:
            await session.execute(text(rounds))
            await fetch_round_start(session, "sync", "steps", fresh=True, now=MOMENT)
    assert writing.observed and writing.confirmed and not writing.pending
