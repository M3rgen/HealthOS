"""Regression checks for broker call ownership and SDK replies."""

import asyncio
import os
import signal
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text
from sqlalchemy.util.concurrency import await_only
from support.plugin_broker_peer import REGISTERED_BOOTSTRAP
from support.plugin_process_peer import call_payload
from test_plugin_archive import capacity as capacity
from test_plugin_broker_transactions import broker, invoke, make_call, running_worker, state
from test_plugin_worker_registration import project
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core.plugin_sdk_protocol import ARCHIVE_RECORDS_MAX, Op, SdkError
from app.core.plugin_sql_result import SqlError, cell_to_wire
from app.core.plugin_wire import Kind, WorkerCode
from app.plugin_context import Database
from app.services.archive.plugin_records import RECORDS_PER_BATCH, PluginArchiveError
from app.services.operations import plugin_process
from app.services.operations import plugin_transaction_handles as handles
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.providers.plugin_ingress import IngressError
from app.services.synchronization.plugin_runtime import PluginRuntime, PluginRuntimeError


@pytest.mark.parametrize("via_batch", [False, True])
async def test_maximum_append_replies_have_every_receipt(
    sessions, capacity, monkeypatch, via_batch
):
    call = await make_call(sessions, capacity)
    async with running_worker(monkeypatch) as worker:
        response = await invoke(worker, call, "bulk-receipts", via_batch)
    assert await state(sessions) == (0, 1, 0)
    assert response.payload == {"value": [2000, 1]}
    assert ARCHIVE_RECORDS_MAX == RECORDS_PER_BATCH == 2000


async def test_reply_budget_failure_rolls_back_unacknowledgeable_append(
    sessions, capacity, monkeypatch
):
    from app import plugin_sdk_broker

    original = plugin_sdk_broker.transfer_limit

    def tiny_reply(op, *, reply):
        return 1 if op is Op.ARCHIVE_RECORDS and reply else original(op, reply=reply)

    call = await make_call(sessions, capacity)
    monkeypatch.setattr(plugin_sdk_broker, "transfer_limit", tiny_reply)
    async with running_worker(monkeypatch) as worker:
        response = await invoke(worker, call, "bulk-receipts")
    assert response.payload == {"code": "sdk_payload_budget"}
    assert await state(sessions) == (0, 0, 0)


@pytest.mark.parametrize("boundary", ["batch", "readonly", "select-only"])
async def test_lost_nondurable_ack_preserves_exact_worker_failure(
    sessions, capacity, monkeypatch, boundary
):
    call = await make_call(sessions, capacity)
    reached, release = asyncio.Event(), asyncio.Event()
    op = Op.BATCH_END if boundary == "batch" else Op.TX_END
    if boundary == "batch":
        payload = call_payload("atomic", args=[False])
    else:
        call.db = Database(sessions, call.plugin_id, readonly=boundary == "readonly")
        payload = call_payload("sql", args=[[["SELECT 1 AS fixture", {}]]])
    async with running_worker(monkeypatch) as worker:

        async def dispatch():
            async def request(kind, body, *, deadline, handler):
                async def hold_ack(scope):
                    result = await handler(scope)
                    if scope.frame.payload.get("op") == op:
                        reached.set()
                        await release.wait()
                    return result

                return await worker.request(kind, body, deadline=deadline, handler=hold_ack)

            return await broker(call).invoke(request, payload)

        task = asyncio.create_task(dispatch())
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            os.kill(worker.pid, signal.SIGKILL)
            with pytest.raises(WorkerUnavailable) as failure:
                await asyncio.wait_for(task, timeout=10)
            assert type(failure.value) is WorkerUnavailable
            assert failure.value.code is WorkerCode.CRASHED
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    assert await state(sessions) == (0, 0, 0)


async def test_transaction_activity_keeps_child_batch_alive(sessions, capacity, monkeypatch):
    call = await make_call(sessions, capacity)
    monkeypatch.setattr(handles, "IDLE_SECONDS", 0.25)
    engine = sessions.kw["bind"].sync_engine

    def hold(conn, cursor, statement, parameters, context, executemany):
        if " AS long_fixture" in statement:
            await_only(asyncio.sleep(0.5))

    event.listen(engine, "before_cursor_execute", hold)
    try:
        async with running_worker(monkeypatch) as worker:
            reply = await invoke(worker, call, "atomic-slow")
        assert reply.payload == {"value": 15}
    finally:
        event.remove(engine, "before_cursor_execute", hold)


async def test_borrowed_handle_idles_without_rolling_back_parent(sessions, capacity, monkeypatch):
    call = await make_call(sessions, capacity)
    monkeypatch.setattr(handles, "IDLE_SECONDS", 0.25)
    reached = asyncio.Event()

    async def pause(**kwargs):
        reached.set()
        await asyncio.Event().wait()

    call.http = SimpleNamespace(request=pause)
    async with running_worker(monkeypatch) as worker, sessions.begin() as unit:
        await unit.execute(text("INSERT INTO fixture_ledger VALUES ('invented-owner-write')"))
        async with call.db.use(unit) as tx:
            with pytest.raises(SdkError, match="^transaction_idle$"):
                async with asyncio.timeout(2):
                    await invoke(
                        worker, call, "adopted-idle", borrowed_session=unit, borrowed_transaction=tx
                    )
            assert reached.is_set()
            assert unit.in_transaction()
            assert (await tx.execute("SELECT 13 AS fixture", {})).scalar_one() == 13
    assert await state(sessions) == (1, 0, 0)


async def test_independent_brokers_never_reuse_transaction_numbers(sessions, capacity, monkeypatch):
    call = await make_call(sessions, capacity)
    async with running_worker(monkeypatch) as worker:
        results = [await invoke(worker, call, "handle-guard") for _ in range(2)]
    first, second = [frame.payload["value"][0] for frame in results]
    assert first != second


async def test_remote_route_json_retains_native_containers(monkeypatch):
    document = {"fixture": [{"value": 1}, None]}
    call = SimpleNamespace(plugin_id="example.route", json=document)
    async with running_worker(monkeypatch) as worker:
        reply = await invoke(worker, call, "json-body")
    assert reply.payload == {"value": document}


async def test_remote_work_copies_callback_context(monkeypatch):
    call = SimpleNamespace(plugin_id="example.work")

    @asynccontextmanager
    async def lease():
        yield

    async with running_worker(monkeypatch) as worker:
        response = await invoke(worker, call, "work-context", work_lease=lease)
    assert response.payload == {"value": "callback"}


@pytest.mark.parametrize("held_first", [False, True])
async def test_remote_work_lease_and_callbacks_share_runtime_capacity(monkeypatch, held_first):
    owner = "example.capacity"
    entry = object()
    runtime = PluginRuntime(lambda: {owner: entry}, capacity=2)
    other = PluginRuntime(lambda: {owner: entry}, capacity=2)
    reached, release = asyncio.Event(), asyncio.Event()
    call = SimpleNamespace(plugin_id=owner, work=runtime.work(owner))

    async with running_worker(monkeypatch) as worker:

        async def remote():
            async with runtime.admit(owner):

                async def request(kind, body, *, deadline, handler):
                    async def pause(scope):
                        if scope.frame.payload.get("op") == Op.WORK_ACQUIRE:
                            if held_first:
                                reached.set()
                                await release.wait()
                            response = await handler(scope)
                            if not held_first:
                                reached.set()
                                await release.wait()
                            return response
                        return await handler(scope)

                    return await worker.request(kind, body, deadline=deadline, handler=pause)

                return await broker(call).invoke(request, call_payload("work-context", args=[]))

        task = asyncio.create_task(remote())
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            async with other.admit(owner):
                assert other.in_use == 1
            if held_first:
                async with runtime.admit(owner):
                    release.set()
                    response = await asyncio.wait_for(task, timeout=10)
                    assert response.payload == {"code": "runtime_capacity"}
            else:
                with pytest.raises(PluginRuntimeError, match="^runtime_capacity$"):
                    async with runtime.admit(owner):
                        pass
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    assert runtime.in_use == 0


async def test_archive_reservation_refusal_precedes_first_pull(sessions, capacity, monkeypatch):
    call = await make_call(sessions, lambda: capacity(slots=1))
    pulls = []

    async with running_worker(monkeypatch) as worker:

        async def request(kind, body, *, deadline, handler):
            async def observe(scope):
                async def pull(kind, payload, **kwargs):
                    pulls.append(kind)
                    return await scope.request(kind, payload, **kwargs)

                return await handler(
                    SimpleNamespace(frame=scope.frame, deadline=scope.deadline, request=pull)
                )

            return await worker.request(kind, body, deadline=deadline, handler=observe)

        with call.archive.admission.reserve(70001):
            response = await broker(call).invoke(request, call_payload("archive-body", args=[]))
    assert response.payload == {"code": "archive_capacity"}
    assert pulls == []


@pytest.mark.parametrize(
    "code",
    ["archive_query_kind", "archive_query_bytes", "archive_query_window", "invalid_progress"],
)
async def test_sdk_known_field_errors_cross_the_wire(sessions, capacity, monkeypatch, code):
    async def reader(*args):
        raise PluginArchiveError(code)

    async def progress(**kwargs):
        raise IngressError(400, code)

    call = await make_call(
        sessions,
        capacity,
        operation=SimpleNamespace(id="invented-operation", cancelled=False, progress=progress),
    )
    call.archive.record_reader = reader
    async with running_worker(monkeypatch) as worker:
        reply = await invoke(
            worker, call, "field-error", "progress" if code == "invalid_progress" else code
        )
    assert reply.payload == {"code": code}


@pytest.mark.parametrize(
    "args",
    [
        {"metric": "synthetic", "window": {}, "contract_version": 1},
        {"metric": "synthetic", "contract_version": 1},
    ],
    ids=["evidence-codec", "frame-codec"],
)
async def test_invalid_sdk_argument_keeps_fixed_protocol_failure(monkeypatch, args):
    call = SimpleNamespace(plugin_id="example.fields", health=SimpleNamespace(daily=lambda **_: {}))
    async with running_worker(monkeypatch) as worker:
        with pytest.raises(WorkerUnavailable) as failure:
            await invoke(worker, call, "raw", Op.HEALTH_DAILY.value, args)
        assert failure.value.code is WorkerCode.PROTOCOL


@pytest.mark.parametrize("wrap", [tuple, lambda items: dict(enumerate(items, 1))])
def test_sql_composite_cell_has_single_encoded_budget(wrap):
    items = ("z" * 40000,) * 2
    data = wrap(items)
    if isinstance(data, dict):
        data = {str(key): value for key, value in data.items()}
    with pytest.raises(SqlError, match="^sql_result_budget$"):
        cell_to_wire(data)


async def test_registered_worker_sdk_archive_json_and_import_boundary(
    worker, sessions, capacity, tmp_path, monkeypatch
):
    source = """
import json
import sys

async def sample(call):
    forbidden = ("app.db", "app.models", "app.main", "app.plugin_context", "app.plugin_runtime",
                 "fastapi", "sqlalchemy", "apscheduler.schedulers", "app.services.synchronization",
                 "app.services.operations.plugin_catalog", "app.core.plugin_http")
    loaded = sorted(name for name in sys.modules
                    if any(name == p or name.startswith(p + ".") for p in forbidden))
    document = json.loads(json.dumps(call.json))
    record = {"kind": "synthetic", "key": "invented-route-record", "body": {"fixture": 0}}
    receipts = await call.archive.append_records([record] * 2000)
    return {"imported": loaded, "body": document, "receipts": len(receipts)}

def setup(ctx):
    ctx.routes.add("POST", "/sample", sample)
"""
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", REGISTERED_BOOTSTRAP)
    document = {"items": ["invented", {"fixture": 0}]}
    call = await make_call(sessions, capacity, json=document)
    await worker.load(project(tmp_path, source))
    loaded = worker.loaded
    [entry] = loaded.registrations.descriptors
    address = entry.registration.callback.address
    payload = {
        "interface": address.interface,
        "callback": address.id,
        "slot": address.slot,
        "args": [],
        "remaining_ms": 1,
    }
    response = await broker(call).invoke(loaded.process.request, payload)
    assert response.payload == {"value": {"imported": [], "body": document, "receipts": 2000}}
    assert await state(sessions) == (0, 1, 0)


def test_sdk_argument_changes_affect_hello_digest(monkeypatch):
    from app.core import plugin_sdk_protocol, plugin_wire

    before = plugin_wire.SCHEMA_DIGEST
    updated = dict(plugin_sdk_protocol.SDK_REQUEST_SCHEMA[Op.TX_EXECUTE])
    updated["parameters"] = "string"
    monkeypatch.setitem(plugin_sdk_protocol.SDK_REQUEST_SCHEMA, Op.TX_EXECUTE, updated)
    assert plugin_wire.contract_digest() != before


def test_empty_sql_result_counts_metadata_bytes():
    from app.db.plugin_sql import _collect

    result = SimpleNamespace(keys=lambda: ["x" * (1024 * 1024)], fetchmany=lambda _: [])
    with pytest.raises(SqlError, match="^sql_result_budget$"):
        _collect(result)


@pytest.mark.checkout_limit
async def test_pool_checkout_deadline_includes_core_checkout(tmp_path, capacity, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'checkout.db'}", pool_size=1, max_overflow=0
    )
    async with engine.begin() as connection:
        from app.db.base import Base

        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        call = await make_call(sessions, capacity)
        async with running_worker(monkeypatch) as worker, engine.connect() as blocker:
            assert not blocker.closed
            async with asyncio.timeout(2):
                reply = await invoke(worker, call, "sql", [["SELECT 1 AS fixture", {}]])
            assert reply.payload == {"code": "transaction_busy"}
        async with running_worker(monkeypatch) as worker:
            assert (
                await invoke(worker, call, "sql", [["SELECT 1 AS fixture", {}]])
            ).kind is Kind.OK
    finally:
        await engine.dispose()


async def test_lost_worker_ack_after_persisted_delivery_error_is_unknown(
    sessions, capacity, monkeypatch
):
    from app.plugin_sdk_broker import OutcomeUnknown
    from app.services.operations.plugin_sending import DeliveryHttp, SendError

    call = await make_call(sessions, capacity)
    reached, release = asyncio.Event(), asyncio.Event()

    async def delivery(method, url, options):
        async with sessions.begin() as session:
            await session.execute(text("INSERT INTO fixture_ledger VALUES ('invented-delivery')"))
        raise SendError("delivery_unavailable")

    call.http = DeliveryHttp(delivery)
    async with running_worker(monkeypatch) as worker:

        async def request(kind, body, *, deadline, handler):
            async def drop_ack(scope):
                reply = await handler(scope)
                assert reply.payload == {"code": "delivery_unavailable"}
                reached.set()
                await release.wait()
                return reply

            return await worker.request(kind, body, deadline=deadline, handler=drop_ack)

        async def dispatch():
            return await broker(call).invoke(request, call_payload("delivery-error", args=[]))

        task = asyncio.create_task(dispatch())
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            assert await state(sessions) == (1, 0, 0)
            os.kill(worker.pid, signal.SIGKILL)
            with pytest.raises(OutcomeUnknown, match="^outcome_unknown$"):
                await asyncio.wait_for(task, timeout=10)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


async def test_archive_attachment_uses_one_reservation_and_releases_it(
    sessions, capacity, monkeypatch
):
    call = await make_call(sessions, lambda: capacity(slots=1))
    async with running_worker(monkeypatch) as worker:
        response = await invoke(worker, call, "archive-body")
    assert response.payload == {"value": 70001}
    with call.archive.admission.reserve(70001):
        assert call.archive.reservation is None
