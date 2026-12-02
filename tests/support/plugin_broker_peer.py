"""Synthetic callbacks driven through the real worker-side SDK."""

import asyncio
from contextlib import aclosing
from datetime import UTC, datetime

from app.core import plugin_sdk as sdk
from app.core.plugin_evidence_codec import wire_data
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_sdk_protocol import Op, SdkError
from app.core.plugin_wire import Kind
from app.plugin_sdk_remote import remote_call
from app.services.operations.plugin_process import WorkerIdentity, worker_main
from app.services.operations.plugin_process_watch import Response

BOOTSTRAP = """\
import sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[1] + '/tests')
from app.services.operations.plugin_process_limits import bind_worker_parent
bind_worker_parent(int(sys.argv[3]))
from support.plugin_broker_peer import entry
entry(sys.argv)
"""
IDENTITY = WorkerIdentity(1, "broker-fixture", 3, "d" * 64, "e" * 64)
OWNER = "example.broker"
START = datetime(2044, 2, 3, 4, tzinfo=UTC)
RECORD = {
    "key": "imaginary-archive-row",
    "kind": "synthetic",
    "body": {"fixture": "invented"},
    "start_time": START.isoformat(),
}
INSERT = "INSERT INTO fixture_ledger (label) VALUES (:label)"
_last_call = None


async def sql(call, statements):
    result = []
    async with call.db.transaction() as tx:
        for statement, parameters in statements:
            value = await tx.execute(statement, parameters)
            result.append([list(value.columns), [list(row) for row in value.all()], value.rowcount])
    return result


async def rollback_budget(call, statement):
    try:
        async with call.db.transaction() as tx:
            await tx.execute(INSERT, {"label": "rolled-back"})
            try:
                await tx.execute(statement, {})
            except sdk.SqlError as error:
                first = str(error)
            else:
                return "unexpected_success"
    except (sdk.SqlError, SdkError) as error:
        return [first, str(error)]
    return "unexpected_commit"


async def atomic(call, *, replay):
    async with call.db.transaction() as tx:
        async with call.archive.batch(transaction=tx) as batch:
            [record] = await batch.append_records([RECORD])
            await batch.project(
                "steps",
                {
                    "start_time": START,
                    "end_time": START.replace(hour=5),
                    "value": 0,
                    "unit": "count",
                },
                record_id=record.id,
                key="invented-projection",
            )
            await tx.execute(INSERT, {"label": "invented-bookkeeping"})
            if not replay:
                return [record.id, record.duplicate]
            async with aclosing(
                call.archive.replay("synthetic", since="2044-02-03", transaction=tx, page_size=1)
            ) as pages:
                [row] = await anext(pages)
                assert row["record_id"] == record.id
                await call.http.post("https://fixture.invalid/phase", json={"phase": "replay"})
    return None


async def borrowed(call, with_transaction=False):
    if with_transaction:
        async with call.db.transaction() as tx:
            async with call.archive.batch(transaction=tx) as batch:
                [record] = await batch.append_records([RECORD])
                await tx.execute(INSERT, {"label": "borrowed"})
    else:
        async with call.archive.batch() as batch:
            [record] = await batch.append_records([RECORD])
    return record.id


async def overlapping(call):
    async with call.db.transaction() as tx:
        first, second = await asyncio.gather(
            tx.execute("SELECT CAST(:n AS INTEGER) AS fixture", {"n": 7}),
            tx.execute("SELECT CAST(:n AS INTEGER) AS fixture", {"n": 8}),
            return_exceptions=True,
        )
        return [first.scalar_one(), str(second)]


async def adopted(call):
    tx, batch = call.borrowed_transaction, call.borrowed_batch
    assert (await tx.execute("SELECT 13 AS fixture", {})).scalar_one() == 13
    [record] = await batch.append_records([RECORD])
    async with aclosing(
        call.archive.replay("synthetic", since="2044-02-03", transaction=tx, page_size=1)
    ) as pages:
        [row] = await anext(pages)
        assert row["record_id"] == record.id
    return record.id


async def raw(scope, op, args, handle=None):
    payload = {"op": op, "args": args}
    if handle is not None:
        payload["handle"] = handle
    reply = await scope.request(Kind.SDK, payload, deadline=scope.deadline)
    return reply.payload


async def raw_concurrent(scope):
    opened = await raw(scope, Op.TX_OPEN.value, {})
    ident = opened["value"]
    first, second = await asyncio.gather(
        raw(
            scope,
            Op.TX_EXECUTE.value,
            {"statement": "SELECT CAST(:n AS INTEGER) AS serial_fixture", "parameters": {"n": 17}},
            ident,
        ),
        raw(
            scope,
            Op.TX_EXECUTE.value,
            {"statement": "SELECT CAST(:n AS INTEGER) AS queued_fixture", "parameters": {"n": 19}},
            ident,
        ),
    )
    assert await raw(scope, Op.TX_END.value, {"ok": True}, ident) == {"value": None}
    return [first, second]


async def handle_guard(scope):
    tx = (await raw(scope, Op.TX_OPEN.value, {}))["value"]
    child = (await raw(scope, Op.BATCH_OPEN.value, {"transaction": tx}))["value"]
    wrong = await raw(
        scope, Op.TX_EXECUTE.value, {"statement": "SELECT 1", "parameters": {}}, child
    )
    await raw(scope, Op.BATCH_END.value, {"ok": False}, child)
    await raw(scope, Op.TX_END.value, {"ok": False}, tx)
    closed = await raw(scope, Op.TX_EXECUTE.value, {"statement": "SELECT 1", "parameters": {}}, tx)
    return [tx, wrong, closed]


async def health(call, action, bounds, prior=None):
    window = sdk.CivilWindow(*bounds)
    if action == "read":
        page = await call.health.daily("resting_bpm", window=window)
        sleep = await call.health.sleep_sessions(window=window)
        coverage = await call.health.coverage("resting_bpm", window=window)
        history = await call.metrics.history(prior or "invented", detail="summary")
        return [wire_data(page), wire_data(sleep), wire_data(coverage), wire_data(history)]
    if action == "refresh":
        await call.metrics.refresh(prior or "invented", window=window)
        return None
    if action == "result":
        page = await call.health.daily("resting_bpm", window=window)
        return wire_data(
            call.metrics.result(
                value=0,
                inputs=(page.ref if prior is None else prior,),
                parameters={"synthetic": 0},
            )
        )
    raise AssertionError("unknown health fixture")


async def other_ports(call, window):
    instant = datetime.fromisoformat(window)
    read = sdk.ReadWindow(instant, instant.replace(hour=7), metrics=("steps",), sources=(OWNER,))
    # A body too large for an SDK frame exercises the reverse pull path.
    body = b"fixture" * 31_000
    stored = await call.archive.append_payload(body, media_type="application/octet-stream")
    receipts = await call.archive.append_records([RECORD])
    days = await call.archive.daily("steps", window=read)
    rows = await call.archive.query("steps", window=read)
    response = await call.http.request(
        "POST",
        "https://fixture.invalid/echo",
        body=body,
        idempotency_key="fixture-call",
    )
    offline = await call.work.run(sum, (1, 2, 3))
    await call.operation.progress(stage="fixture", completed=1, total=2)
    secret = await call.secrets.read("invented-name")
    job = await call.jobs.enqueue("fixture", dedupe_key="invented-key")
    return [
        stored.sha256,
        receipts[0].content_hash,
        next(iter(days[0].days)).isoformat(),
        rows,
        response.status_code,
        len(response.body),
        offline,
        secret,
        job,
        call.operation.id,
        call.settings["list"] == (1, 2),
        call.operation.cancelled,
    ]


async def _fixture_command(scope, call, action, args):
    match action:
        case "sql-summary":
            async with call.db.transaction() as tx:
                result = await tx.execute(args[0], {})
                return [len(result.rows), len(result.rows[0][0]), result.columns[0]]
        case "atomic":
            return await atomic(call, replay=args[0])
        case "concurrent":
            return await overlapping(call)
        case "raw-concurrent":
            return await raw_concurrent(scope)
        case "handle-guard":
            return await handle_guard(scope)
        case "raw":
            return await raw(scope, *args)
        case "leak":
            tx = await raw(scope, Op.TX_OPEN.value, {})
            ident = tx["value"]
            await raw(
                scope,
                Op.TX_EXECUTE.value,
                {"statement": INSERT, "parameters": {"label": "leak"}},
                ident,
            )
            batch = await raw(scope, Op.BATCH_OPEN.value, {"transaction": ident})
            assert "value" in batch
            return await raw(scope, Op.TX_END.value, {"ok": True}, ident)
        case "hold":
            async with call.db.transaction() as tx:
                await tx.execute(INSERT, {"label": "idle"})
                await call.http.post("https://fixture.invalid/phase", json={"phase": "idle"})
                await asyncio.Event().wait()
        case _:
            raise AssertionError("unknown broker fixture")


CALLBACKS = {
    "sql": sql,
    "borrowed": borrowed,
    "adopted": adopted,
    "budget": rollback_budget,
    "health": health,
    "ports": other_ports,
}


async def dispatch(scope):
    global _last_call

    frame = scope.frame
    if frame.kind in (Kind.START, Kind.STOP):
        return Response(Kind.OK, {"value": None})
    args = frame.payload["args"]
    action = frame.payload["slot"]
    call = remote_call(scope, frame.payload["context"], nested_handler=dispatch)
    try:
        match action:
            case "matrix":
                value = [
                    name
                    for name in (
                        "db",
                        "archive",
                        "health",
                        "metrics",
                        "work",
                        "jobs",
                        "http",
                        "secrets",
                    )
                    if hasattr(call, name)
                ]
            case "capture":
                _last_call = call
                value = None
            case "late-secret":
                value = await _last_call.secrets.read("invented-name")
            case _ if action in CALLBACKS:
                value = await CALLBACKS[action](call, *args)
            case _:
                value = await _fixture_command(scope, call, action, args)
    except (
        SdkError,
        sdk.SqlError,
        sdk.HealthReadError,
        sdk.MetricHistoryError,
        PluginHttpError,
    ) as error:
        return Response(Kind.ERR, {"code": str(error)})
    return Response(Kind.OK, {"value": value})


def entry(argv):
    worker_main(int(argv[2]), WorkerIdentity.from_arguments(argv[4:]), dispatch)


async def bulk_receipts(call, via_batch=False):
    records = [RECORD] * 2000
    if via_batch:
        async with call.archive.batch() as batch:
            receipts = await batch.append_records(records)
    else:
        receipts = await call.archive.append_records(records)
    return [len(receipts), len({receipt.id for receipt in receipts})]


async def json_body(call):
    import json

    return json.loads(json.dumps(call.json))


async def work_context(call):
    from contextvars import ContextVar

    marker = ContextVar("fixture_marker", default="default")
    marker.set("callback")
    return await call.work.run(marker.get)


async def archive_body(call):
    receipt = await call.archive.append_payload(b"z" * 70001, media_type="application/octet-stream")
    return receipt.size_bytes


async def field_error(call, field):
    if field == "progress":
        return await call.operation.progress(stage="fixture", completed=1)
    return await call.archive.query(
        field, window=sdk.ReadWindow(start=START, stop=START.replace(hour=5), timezone="UTC")
    )


async def adopted_idle(call):
    await call.borrowed_transaction.execute(INSERT, {"label": "invented-idle"})
    await call.http.post("https://fixture.invalid/phase", json={"phase": "idle"})
    await asyncio.Event().wait()


async def atomic_slow(call):
    async with call.db.transaction() as tx:
        async with call.archive.batch(transaction=tx):
            return (await tx.execute("SELECT 15 AS long_fixture", {})).scalar_one()


CALLBACKS.update(
    {
        "bulk-receipts": bulk_receipts,
        "json-body": json_body,
        "work-context": work_context,
        "archive-body": archive_body,
        "field-error": field_error,
        "atomic-slow": atomic_slow,
        "adopted-idle": adopted_idle,
    }
)


async def delivery_error(call, url="https://fixture.invalid/phase"):
    return await call.http.post(url, json={"phase": "delivery"})


CALLBACKS["delivery-error"] = delivery_error


REGISTERED_BOOTSTRAP = """\
import sys
sys.path.insert(0, sys.argv[1])
from app.services.operations.plugin_process_limits import bind_worker_parent
bind_worker_parent(int(sys.argv[3]))
from app.services.operations.plugin_process import WorkerIdentity, worker_main
from app.plugin_worker import WorkerRuntime
from app.plugin_sdk_remote import remote_call
identity = WorkerIdentity.from_arguments(sys.argv[4:])
worker_main(int(sys.argv[2]), identity, WorkerRuntime(identity, remote_call))
"""


async def pause_without_transaction(call):
    await call.http.post("https://fixture.invalid/phase", json={"phase": "idle"})


async def copied_archive_body(call, size, mismatch=False):
    captured = getattr(call, "body", b"")
    body = bytes(bytearray(captured)) if captured else b"z" * size
    if mismatch:
        body = b"y" + body[1:]
    receipt = await call.archive.append_payload(body, media_type="application/octet-stream")
    return [receipt.id, receipt.size_bytes]


async def batch_only(call):
    async with call.archive.batch() as batch:
        [receipt] = await batch.append_records([RECORD])
    return receipt.duplicate


async def rejected_work(call):
    try:
        await call.work.run(sum, (1, 2))
    except RuntimeError:
        await call.http.post("https://fixture.invalid/phase", json={"phase": "rejected"})
    return None


CALLBACKS.update(
    {
        "pause-without-transaction": pause_without_transaction,
        "copied-archive-body": copied_archive_body,
        "batch-only": batch_only,
        "rejected-work": rejected_work,
    }
)


async def separate_sql_units(call, first, second):
    await sql(call, first)
    return await sql(call, second)


CALLBACKS["separate-sql-units"] = separate_sql_units
