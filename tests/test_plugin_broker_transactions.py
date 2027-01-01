"""Real worker, actual SQLite transactions, deterministic crash points."""

import asyncio
import os
import signal
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.util.concurrency import await_only
from support.plugin_broker_peer import BOOTSTRAP, IDENTITY, OWNER, sql
from support.plugin_process_peer import call_payload
from test_plugin_archive import capacity as capacity
from test_plugin_archive import seed_plugins

from app.core import plugin_sdk as sdk
from app.core.plugin_sdk_protocol import Op, SdkError
from app.core.plugin_wire import Frame, Kind, ReplyCode, WorkerCode
from app.models.plugin_archive import PluginRecord
from app.models.plugin_projection import PluginProjectionOutput
from app.plugin_context import Database
from app.plugin_sdk_broker import OutcomeUnknown, SdkBroker, SdkBrokerResources
from app.services.archive.plugin_records import ArchiveContext, PluginArchive
from app.services.operations import plugin_process
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_transaction_handles import (
    ConnectionCredits,
    HandleSequence,
    connection_credits,
)
from app.services.providers.plugin_ingress import DeliveryArchiveAccess, IngressArchive
from app.services.providers.plugin_sources import PluginProjectionWriter

DEADLINE = 20


@asynccontextmanager
async def running_worker(monkeypatch):
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", BOOTSTRAP)
    worker = await plugin_process.PluginProcess.start(IDENTITY)
    try:
        yield worker
    finally:
        await worker.close()


async def make_call(sessions, capacity, **fields):
    await seed_plugins(sessions, OWNER)
    async with sessions.begin() as session:
        await session.execute(text("CREATE TABLE fixture_ledger (label TEXT NOT NULL)"))
    db = Database(sessions, OWNER)
    writer = PluginProjectionWriter(OWNER)
    context = writer.archive_context(
        sessions, context=ArchiveContext(transaction_session=db.session_for)
    )
    archive = PluginArchive(sessions, writer.binding, capacity(), context=context)
    return SimpleNamespace(plugin_id=OWNER, db=db, archive=archive, **fields)


def broker(call, **kwargs):
    return SdkBroker(
        call,
        sequence=kwargs.pop("sequence", HandleSequence()),
        deadline=asyncio.get_running_loop().time() + DEADLINE,
        resources=SdkBrokerResources(**kwargs),
    )


async def invoke(worker, call, slot, *args, **kwargs):
    instance = broker(call, **kwargs)
    return await instance.invoke(worker.request, call_payload(slot, args=list(args)))


async def state(sessions):
    async with sessions() as session:
        return (
            await session.scalar(text("SELECT count(*) FROM fixture_ledger")),
            await session.scalar(select(func.count()).select_from(PluginRecord)),
            await session.scalar(select(func.count()).select_from(PluginProjectionOutput)),
        )


@pytest.fixture(params=["memory", "file"])
def sqlite_database_path(request, tmp_path):
    return None if request.param == "memory" else tmp_path / "broker-fixture.db"


async def test_sql_and_concurrency_match_local_contract(sessions, capacity, monkeypatch):
    call = await make_call(sessions, capacity)
    statements = [
        ["SELECT :fixture AS item, 0 AS zero", {"fixture": "imaginary"}],
        ["INSERT INTO fixture_ledger (label) VALUES (:label)", {"label": "synthetic"}],
        [
            "UPDATE fixture_ledger SET label=:label WHERE label=:old RETURNING label",
            {"label": "changed", "old": "synthetic"},
        ],
        ["WITH sample AS (SELECT 8 AS n) SELECT n FROM sample", {}],
        ["SELECT label FROM fixture_ledger WHERE 1=0", {}],
    ]
    local = await sql(call, statements)
    async with sessions.begin() as session:
        await session.execute(text("DELETE FROM fixture_ledger"))
    async with running_worker(monkeypatch) as worker:
        reply = await invoke(worker, call, "sql", statements)
        assert reply.kind is Kind.OK and reply.payload["value"] == local
        assert (await invoke(worker, call, "concurrent")).payload == {
            "value": [7, "transaction_busy"]
        }
        call.db = Database(sessions, OWNER, readonly=True)
        invalid = await invoke(worker, call, "sql", [statements[1]])
        assert invalid.kind is Kind.ERR and invalid.payload == {"code": "transaction_readonly"}
    assert await state(sessions) == (1, 0, 0)


@pytest.mark.parametrize(
    ("statement", "code"),
    [
        ("SELECT hex(zeroblob(100000)) AS big_fixture", "sql_result_budget"),
        ("SELECT hex(zeroblob(900000)) AS huge_fixture", "sql_result_budget"),
        (
            "WITH RECURSIVE n(i) AS (VALUES (1) UNION ALL SELECT i+1 FROM n WHERE i < 501) "
            "SELECT i FROM n",
            "sql_result_budget",
        ),
        (
            "WITH RECURSIVE n(i) AS (VALUES (1) UNION ALL SELECT i+1 FROM n WHERE i < 33) "
            "SELECT hex(zeroblob(17000)) AS txt FROM n",
            "sql_result_budget",
        ),
        ("SELECT 3 AS repeated, 4 AS repeated", "sql_result_columns"),
        ("SELECT " + ", ".join(f"{n} AS c{n}" for n in range(33)), "sql_result_budget"),
    ],
)
async def test_result_errors_rollback_even_when_callback_catches(
    sessions, capacity, monkeypatch, statement, code
):
    call = await make_call(sessions, capacity)
    if sessions.kw["bind"].dialect.name == "postgresql":
        statement = statement.replace("hex(zeroblob(", "repeat('f', 2 * (")
    async with running_worker(monkeypatch) as worker:
        reply = await invoke(worker, call, "budget", statement)
        assert reply.payload == {"value": [code, code]}
    async with call.db.transaction() as tx:
        assert (await tx.execute("SELECT 3 AS fixture", {})).scalar_one() == 3
    assert await state(sessions) == (0, 0, 0)


async def test_large_successful_sql_result_uses_bounded_transfer(sessions, capacity, monkeypatch):
    call = await make_call(sessions, capacity)
    # The result exceeds 128 KiB, including when the worker does not echo it back.
    filler = (
        "repeat('f', 32000)"
        if sessions.kw["bind"].dialect.name == "postgresql"
        else "hex(zeroblob(16000))"
    )
    statement = f"WITH n(i) AS (VALUES (1),(2),(3),(4),(5)) SELECT {filler} AS fixture FROM n"
    async with running_worker(monkeypatch) as worker:
        reply = await invoke(worker, call, "sql-summary", statement)
    assert reply.payload == {"value": [5, 32000, "fixture"]}


@pytest.mark.parametrize("phase", ["begin", "insert", "before-commit", "after-commit", "replay"])
async def test_worker_death_leaves_atomic_writes_or_one_committed_version(
    sessions, capacity, monkeypatch, phase
):
    reached = asyncio.Event()
    forever = asyncio.Event()
    waiting = False

    async def pause():
        reached.set()
        await forever.wait()

    async def http(**request):
        if request["json"]["phase"] == "replay":
            await pause()

    call = await make_call(sessions, capacity, http=SimpleNamespace(request=http))
    sync_engine = sessions.kw["bind"].sync_engine

    def before_execute(conn, cursor, statement, parameters, context, executemany):
        if phase == "begin" and (
            statement == "BEGIN" or statement.startswith("SET LOCAL statement_timeout")
        ):
            await_only(pause())
        if phase == "insert" and statement.startswith("INSERT INTO fixture_ledger"):
            await_only(pause())

    def before_commit(connection):
        if phase == "before-commit" and waiting:
            await_only(pause())

    async with running_worker(monkeypatch) as worker:

        async def use_worker():
            instance = broker(call)

            async def handle(scope):
                response = await instance.handle(scope)
                if phase == "after-commit" and scope.frame.payload.get("op") == Op.TX_END:
                    await pause()
                return response

            async def request(kind, payload, *, deadline, handler):
                return await worker.request(kind, payload, deadline=deadline, handler=handle)

            async with asyncio.timeout(DEADLINE):
                return await instance.invoke(
                    request, call_payload("atomic", args=[phase == "replay"])
                )

        event.listen(sync_engine, "before_cursor_execute", before_execute)
        event.listen(sync_engine, "commit", before_commit)
        waiting = True
        try:
            task = asyncio.create_task(use_worker())
            try:
                await asyncio.wait_for(reached.wait(), timeout=10)
                os.kill(worker.pid, signal.SIGKILL)
                error_type = OutcomeUnknown if phase == "after-commit" else WorkerUnavailable
                with pytest.raises(error_type) as failure:
                    await asyncio.wait_for(task, timeout=10)
                assert failure.value.code is WorkerCode.CRASHED
                assert await worker.wait_closed() is WorkerCode.CRASHED
            finally:
                forever.set()
                if not task.done():
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
        finally:
            waiting = False
            event.remove(sync_engine, "before_cursor_execute", before_execute)
            event.remove(sync_engine, "commit", before_commit)
    assert await state(sessions) == ((1, 1, 1) if phase == "after-commit" else (0, 0, 0))
    if phase == "after-commit":
        async with running_worker(monkeypatch) as replacement:
            receipt = await invoke(replacement, call, "atomic", False)
        assert receipt.payload["value"][1] is True
        assert await state(sessions) == (2, 1, 1)


@pytest.mark.parametrize("with_transaction", [False, True])
async def test_delivery_borrows_live_session_and_parent_controls_commit(
    sessions, capacity, monkeypatch, with_transaction
):
    call = await make_call(sessions, capacity)
    async with running_worker(monkeypatch) as worker:
        with_credit = connection_credits(sessions).take(asyncio.get_running_loop().time() + 20)
        async with with_credit, sessions() as session:
            async with session.begin():
                receipt = sdk.PayloadReceipt("invented", "f" * 64, 0)
                call.archive = IngressArchive(
                    SimpleNamespace(sessions=sessions, admission=capacity()),
                    call.archive.binding,
                    context=ArchiveContext(transaction_session=call.db.session_for),
                    channel="test-delivery",
                    access=DeliveryArchiveAccess(session, receipt),
                )

                async def independent_write(**_kwargs):
                    pytest.fail("independent writer ran against the open delivery unit")

                call.jobs = SimpleNamespace(enqueue=independent_write)
                blocked = await invoke(
                    worker,
                    call,
                    "raw",
                    Op.JOBS_ENQUEUE.value,
                    {"local_id": "fixture", "dedupe_key": "invented-key"},
                    borrowed_session=session,
                    credits=ConnectionCredits(12),
                )
                assert blocked.payload["value"] == {"code": "transaction_busy"}
                reply = await invoke(
                    worker, call, "borrowed", with_transaction, borrowed_session=session
                )
                assert reply.kind is Kind.OK
                assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 1
                await session.rollback()
            assert not session.in_transaction()
    assert await state(sessions) == (0, 0, 0)


async def test_invalid_wrong_type_closed_handles_and_inactive_secret(
    sessions, capacity, monkeypatch
):
    async def secret(name):
        pytest.fail("inactive secret port ran")

    call = await make_call(sessions, capacity, secrets=SimpleNamespace(read=secret))
    sequence = HandleSequence()
    async with running_worker(monkeypatch) as worker:
        guard = await invoke(worker, call, "handle-guard", sequence=sequence)
        tx, wrong, closed = guard.payload["value"]
        invalid = {"code": "invalid_plugin_transaction"}
        assert wrong == closed == invalid
        other = await invoke(
            worker,
            call,
            "raw",
            Op.TX_EXECUTE.value,
            {"statement": "SELECT 1", "parameters": {}},
            tx,
            sequence=sequence,
        )
        assert other.payload["value"] == invalid
        missing = await invoke(worker, call, "raw", Op.WORK_ACQUIRE.value, {}, sequence=sequence)
        assert missing.payload["value"] == {"code": "sdk_unavailable"}
        assert (await invoke(worker, call, "capture")).kind is Kind.OK
        late = await invoke(worker, call, "late-secret")
        assert late.kind is Kind.ERR and late.payload == {"code": "sdk_unavailable"}
        with pytest.raises(SdkError, match="^transaction_closed$"):
            await invoke(worker, call, "leak", sequence=sequence)
    assert await state(sessions) == (0, 0, 0)
    instance = broker(call)
    frame = Frame(Kind.SDK, 2, 1, "0" * 32, {"op": "secrets.read", "args": {"name": "synthetic"}})
    rejected = await instance.handle(SimpleNamespace(frame=frame))
    assert rejected.kind is Kind.ERR and rejected.payload == {"code": ReplyCode.SDK_UNAVAILABLE}


async def test_idle_handle_cancels_and_pool_is_reusable(sessions, capacity, monkeypatch):
    from app.services.operations import plugin_transaction_handles

    entered = asyncio.Event()

    async def http(**request):
        entered.set()
        return SimpleNamespace(status_code=200, headers={}, body=b"")

    monkeypatch.setattr(plugin_transaction_handles, "IDLE_SECONDS", 0.7)
    call = await make_call(sessions, capacity, http=SimpleNamespace(request=http))
    async with running_worker(monkeypatch) as worker:
        with pytest.raises(SdkError, match="^transaction_idle$"):
            await invoke(worker, call, "hold")
        assert entered.is_set()
        reply = await invoke(worker, call, "sql", [["SELECT 4 AS fixture", {}]])
        assert reply.payload["value"][0][1] == [[4]]
    assert await state(sessions) == (0, 0, 0)


async def test_host_rejects_sdk_command_queued_while_previous_command_uses_same_handle(
    sessions, capacity, monkeypatch
):
    from app.services.operations.plugin_process_watch import Channel

    call = await make_call(sessions, capacity)
    queued = asyncio.Event()
    executing = asyncio.Event()
    original = Channel._queue_nested
    engine = sessions.kw["bind"].sync_engine

    def queue(channel, frame):
        original(channel, frame)
        if frame.payload.get("args", {}).get("statement", "").endswith(" AS queued_fixture"):
            queued.set()

    async def wait_for_second():
        executing.set()
        async with asyncio.timeout(10):
            await queued.wait()

    def pause(conn, cursor, statement, parameters, context, executemany):
        if " AS serial_fixture" in statement:
            await_only(wait_for_second())

    monkeypatch.setattr(Channel, "_queue_nested", queue)
    event.listen(engine, "before_cursor_execute", pause)
    try:
        async with running_worker(monkeypatch) as worker:
            response = await invoke(worker, call, "raw-concurrent")
    finally:
        event.remove(engine, "before_cursor_execute", pause)
    assert executing.is_set() and queued.is_set()
    first, rejected = response.payload["value"]
    assert first["value"]["columns"] == ["serial_fixture"]
    assert first["value"]["rows"] == [[17]]
    assert rejected == {"code": "transaction_busy"}


@pytest.mark.checkout_limit
async def test_shared_pool_credit_bounds_concurrent_root_calls(sessions, capacity, monkeypatch):
    entered = asyncio.Event()

    async def http(**_request):
        entered.set()
        return SimpleNamespace(status_code=200, headers={}, body=b"")

    call = await make_call(sessions, capacity, http=SimpleNamespace(request=http))
    async with running_worker(monkeypatch) as worker:
        holder = asyncio.create_task(invoke(worker, call, "hold"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            blocked = await invoke(worker, call, "sql", [["SELECT 3 AS fixture", {}]])
            assert blocked.kind is Kind.ERR and blocked.payload == {"code": "transaction_busy"}
        finally:
            holder.cancel()
            with pytest.raises(asyncio.CancelledError):
                await holder
        assert (await invoke(worker, call, "sql", [["SELECT 4 AS fixture", {}]])).kind is Kind.OK
    assert await state(sessions) == (0, 0, 0)


async def test_replay_cursor_closes_before_parent_commit(sessions, capacity, monkeypatch):
    observed = []

    async def http(**request):
        observed.append(request["json"]["phase"])
        return SimpleNamespace(status_code=200, headers={}, body=b"")

    call = await make_call(sessions, capacity, http=SimpleNamespace(request=http))
    async with running_worker(monkeypatch) as worker:
        result = await invoke(worker, call, "atomic", True)
    assert result.kind is Kind.OK and observed == ["replay"]
    assert await state(sessions) == (1, 1, 1)


async def test_normalizer_borrows_existing_transaction_and_batch(sessions, capacity, monkeypatch):
    call = await make_call(sessions, capacity)
    credits = connection_credits(sessions)
    async with (
        running_worker(monkeypatch) as worker,
        credits.take(asyncio.get_running_loop().time() + 20),
    ):
        async with sessions() as session:
            async with session.begin(), call.db.use(session) as transaction:
                async with call.archive.batch(transaction=transaction) as batch:
                    reply = await invoke(
                        worker,
                        call,
                        "adopted",
                        borrowed_transaction=transaction,
                        borrowed_batch=batch,
                    )
                    assert reply.kind is Kind.OK
                    assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 1
                    assert await session.get(PluginRecord, reply.payload["value"]) is not None
            assert not session.in_transaction()
    assert await state(sessions) == (0, 1, 0)


async def test_active_driver_command_does_not_age_idle_handle(sessions, capacity, monkeypatch):
    from app.services.operations import plugin_transaction_handles

    call = await make_call(sessions, capacity)
    idle = 1.0
    monkeypatch.setattr(plugin_transaction_handles, "IDLE_SECONDS", idle)
    engine = sessions.kw["bind"].sync_engine

    async def cross_idle_threshold():
        finished = asyncio.Event()
        loop = asyncio.get_running_loop()
        timer = loop.call_later(idle * 1.5, finished.set)
        try:
            await asyncio.wait_for(finished.wait(), timeout=10)
        finally:
            timer.cancel()

    def hold_driver(conn, cursor, statement, parameters, context, executemany):
        if " AS long_fixture" in statement:
            await_only(cross_idle_threshold())

    event.listen(engine, "before_cursor_execute", hold_driver)
    try:
        async with running_worker(monkeypatch) as worker:
            reply = await invoke(worker, call, "sql", [["SELECT 15 AS long_fixture", {}]])
            assert reply.kind is Kind.OK
            assert reply.payload["value"][0][1] == [[15]]
    finally:
        event.remove(engine, "before_cursor_execute", hold_driver)
