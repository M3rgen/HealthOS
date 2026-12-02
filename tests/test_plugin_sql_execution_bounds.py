"""Plugin SQL execution: statement screening, bounded result collection and unit cleanup."""

import asyncio
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.plugin_dispatch_errors import OutcomeUnknown
from app.core.plugin_sql_result import SQL_COLUMNS, SQL_ROWS, SqlError
from app.core.plugin_wire_values import MAX_CHUNK
from app.db import plugin_sql
from app.db.plugin_sql import (
    close_plugin_session,
    commit_plugin_result,
    execute_sql,
    plugin_unit,
)


@pytest_asyncio.fixture
async def sessions():
    """A private SQLite engine: these statements use SQLite spellings on purpose."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def run(sessions, statement, parameters=None, *, deadline=None):
    async with sessions() as session:
        return await execute_sql(session, statement, parameters or {}, deadline=deadline)


async def test_select_returns_columns_rows_and_a_scalar(sessions):
    result = await run(sessions, "SELECT 1 AS a, 'x' AS b UNION ALL SELECT 2, 'y'")
    assert result.columns == ("a", "b")
    assert result.rows == ((1, "x"), (2, "y"))
    single = await run(sessions, "select :n as n", {"n": 7})
    assert single.scalar_one() == 7


async def test_statements_that_return_no_rows_report_only_the_row_count(sessions):
    async with sessions() as session:
        await session.execute(text("CREATE TEMP TABLE scratch (n INTEGER)"))
        inserted = await execute_sql(
            session, "INSERT INTO scratch (n) VALUES (1), (2)", {}, deadline=None
        )
        assert (inserted.columns, inserted.rows, inserted.rowcount) == ((), (), 2)
        updated = await execute_sql(session, "UPDATE scratch SET n = 3", {}, deadline=None)
        assert updated.rowcount == 2
        deleted = await execute_sql(session, "DELETE FROM scratch WHERE n = 3", {}, deadline=None)
        assert deleted.rowcount == 2


async def test_with_statements_are_allowed(sessions):
    result = await run(sessions, "WITH t AS (SELECT 5 AS n) SELECT n FROM t")
    assert result.scalar_one() == 5


@pytest.mark.parametrize(
    "statement",
    [
        "",
        "   ",
        "DROP TABLE x",
        "PRAGMA table_info(x)",
        "SELECT 1; SELECT 2",
        "SELECT ';'",
        "-- comment\nSELECT 1",
    ],
)
async def test_only_single_dml_statements_are_accepted(sessions, statement):
    with pytest.raises(SqlError, match="invalid_plugin_statement"):
        await run(sessions, statement)


async def test_statement_and_parameter_sizes_are_bounded(sessions):
    with pytest.raises(SqlError, match="sql_statement_budget"):
        await run(sessions, "SELECT '" + "x" * MAX_CHUNK + "'")
    with pytest.raises(SqlError, match="sql_statement_budget"):
        await run(sessions, "SELECT :v", {"v": "x" * MAX_CHUNK})


async def test_non_json_parameters_are_refused_before_execution(sessions):
    for bad in ({"v": object()}, {"v": float("nan")}, {"v": "a\ud800"}):
        with pytest.raises(SqlError, match="invalid_plugin_statement"):
            await run(sessions, "SELECT :v", bad)


async def test_database_errors_become_fixed_codes_without_driver_text(sessions):
    with pytest.raises(SqlError) as caught:
        await run(sessions, "SELECT * FROM table_that_does_not_exist")
    assert str(caught.value) == "sql_execution_failed"
    assert "table_that_does_not_exist" not in str(caught.value)


async def test_missing_bind_parameters_are_reported_as_invalid_parameters(sessions):
    with pytest.raises(SqlError, match="sql_parameters_invalid"):
        await run(sessions, "SELECT :needed")


async def test_timeouts_are_translated(sessions, monkeypatch):
    from app.db.dialect import database

    async with sessions() as session:
        adapter = database(session)

        def expired(_session, _deadline):
            raise TimeoutError

        monkeypatch.setattr(type(adapter), "plugin_sql_scope", lambda *_a: _Scope())
        monkeypatch.setattr(plugin_sql, "_execute", lambda *_a: (_ for _ in ()).throw(TimeoutError))
        with pytest.raises(SqlError, match="transaction_timeout"):
            await execute_sql(session, "SELECT 1", {}, deadline=1.0)


class _Scope:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *_exc):
        return False


def counting(rows: int, column: str = "n") -> str:
    return (
        f"WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < {rows}) "
        f"SELECT n AS {column} FROM r"
    )


async def test_row_and_column_budgets(sessions):
    with pytest.raises(SqlError, match="sql_result_budget"):
        await run(sessions, counting(SQL_ROWS + 1))
    assert len((await run(sessions, counting(SQL_ROWS))).rows) == SQL_ROWS
    wide = "SELECT " + ", ".join(f"1 AS c{n}" for n in range(SQL_COLUMNS + 1))
    with pytest.raises(SqlError, match="sql_result_budget"):
        await run(sessions, wide)
    at_width = "SELECT " + ", ".join(f"1 AS c{n}" for n in range(SQL_COLUMNS))
    assert len((await run(sessions, at_width)).columns) == SQL_COLUMNS


async def test_duplicate_column_names_are_refused(sessions):
    with pytest.raises(SqlError, match="sql_result_columns"):
        await run(sessions, "SELECT 1 AS a, 2 AS a")


async def test_result_bytes_are_bounded(sessions):
    statement = (
        "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 25) "
        "SELECT hex(zeroblob(30000)) AS t FROM r"
    )
    with pytest.raises(SqlError, match="sql_result_budget"):
        await run(sessions, statement)


async def test_unsupported_cell_types_are_refused(sessions, monkeypatch):
    monkeypatch.setattr(
        plugin_sql, "cell_to_wire", lambda _cell: (_ for _ in ()).throw(UnicodeError("x"))
    )
    with pytest.raises(SqlError, match="sql_result_type"):
        await run(sessions, "SELECT 1 AS a")


async def test_decimal_cells_survive_the_wire_round_trip(sessions):
    async with sessions() as session:
        await session.execute(text("CREATE TEMP TABLE money (v NUMERIC)"))
        await session.execute(text("INSERT INTO money VALUES (12.5)"))
        value = (await execute_sql(session, "SELECT v FROM money", {}, deadline=None)).scalar_one()
        assert value in (12.5, Decimal("12.5"))


# ---- streamed results (PostgreSQL option, exercised with a fake result) -----------------------


class FakeResult:
    rowcount = -1

    def __init__(self, columns, rows):
        self._columns = columns
        self._rows = list(rows)

    def keys(self):
        return self._columns

    def fetchmany(self, size):
        block, self._rows = self._rows[:size], self._rows[size:]
        return block


def test_streamed_collection_reports_the_counted_rows():
    result = plugin_sql._collect(FakeResult(("a",), [(1,), (2,), (3,)]), streamed=True)
    assert result.rowcount == 3 and result.rows == ((1,), (2,), (3,))
    plain = plugin_sql._collect(FakeResult(("a",), [(1,)]))
    assert plain.rowcount is None


def test_streamed_collection_budgets_the_final_count(monkeypatch):
    # header 39 bytes, one row adds 3, each further row 4; a 10-row count has two digits.
    monkeypatch.setattr(plugin_sql, "SQL_BYTES", 78)
    nine = plugin_sql._collect(FakeResult(("a",), [(1,)] * 9), streamed=True)
    assert nine.rowcount == 9
    with pytest.raises(SqlError, match="sql_result_budget"):
        plugin_sql._collect(FakeResult(("a",), [(1,)] * 10), streamed=True)


def test_header_alone_may_exceed_the_budget(monkeypatch):
    monkeypatch.setattr(plugin_sql, "SQL_BYTES", 5)
    with pytest.raises(SqlError, match="sql_result_budget"):
        plugin_sql._collect(FakeResult(("a_long_column_name",), []))


# ---- units of work and cleanup --------------------------------------------------------------


async def test_plugin_unit_commits_on_success_and_rolls_back_on_failure(sessions):
    async with sessions() as session:
        await session.execute(text("CREATE TABLE IF NOT EXISTS unit_probe (n INTEGER)"))
        await session.commit()
    async with sessions() as session:
        async with plugin_unit(session):
            await session.execute(text("INSERT INTO unit_probe VALUES (1)"))
        with pytest.raises(RuntimeError, match="boom"):
            async with plugin_unit(session):
                await session.execute(text("INSERT INTO unit_probe VALUES (2)"))
                raise RuntimeError("boom")
        count = await session.scalar(text("SELECT count(*) FROM unit_probe"))
        assert count == 1


async def test_nested_plugin_units_roll_back_only_their_savepoint(sessions):
    async with sessions() as session:
        await session.execute(text("CREATE TABLE IF NOT EXISTS unit_probe (n INTEGER)"))
        await session.commit()
    async with sessions() as session:
        async with plugin_unit(session):
            await session.execute(text("INSERT INTO unit_probe VALUES (1)"))
            async with plugin_unit(session, nested=True):
                await session.execute(text("INSERT INTO unit_probe VALUES (2)"))
            with pytest.raises(ValueError, match="inner"):
                async with plugin_unit(session, nested=True):
                    await session.execute(text("INSERT INTO unit_probe VALUES (3)"))
                    raise ValueError("inner")
        assert await session.scalar(text("SELECT count(*) FROM unit_probe")) == 2


async def test_plugin_unit_enters_and_leaves_the_limit_context(sessions):
    events = []

    class Limits:
        async def __aenter__(self):
            events.append("enter")

        async def __aexit__(self, *exc):
            events.append("exit")
            return False

    async with sessions() as session:
        async with plugin_unit(session, limits=Limits()):
            events.append("body")
    assert events == ["enter", "body", "exit"]


async def test_commit_plugin_result_flushes_and_commits(sessions):
    async with sessions() as session:
        await session.execute(text("CREATE TABLE IF NOT EXISTS commit_probe (n INTEGER)"))
        await session.execute(text("INSERT INTO commit_probe VALUES (1)"))
        await commit_plugin_result(session)
    async with sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM commit_probe")) == 1


async def test_lost_commit_acknowledgement_is_reported_as_unknown_outcome(sessions, monkeypatch):
    class Original(Exception):
        sqlstate = "08006"

    async with sessions() as session:

        async def lost():
            raise DBAPIError("COMMIT", {}, Original())

        monkeypatch.setattr(session, "commit", lost)
        with pytest.raises(OutcomeUnknown):
            await commit_plugin_result(session)


async def test_other_commit_failures_propagate_unchanged(sessions, monkeypatch):
    class Original(Exception):
        sqlstate = "23505"

    async with sessions() as session:

        async def refused():
            raise DBAPIError("COMMIT", {}, Original())

        monkeypatch.setattr(session, "commit", refused)
        with pytest.raises(DBAPIError):
            await commit_plugin_result(session)


async def test_close_plugin_session_closes_and_invalidates_on_driver_failure(sessions):
    async with sessions() as session:
        async with close_plugin_session(session) as same:
            assert same is session

    closed = []
    invalidated = []

    class Broken:
        async def close(self):
            closed.append(True)
            raise OperationalError("close", {}, Exception("driver"))

        async def invalidate(self):
            invalidated.append(True)

    with pytest.raises(OperationalError):
        async with close_plugin_session(Broken()):  # type: ignore[arg-type]
            pass
    assert closed == [True] and invalidated == [True]


async def test_cleanup_finishes_even_when_its_owner_is_cancelled_repeatedly():
    from app.db.dialect import finish_plugin_cleanup

    done = []

    async def cleanup():
        await asyncio.sleep(0.05)
        done.append(True)
        return "finished"

    task = asyncio.create_task(finish_plugin_cleanup(cleanup()))
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert done == [True]
    assert await finish_plugin_cleanup(cleanup()) == "finished"
