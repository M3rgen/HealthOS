"""PostgreSQL acceptance for the SDK broker through the real subprocess."""

import asyncio
import os
import signal
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError
from support.plugin_broker_peer import OWNER
from support.plugin_process_peer import call_payload
from test_plugin_archive import capacity as capacity
from test_plugin_broker_second_review import check_real_delivery_claim
from test_plugin_broker_transactions import broker, invoke, make_call, running_worker, state

from app.core.plugin_sdk_protocol import Op, SdkError
from app.core.plugin_wire import Kind, WorkerCode
from app.models.plugin_archive import PluginRecord
from app.plugin_context import Database
from app.plugin_sdk_broker import OutcomeUnknown
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_transaction_handles import connection_credits

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("case", ["existing", "fence", "commit-timeout"])
async def test_pg_delivery_claim_reports_commit_evidence(pg_sessions, monkeypatch, case):
    await check_real_delivery_claim(pg_sessions, monkeypatch, case)


@asynccontextmanager
async def phase_http(reached):
    async def request(**kwargs):
        reached.set()
        return SimpleNamespace(status_code=200, headers={}, body=b"")

    yield SimpleNamespace(request=request)


@pytest.mark.parametrize("kind", ["row", "advisory"])
async def test_pg_worker_eof_cancels_driver_and_releases_lock_and_checkout(
    pg_sessions, capacity, monkeypatch, kind
):
    call = await make_call(pg_sessions, capacity)
    engine = pg_sessions.kw["bind"]
    advisory_id = 87191
    queries = {
        "row": text("SELECT id FROM installed_plugins WHERE id=:owner FOR UPDATE"),
        "advisory": text("SELECT pg_advisory_xact_lock(:ident)"),
    }
    parameters = {"owner": OWNER} if kind == "row" else {"ident": advisory_id}
    started = asyncio.Event()

    def entered_driver(conn, cursor, statement, bound, context, executemany):
        if "FOR UPDATE" in statement or "pg_advisory_xact_lock(" in statement:
            started.set()

    async with pg_sessions.begin() as blocker, running_worker(monkeypatch) as worker:
        await blocker.execute(queries[kind], parameters)
        statements = [[str(queries[kind]), parameters]]
        event.listen(engine.sync_engine, "before_cursor_execute", entered_driver)
        task = asyncio.create_task(invoke(worker, call, "sql", statements))
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            os.kill(worker.pid, signal.SIGKILL)
            with pytest.raises(WorkerUnavailable) as failure:
                await asyncio.wait_for(task, timeout=10)
            assert failure.value.code is WorkerCode.CRASHED
            assert engine.pool.checkedout() == 1  # only the blocker
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", entered_driver)
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
    assert engine.pool.checkedout() == 0
    async with pg_sessions.begin() as later:
        await later.execute(text("SET LOCAL lock_timeout = '1s'"))
        await later.execute(queries[kind], parameters)
    assert await state(pg_sessions) == (0, 0, 0)


async def test_pg_idle_cancellation_releases_transaction_locks(pg_sessions, capacity, monkeypatch):
    from app.services.operations import plugin_transaction_handles

    reached = asyncio.Event()
    monkeypatch.setattr(plugin_transaction_handles, "IDLE_SECONDS", 1)
    async with phase_http(reached) as http:
        call = await make_call(pg_sessions, capacity, http=http)
    async with running_worker(monkeypatch) as worker:
        with pytest.raises(SdkError, match="^transaction_idle$"):
            await invoke(worker, call, "hold")
        assert reached.is_set()
        assert pg_sessions.kw["bind"].pool.checkedout() == 0
        assert (await invoke(worker, call, "sql", [["SELECT 3 AS fixture", {}]])).kind is Kind.OK
    assert await state(pg_sessions) == (0, 0, 0)


async def test_pg_lost_ack_keeps_single_raw_record_and_real_schema_guards(
    pg_sessions, capacity, monkeypatch
):
    call = await make_call(pg_sessions, capacity)
    reached = asyncio.Event()
    release = asyncio.Event()

    async with running_worker(monkeypatch) as worker:

        async def dispatch():
            instance = broker(call)

            async def request(kind, payload, *, deadline, handler):
                async def drop_ack(scope):
                    response = await handler(scope)
                    if scope.frame.payload.get("op") == Op.TX_END:
                        reached.set()
                        await release.wait()
                    return response

                return await worker.request(kind, payload, handler=drop_ack, deadline=deadline)

            return await instance.invoke(request, call_payload("atomic", args=[False]))

        task = asyncio.create_task(dispatch())
        try:
            await asyncio.wait_for(reached.wait(), timeout=12)
            assert await state(pg_sessions) == (1, 1, 1)
            os.kill(worker.pid, signal.SIGKILL)
            with pytest.raises(OutcomeUnknown, match="^outcome_unknown$"):
                await asyncio.wait_for(task, timeout=10)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    async with pg_sessions.begin() as session:
        await session.execute(text("CREATE SCHEMA IF NOT EXISTS healthos_plugins"))
        await session.execute(text("CREATE TABLE healthos_plugins.fixture_book (value INTEGER)"))
    async with running_worker(monkeypatch) as retry:
        replay = await invoke(retry, call, "atomic", False)
        assert replay.payload["value"][1] is True
        result = await invoke(
            retry,
            call,
            "sql",
            [
                ["INSERT INTO healthos_plugins.fixture_book (value) VALUES (:item)", {"item": 19}],
                ["SELECT value FROM healthos_plugins.fixture_book", {}],
            ],
        )
        assert result.payload["value"][1][1] == [[19]]
    async with pg_sessions() as session:
        [id_] = (await session.scalars(select(PluginRecord.id))).all()
    for statement in (
        "UPDATE plugin_records SET source_key='invented-change' WHERE id=:id",
        "DELETE FROM plugin_records WHERE id=:id",
        "TRUNCATE plugin_records",
    ):
        with pytest.raises(DBAPIError):
            async with pg_sessions.begin() as session:
                await session.execute(text(statement), {"id": id_})
    assert await state(pg_sessions) == (2, 1, 1)


async def test_pg_readonly_budgets_and_local_result_match(pg_sessions, capacity, monkeypatch):
    call = await make_call(pg_sessions, capacity)
    statements = [
        ["WITH inputs AS (SELECT :n AS n) SELECT n FROM inputs", {"n": "invented"}],
        [
            "INSERT INTO fixture_ledger (label) VALUES (:label) RETURNING label",
            {"label": "invented"},
        ],
        ["SELECT label FROM fixture_ledger WHERE false", {}],
    ]
    from support.plugin_broker_peer import sql

    local = await sql(call, statements)
    async with running_worker(monkeypatch) as worker:
        assert (await invoke(worker, call, "sql", statements)).payload["value"] == local
        call.db = Database(pg_sessions, OWNER, readonly=True)
        assert (await invoke(worker, call, "sql", [statements[1]])).payload == {
            "code": "transaction_readonly"
        }
        call.db = Database(pg_sessions, OWNER)
        for statement in (
            "SELECT repeat('z', 1000000) AS huge",
            "SELECT n FROM generate_series(1, 501) AS n",
            "SELECT 1 AS repeated, 2 AS repeated",
        ):
            response = await invoke(worker, call, "budget", statement)
            code = "sql_result_columns" if "repeated" in statement else "sql_result_budget"
            assert response.payload == {"value": [code, code]}
    assert await state(pg_sessions) == (2, 0, 0)
    assert pg_sessions.kw["bind"].pool.checkedout() == 0
    assert connection_credits(pg_sessions).limit >= 1


async def test_pg_driver_reads_only_bounded_prefix(pg_sessions, capacity, monkeypatch):
    from asyncpg.cursor import Cursor
    from asyncpg.prepared_stmt import PreparedStatement

    fetched = []
    closed = []
    stream_fetch, eager_fetch, close_portal = (
        Cursor.fetch,
        PreparedStatement.fetch,
        Cursor._close_portal,
    )

    async def close(self, driver_timeout):
        await close_portal(self, driver_timeout)
        if "huge_fixture" in self._query:
            closed.append(sum(fetched))

    async def stream(self, *args, **kwargs):
        rows = await stream_fetch(self, *args, **kwargs)
        if "huge_fixture" in self._query:
            fetched.append(len(rows))
        return rows

    async def eager(self, *args, **kwargs):
        rows = await eager_fetch(self, *args, **kwargs)
        if "huge_fixture" in self.get_query():
            fetched.append(len(rows))
        return rows

    monkeypatch.setattr(Cursor, "fetch", stream)
    monkeypatch.setattr(Cursor, "_close_portal", close)
    monkeypatch.setattr(PreparedStatement, "fetch", eager)
    call = await make_call(pg_sessions, capacity)
    statement = "SELECT n AS huge_fixture FROM generate_series(1, 20000) AS n"
    async with running_worker(monkeypatch) as worker:
        response = await invoke(worker, call, "budget", statement)
    assert response.payload == {"value": ["sql_result_budget", "sql_result_budget"]}
    assert fetched[0] == 50
    assert 500 < sum(fetched) <= 550
    remote_total = sum(fetched)
    assert closed == [remote_total]
    fetched.clear()
    from app.core.plugin_sql_result import SqlError

    with pytest.raises(SqlError, match="^sql_result_budget$"):
        async with call.db.transaction() as tx:
            await tx.execute(statement, {})
    assert 500 < sum(fetched) <= 550
    assert closed == [remote_total, sum(fetched)]
    assert await state(pg_sessions) == (0, 0, 0)


@pytest.mark.parametrize("labels", [("invented-a", "invented-b"), ("invented-b", "invented-a")])
async def test_pg_dml_rowcount_and_returning_execute_once(
    pg_sessions, capacity, monkeypatch, labels
):
    call = await make_call(pg_sessions, capacity)
    async with running_worker(monkeypatch) as worker:
        result = await invoke(
            worker,
            call,
            "sql",
            [
                [
                    "INSERT INTO fixture_ledger VALUES (:first), (:second)",
                    {"first": labels[0], "second": labels[1]},
                ],
                ["UPDATE fixture_ledger SET label = label || '-c' RETURNING label", {}],
                ["SELECT label FROM fixture_ledger WHERE false", {}],
            ],
        )
    columnless, returning, empty = result.payload["value"]
    columns, rows, count = returning
    assert columnless == [[], [], 2]
    assert (columns, sorted(rows), count) == (["label"], [["invented-a-c"], ["invented-b-c"]], 2)
    assert empty == [["label"], [], 0]
    assert await state(pg_sessions) == (2, 0, 0)


@pytest.mark.parametrize("interruption", ["disconnect", "interface"])
async def test_pg_lost_driver_commit_ack_reports_unknown(
    pg_sessions, capacity, monkeypatch, interruption
):
    from asyncpg import ConnectionDoesNotExistError, InterfaceError
    from asyncpg.transaction import Transaction as DriverTransaction

    call = await make_call(pg_sessions, capacity)
    commit = DriverTransaction.commit
    acknowledged = False

    async with running_worker(monkeypatch) as worker:

        async def request(kind, body, *, deadline, handler):
            async def arm(scope):
                if scope.frame.payload.get("op") != Op.TX_END:
                    return await handler(scope)

                async def lose_ack(transaction):
                    nonlocal acknowledged
                    await commit(transaction)
                    acknowledged = True
                    if interruption == "disconnect":
                        transaction._connection.terminate()
                        raise ConnectionDoesNotExistError("invented driver acknowledgement loss")
                    raise InterfaceError("invented driver acknowledgement loss")

                with monkeypatch.context() as patch:
                    patch.setattr(DriverTransaction, "commit", lose_ack)
                    return await handler(scope)

            return await worker.request(kind, body, deadline=deadline, handler=arm)

        with pytest.raises(OutcomeUnknown, match="^outcome_unknown$"):
            await broker(call).invoke(request, call_payload("atomic", args=[False]))
    assert acknowledged
    assert await state(pg_sessions) == (1, 1, 1)


async def test_pg_borrowed_timeout_settings_preserve_stricter_owner_limit(
    pg_sessions, capacity, monkeypatch
):
    call = await make_call(pg_sessions, capacity)
    query = "SELECT current_setting('statement_timeout') AS statement_limit, "
    query += "current_setting('lock_timeout') AS lock_limit, pg_backend_pid()"
    async with running_worker(monkeypatch) as worker, pg_sessions.begin() as unit:
        await unit.execute(text("SET LOCAL statement_timeout = '750ms'"))
        await unit.execute(text("SET LOCAL lock_timeout = '4s'"))
        before = tuple((await unit.execute(text(query))).one())
        reply = await invoke(worker, call, "sql", [[query, {}]], borrowed_session=unit)
        assert reply.kind is Kind.OK
        [during] = reply.payload["value"][0][1]
        after = tuple((await unit.execute(text(query))).one())
        assert during == ["750ms", "2s", before[2]]
        assert after == before


@pytest.mark.parametrize("cleanup", ["rollback", "invalidate", "local-rollback"])
async def test_pg_second_cancel_keeps_checkout_until_cleanup_finishes(
    pg_sessions, capacity, monkeypatch, cleanup
):
    from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction
    from sqlalchemy.util.concurrency import await_only

    in_callback, cleaning, release, interrupted = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def http(**kwargs):
        in_callback.set()
        await asyncio.Event().wait()

    async def delay_cleanup():
        cleaning.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            interrupted.set()
            raise

    def on_rollback(connection):
        if cleanup != "invalidate" and not cleaning.is_set():
            await_only(delay_cleanup())

    call = await make_call(pg_sessions, capacity, http=SimpleNamespace(request=http))
    engine = pg_sessions.kw["bind"]
    if cleanup == "invalidate":
        exit_transaction, close_session, invalidate_session = (
            AsyncSessionTransaction.__aexit__,
            AsyncSession.close,
            AsyncSession.invalidate,
        )

        failed_session = None

        async def fail_rollback(transaction, kind, error, traceback):
            nonlocal failed_session
            if kind is not None and transaction.session.bind is engine:
                failed_session = transaction.session
                raise DBAPIError(None, None, RuntimeError("invented rollback failure"))
            await exit_transaction(transaction, kind, error, traceback)

        async def fail_close(session):
            if session is failed_session:
                raise DBAPIError(None, None, RuntimeError("invented close failure"))
            await close_session(session)

        async def pause_invalidation(session):
            if session is failed_session:
                await delay_cleanup()
            await invalidate_session(session)

        monkeypatch.setattr(AsyncSessionTransaction, "__aexit__", fail_rollback)
        monkeypatch.setattr(AsyncSession, "close", fail_close)
        monkeypatch.setattr(AsyncSession, "invalidate", pause_invalidation)

    async def local():
        async with call.db.transaction() as tx:
            await tx.execute("INSERT INTO fixture_ledger VALUES ('invented-local')", {})
            await http()

    async with running_worker(monkeypatch) as worker:
        event.listen(engine.sync_engine, "rollback", on_rollback)
        run = local() if cleanup == "local-rollback" else invoke(worker, call, "hold")
        task = asyncio.create_task(run)
        try:
            await asyncio.wait_for(in_callback.wait(), timeout=10)
            task.cancel()
            await asyncio.wait_for(cleaning.wait(), timeout=10)
            assert engine.pool.checkedout() == 1
            task.cancel()
            await asyncio.sleep(0)
            assert not interrupted.is_set()
            assert engine.pool.checkedout() == 1
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=10)
            assert engine.pool.checkedout() == 0
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            event.remove(engine.sync_engine, "rollback", on_rollback)
    assert await state(pg_sessions) == (0, 0, 0)


@pytest.mark.parametrize(
    "expression",
    [
        "ARRAY[repeat('z', 40000), repeat('z', 40000)]",
        "jsonb_build_object('a', repeat('z', 40000), 'b', repeat('z', 40000))",
    ],
)
async def test_pg_composite_result_cell_limit(pg_sessions, capacity, monkeypatch, expression):
    call = await make_call(pg_sessions, capacity)
    async with running_worker(monkeypatch) as worker:
        response = await invoke(worker, call, "budget", "SELECT " + expression)
    assert response.payload == {"value": ["sql_result_budget", "sql_result_budget"]}
    assert await state(pg_sessions) == (0, 0, 0)


async def test_pg_zero_column_select_still_enforces_row_budget(pg_sessions, capacity, monkeypatch):
    call = await make_call(pg_sessions, capacity)
    async with running_worker(monkeypatch) as worker:
        small = await invoke(worker, call, "sql", [["SELECT FROM generate_series(1, 3)", {}]])
        assert small.payload == {"value": [[[], [], 3]]}
        statement = "WITH n AS (SELECT generate_series(1, 10000)) SELECT FROM n"
        large = await invoke(worker, call, "budget", statement)
    assert large.payload == {"value": ["sql_result_budget", "sql_result_budget"]}
    assert await state(pg_sessions) == (0, 0, 0)


async def test_pg_declined_commit_keeps_definite_error(pg_sessions, capacity, monkeypatch):
    call = await make_call(pg_sessions, capacity)
    async with pg_sessions.begin() as session:
        await session.execute(
            text("CREATE TABLE fixture_unique (label TEXT UNIQUE DEFERRABLE INITIALLY DEFERRED)")
        )
    insert = ["INSERT INTO fixture_unique VALUES ('invented')", {}]
    async with running_worker(monkeypatch) as worker:
        reply = await invoke(worker, call, "sql", [insert, insert])
    assert reply.payload == {"code": "sql_execution_failed"}
    async with pg_sessions() as session:
        assert await session.scalar(text("SELECT count(*) FROM fixture_unique")) == 0
    assert pg_sessions.kw["bind"].pool.checkedout() == 0


@pytest.mark.checkout_limit
async def test_pg_credit_wait_includes_real_checkout(pg_sessions, capacity, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(pg_sessions.kw["bind"].url, pool_size=1, max_overflow=0)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        call = await make_call(sessions, capacity)
        statement = [["SELECT 1 AS fixture", {}]]
        async with running_worker(monkeypatch) as worker:
            async with engine.connect() as core:
                assert not core.closed
                async with asyncio.timeout(2):
                    reply = await invoke(worker, call, "sql", statement)
                assert reply.payload == {"code": "transaction_busy"}
                assert engine.pool.checkedout() == 1
            assert (await invoke(worker, call, "sql", statement)).kind is Kind.OK
    finally:
        await engine.dispose()


async def test_pg_read_port_can_set_repeatable_read_first(pg_sessions, capacity, monkeypatch):
    from app.db.dialect import database

    async def read(kind, window, limit):
        async with pg_sessions.begin() as session:
            async with database(session).readonly(session, repeatable=True):
                assert await session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
                assert await session.scalar(text("SHOW transaction_read_only")) == "on"
        return []

    call = await make_call(pg_sessions, capacity)
    call.archive.record_reader = read
    async with running_worker(monkeypatch) as worker:
        reply = await invoke(worker, call, "field-error", "invented-query")
    assert reply.payload == {"value": []}


@pytest.mark.parametrize("count", [3, 50, 51, 100, 500, 501])
async def test_pg_columnless_portal_counts_all_fetches(pg_sessions, capacity, monkeypatch, count):
    call = await make_call(pg_sessions, capacity)
    statement = f"SELECT FROM generate_series(1, {count})"
    async with running_worker(monkeypatch) as worker:
        if count == 501:
            result = await invoke(worker, call, "budget", statement)
            assert result.payload == {"value": ["sql_result_budget", "sql_result_budget"]}
        else:
            result = await invoke(worker, call, "sql", [[statement, {}]])
            assert result.payload == {"value": [[[], [], count]]}


async def test_pg_merge_tag_counts_rows_without_reexecution(pg_sessions, capacity, monkeypatch):
    call = await make_call(pg_sessions, capacity)
    statement = (
        "WITH sample(label) AS (VALUES ('imaginary-a'), ('imaginary-b')) "
        "MERGE INTO fixture_ledger AS target USING sample ON target.label = sample.label "
        "WHEN MATCHED THEN UPDATE SET label = target.label || '-again' "
        "WHEN NOT MATCHED THEN INSERT VALUES (sample.label)"
    )
    async with running_worker(monkeypatch) as worker:
        result = await invoke(worker, call, "sql", [[statement, {}]])
    assert result.payload == {"value": [[[], [], 2]]}
    async with pg_sessions() as session:
        labels = await session.scalars(text("SELECT label FROM fixture_ledger ORDER BY label"))
        assert labels.all() == ["imaginary-a", "imaginary-b"]


async def test_pg_columnless_portal_closes_when_worker_dies(pg_sessions, capacity, monkeypatch):
    from asyncpg.cursor import Cursor

    call = await make_call(pg_sessions, capacity)
    closing = asyncio.Event()
    close_portal = Cursor._close_portal

    async def observed_close(cursor, driver_timeout):
        if "imaginary_pause" in cursor._query:
            closing.set()
        return await close_portal(cursor, driver_timeout)

    monkeypatch.setattr(Cursor, "_close_portal", observed_close)
    statement = "SELECT FROM pg_sleep(15) AS imaginary_pause"
    active = text(
        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
        "WHERE pid <> pg_backend_pid() AND query = :query AND wait_event = 'PgSleep')"
    )
    async with running_worker(monkeypatch) as worker:
        task = asyncio.create_task(invoke(worker, call, "sql", [[statement, {}]]))
        try:
            async with asyncio.timeout(5):
                while True:
                    async with pg_sessions() as probe:
                        if await probe.scalar(active, {"query": statement}):
                            break
                    await asyncio.sleep(0.02)
            os.kill(worker.pid, signal.SIGKILL)
            with pytest.raises(WorkerUnavailable) as failure:
                await asyncio.wait_for(task, timeout=10)
            assert failure.value.code is WorkerCode.CRASHED
            assert closing.is_set()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert pg_sessions.kw["bind"].pool.checkedout() == 0


@pytest.mark.parametrize("previous_write", [False, True])
async def test_pg_allocated_xid_does_not_prove_a_commit(
    pg_sessions, capacity, monkeypatch, previous_write
):
    call = await make_call(pg_sessions, capacity)
    awaiting_ack, release = asyncio.Event(), asyncio.Event()
    settled = 0
    first = (
        [["INSERT INTO fixture_ledger VALUES ('imaginary-before-read')", {}]]
        if previous_write
        else [["SELECT 1", {}]]
    )
    second = [["SELECT pg_current_xact_id()::text AS assigned", {}]]

    async with running_worker(monkeypatch) as worker:

        async def dispatch():
            instance = broker(call)

            async def request(kind, body, *, deadline, handler):
                async def hold_ack(scope):
                    nonlocal settled
                    result = await handler(scope)
                    if scope.frame.payload.get("op") == Op.TX_END:
                        settled += 1
                        if settled == 2:
                            awaiting_ack.set()
                            await release.wait()
                    return result

                return await worker.request(kind, body, deadline=deadline, handler=hold_ack)

            payload = call_payload("separate-sql-units", args=[first, second])
            return await instance.invoke(request, payload)

        task = asyncio.create_task(dispatch())
        try:
            await asyncio.wait_for(awaiting_ack.wait(), timeout=10)
            os.kill(worker.pid, signal.SIGKILL)
            with pytest.raises(WorkerUnavailable) as failure:
                await asyncio.wait_for(task, timeout=10)
            assert type(failure.value) is (OutcomeUnknown if previous_write else WorkerUnavailable)
            assert failure.value.code is WorkerCode.CRASHED
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    assert await state(pg_sessions) == (int(previous_write), 0, 0)


@pytest.mark.parametrize("phase", ["restore", "release"])
async def test_pg_cancelled_borrowed_success_keeps_owner_write(
    pg_sessions, capacity, monkeypatch, phase
):
    from sqlalchemy.util.concurrency import await_only

    call = await make_call(pg_sessions, capacity)
    reached, unblock = asyncio.Event(), asyncio.Event()
    interrupted = asyncio.Event()
    engine = pg_sessions.kw["bind"].sync_engine

    async def pause():
        reached.set()
        try:
            await unblock.wait()
        except asyncio.CancelledError:
            interrupted.set()
            raise

    def closing(connection, cursor, statement, parameters, context, executemany):
        if phase == "restore" and statement == "SET LOCAL lock_timeout = 4000":
            await_only(pause())
        elif phase == "release" and statement.startswith("RELEASE SAVEPOINT"):
            await_only(pause())

    async with running_worker(monkeypatch) as worker:

        async def run():
            async with pg_sessions.begin() as unit:
                await unit.execute(text("INSERT INTO fixture_ledger VALUES ('imaginary-owner')"))
                await unit.execute(text("SET LOCAL lock_timeout = 4000"))
                event.listen(engine, "before_cursor_execute", closing)
                try:
                    with pytest.raises(asyncio.CancelledError):
                        await invoke(worker, call, "sql", [["SELECT 1", {}]], borrowed_session=unit)
                finally:
                    event.remove(engine, "before_cursor_execute", closing)
                assert await unit.scalar(text("SHOW lock_timeout")) == "4s"

        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not interrupted.is_set()
        finally:
            unblock.set()
            if not reached.is_set():
                task.cancel()
            [result] = await asyncio.gather(task, return_exceptions=True)
        assert result is None
    assert await state(pg_sessions) == (1, 0, 0)


@pytest.mark.parametrize("statistics", ["on", "off"])
async def test_pg_write_marker_reports_a_write_without_statistics(pg_sessions, statistics):
    from app.db.dialect import database

    async with pg_sessions.begin() as session:
        await session.execute(text("CREATE TABLE marker_probe (value integer)"))
    try:
        async with pg_sessions.begin() as session:
            await session.execute(text(f"SET LOCAL track_counts = {statistics}"))
            adapter = database(session)
            before = await adapter.plugin_write_marker(session)
            await session.execute(text("SELECT 1"))
            assert await adapter.plugin_write_marker(session) == before
            await session.execute(text("INSERT INTO marker_probe VALUES (1)"))
            assert await adapter.plugin_write_marker(session) > before
    finally:
        async with pg_sessions.begin() as session:
            await session.execute(text("DROP TABLE marker_probe"))
