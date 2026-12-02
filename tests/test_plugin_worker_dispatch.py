"""Verify callback results and scope ownership through real worker interpreters."""

import ast
import asyncio
from pathlib import Path

import pytest
from support.plugin_broker_peer import REGISTERED_BOOTSTRAP
from test_plugin_worker_registration import (
    ALL_CALLBACKS,
    ALL_EXTENSIONS,
    builder,
    deadline,
    project,
    worker_fixture,  # noqa: F401
    worker_stub_sdk,  # noqa: F401
)

from app import plugin_sdk_remote_archive, plugin_worker_calls
from app.core import plugin_sql_result
from app.core.plugin_sdk_protocol import Op, SdkError
from app.core.plugin_wire import Frame, Kind, ReplyCode
from app.plugin_sdk_remote_transport import _raise_reply
from app.services.operations import plugin_process
from app.services.operations.plugin_loader import PluginLoadError
from app.services.operations.plugin_process_watch import Response
from app.services.operations.plugin_registry import route_id
from app.services.operations.plugin_worker_loader import ApprovedRelease

WINDOW_PAYLOAD = {
    "start": "2099-01-01T00:00:00.000000Z",
    "stop": "2099-01-02T00:00:00.000000Z",
    "timezone": "UTC",
    "metrics": [],
    "sources": [],
}


@pytest.mark.parametrize(
    ("interface", "exception", "code"),
    [
        ("metrics", 'HealthReadError("invalid_window")', "invalid_window"),
        ("metrics", 'MetricHistoryError("history_busy")', "history_busy"),
        ("metrics", 'SqlError("sql_result_budget")', "sql_result_budget"),
        ("metrics", 'ValueError("invalid_window")', "callback_failed"),
        ("metrics", 'SqlError("SYNTHETIC_EXCEPTION_TEXT")', "callback_failed"),
        ("routes", 'HealthReadError("invalid_window")', "route_failed"),
    ],
)
@pytest.mark.usefixtures("worker_stub_sdk")
async def test_callback_domain_error_keeps_its_fixed_code(
    tmp_path, worker, interface, exception, code
):
    source = f"""
from app.core.plugin_sdk import HealthReadError, MetricHistoryError, SqlError

async def fail(call, *args):
    raise {exception}

def setup(ctx):
    ctx.routes.add("GET", "/status", fail)
    ctx.metrics.add("fixture-metric", fail, unit="sample", method_version="fixture-v1")
"""
    await worker.load(project(tmp_path, source, extensions=("routes", "frontend", "metrics")))
    reply = await worker.call(
        interface,
        "fixture-metric" if interface == "metrics" else route_id("GET", "/status"),
        args=[WINDOW_PAYLOAD] if interface == "metrics" else [],
    )
    assert reply.kind == Kind.ERR
    assert reply.payload == {"code": code}


@pytest.mark.parametrize(
    ("interface", "expected"), [("metrics", "transaction_closed"), ("routes", "route_failed")]
)
async def test_closed_remote_transaction_keeps_callback_error_contract(
    tmp_path, worker, monkeypatch, interface, expected
):
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", REGISTERED_BOOTSTRAP)
    source = """
async def closed_transaction(call, *args):
    async with call.db.transaction() as transaction:
        pass
    await transaction.execute("SELECT 1", {})

def setup(ctx):
    ctx.routes.add("GET", "/status", closed_transaction)
    ctx.metrics.add("fixture-metric", closed_transaction, unit="sample",
                    method_version="fixture-v1")
"""
    await worker.load(project(tmp_path, source, extensions=("routes", "frontend", "metrics")))
    loaded = worker.loaded
    registration = next(
        item.registration
        for item in loaded.registrations.descriptors
        if item.interface == interface
    )
    ops = []

    async def respond(scope):
        assert scope.frame.kind is Kind.SDK
        op = Op(scope.frame.payload["op"])
        ops.append(op)
        return Response(Kind.OK, {"value": 1 if op is Op.TX_OPEN else None})

    reply = await loaded.call(
        registration.callback.address,
        [WINDOW_PAYLOAD] if interface == "metrics" else [],
        {
            "plugin_id": "fixture.worker",
            "caps": [Op.TX_OPEN.value],
            "handles": {},
            "metrics_result": None,
            "metrics_window": None,
        },
        handler=respond,
        deadline=deadline(),
    )
    assert ops == [Op.TX_OPEN, Op.TX_END]
    assert reply.kind is Kind.ERR
    assert reply.payload == {"code": expected}


def test_worker_sql_codes_match_sdk_producers():
    expected = set()
    for module in (plugin_sql_result, plugin_sdk_remote_archive):
        for node in ast.walk(ast.parse(Path(module.__file__).read_text())):
            if isinstance(node, ast.Call) and ast.unparse(node.func) in {
                "SqlError",
                "sdk.SqlError",
            }:
                (arg,) = node.args
                assert isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                expected.add(ReplyCode(arg.value))

    for op in (Op.TX_EXECUTE, Op.TX_END):
        for code in ReplyCode:
            with pytest.raises((plugin_sql_result.SqlError, SdkError)) as caught:
                _raise_reply(op, Frame(Kind.ERR, 2, None, "0" * 32, {"code": code.value}))
            if isinstance(caught.value, plugin_sql_result.SqlError):
                expected.add(ReplyCode(caught.value.args[0]))

    assert plugin_worker_calls._SQL_CODES == expected


@pytest.mark.parametrize("interface", ["routes", "umay"])
@pytest.mark.usefixtures("worker_stub_sdk")
async def test_json_callback_rejects_original_tuple(tmp_path, worker, interface):
    from app.api.plugin_dispatch import json_result
    from app.api.plugin_extension_http import ExtensionError
    from app.core.plugin_validation import PluginValidationError, bounded_value

    source = """
async def status(call, *args):
    return {"list": [("fixture",)]}

def setup(ctx):
    ctx.routes.add("GET", "/status", status)
    ctx.umay.add("fixture-tool", status, description={"tr": "Deneme", "en": "Fixture"},
                 input_schema={"type": "object", "properties": {}, "additionalProperties": False})
"""
    await worker.load(project(tmp_path, source, extensions=("routes", "frontend", "umay_tools")))
    value = {"list": [("fixture",)]}
    if interface == "routes":
        with pytest.raises(ExtensionError) as caught:
            json_result(value, 65536, head=False)
        assert caught.value.detail == "invalid_route_result"
        reply = await worker.call("routes", route_id("GET", "/status"))
        assert reply.payload == {"code": "invalid_route_result"}
    else:
        with pytest.raises(PluginValidationError, match="^non_json_value$"):
            bounded_value(value, postgres=True)
        reply = await worker.call("umay", "fixture-tool", args=[{}])
        assert reply.payload == {"code": "callback_failed"}
    assert reply.kind == Kind.ERR


@pytest.mark.usefixtures("worker_stub_sdk")
async def test_callback_local_cancel_leaves_concurrent_call_alive(tmp_path, worker):
    release_peer = tmp_path / "release-peer"
    source = f"""
import asyncio
from pathlib import Path

peer_entered = asyncio.Event()

async def interrupted(call):
    await peer_entered.wait()
    task = asyncio.create_task(asyncio.sleep(0))
    task.cancel()
    await task

async def peer(call):
    peer_entered.set()
    while not Path({str(release_peer)!r}).exists():
        await asyncio.sleep(0.01)
    return {{"state": "finished"}}

def setup(ctx):
    ctx.routes.add("GET", "/interrupted", interrupted)
    ctx.routes.add("GET", "/peer", peer)
"""
    await worker.load(project(tmp_path, source))
    peer = asyncio.create_task(worker.call("routes", route_id("GET", "/peer"), seconds=6))
    try:
        interrupted = await worker.call("routes", route_id("GET", "/interrupted"), seconds=2)
        assert interrupted.kind == Kind.ERR
        assert interrupted.payload == {"code": "route_failed"}
        assert not peer.done()
    finally:
        release_peer.touch()
        reply = await peer
    assert reply.payload == {"value": {"state": "finished"}}
    assert (await worker.call("routes", route_id("GET", "/peer"))).payload == reply.payload


async def test_unbound_fixed_bootstrap_reports_sdk_unavailable(tmp_path, worker):
    await worker.load(project(tmp_path, ALL_CALLBACKS, extensions=ALL_EXTENSIONS, receiver=True))
    reply = await worker.call("routes", route_id("GET", "/status"))
    assert reply.kind == Kind.ERR
    assert reply.payload == {"code": "sdk_unavailable"}
    policy = await worker.call("readers", "fixture-reader", slot="merge_devices", args=[[]])
    assert policy.kind == Kind.OK
    assert policy.payload == {"value": []}


@pytest.mark.parametrize("expression", ["UserList([DailyRead(days={})])", '"text"', 'b"bytes"'])
@pytest.mark.usefixtures("worker_stub_sdk")
async def test_reader_accepts_sequence_of_daily_values_only(tmp_path, worker, expression):
    source = (
        ALL_CALLBACKS.replace(
            "from app.core.plugin_sdk import ArchiveBounds, CandidateKey, SourceSelection",
            "from collections import UserList\n"
            "from app.core.plugin_sdk import ArchiveBounds, CandidateKey, DailyRead, "
            "SourceSelection",
        )
        .replace(
            "async def bounds",
            f"async def daily(call, window):\n    return {expression}\nasync def bounds",
        )
        .replace("daily=general", "daily=daily")
    )
    await worker.load(project(tmp_path, source, extensions=ALL_EXTENSIONS, receiver=True))
    reply = await worker.call("readers", "fixture-reader", slot="daily", args=[WINDOW_PAYLOAD])
    if expression.startswith("UserList"):
        assert reply.payload == {"value": [{"days": {}, "step_hours": None}]}
    else:
        assert reply.payload == {"code": "callback_failed"}


@pytest.mark.usefixtures("worker_stub_sdk")
async def test_callback_address_cannot_be_reused_in_another_worker(tmp_path, worker):
    record = worker.stage(project(tmp_path))
    loader = worker.loader()
    approved = ApprovedRelease.from_record(record)
    first = await loader.start(record, builder(record), worker.registry, approved=approved)
    try:
        second = await loader.start(record, builder(record), worker.registry, approved=approved)
        try:
            [first_route] = first.registrations.descriptors
            [second_route] = second.registrations.descriptors
            foreign = first_route.registration.callback.address
            own = second_route.registration.callback.address
            assert (foreign.interface, foreign.slot, foreign.id) == (
                own.interface,
                own.slot,
                own.id,
            )
            assert (await second.call(own, [], {}, deadline=deadline())).kind == Kind.OK
            with pytest.raises(PluginLoadError, match="^invalid_callback_owner$"):
                await second.call(foreign, [], {}, deadline=deadline())
        finally:
            await second.close()
    finally:
        await first.close()
