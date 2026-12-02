"""Exercise DTOs, capability selection and nested calls against a real worker."""

import json
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from uuid import UUID

import pytest
import time_machine
from support.metric_runtime import (
    METRIC,
    OWNER,
    WINDOW,
    history,
    make_host,
    record_measurement,
    register,
)
from support.plugin_broker_peer import START, atomic, health, other_ports
from support.plugin_process_peer import call_payload
from test_plugin_archive import capacity as capacity
from test_plugin_broker_transactions import broker, invoke, make_call, running_worker

from app.core import plugin_sdk as sdk
from app.core.plugin_http import Response
from app.core.plugin_metric_contract import decode_prepared
from app.core.plugin_sdk_protocol import Op
from app.core.plugin_sql_result import SqlResult, sql_from_wire, sql_to_wire
from app.core.plugin_wire import Kind


class SyntheticOperation:
    id = sdk.OperationId("invented-operation")
    cancelled = False

    def __init__(self):
        self.updates = []

    async def progress(self, **values):
        self.updates.append(values)


class SyntheticWork:
    async def run(self, function, *args):
        return function(*args)


class SyntheticHttp:
    async def request(
        self, method, url, *, headers=None, body=None, json=None, idempotency_key=None
    ):
        assert (method, url, idempotency_key) == (
            "POST",
            "https://fixture.invalid/echo",
            "fixture-call",
        )
        return Response(201, {"content-type": "application/octet-stream"}, body)


async def test_non_stream_ports_round_trip_against_in_process(sessions, capacity, monkeypatch):
    observed = []
    operation = SyntheticOperation()

    async def read(name):
        assert name == "invented-name"
        return "synthetic-fixture"

    async def enqueue(local_id, *, dedupe_key):
        assert (local_id, dedupe_key) == ("fixture", "invented-key")
        return "invented-job"

    @asynccontextmanager
    async def work_lease():
        observed.append("acquired")
        try:
            yield
        finally:
            observed.append("released")

    call = await make_call(
        sessions,
        capacity,
        settings=MappingProxyType({"list": (1, 2)}),
        http=SyntheticHttp(),
        work=SyntheticWork(),
        operation=operation,
        jobs=SimpleNamespace(enqueue=enqueue),
        secrets=SimpleNamespace(read=read),
    )
    await atomic(call, replay=False)
    expected = await other_ports(call, START.isoformat())
    async with running_worker(monkeypatch) as worker:
        actual = await invoke(worker, call, "ports", START.isoformat(), work_lease=work_lease)
    assert actual.kind is Kind.OK and actual.payload["value"] == expected
    assert observed == ["acquired", "released"]
    assert operation.updates == [{"stage": "fixture", "completed": 1, "total": 2}] * 2


def _without_ephemeral_refs(value):
    if isinstance(value, dict):
        return {key: _without_ephemeral_refs(child) for key, child in value.items() if key != "ref"}
    if isinstance(value, list):
        return [_without_ephemeral_refs(child) for child in value]
    return value


@time_machine.travel("2004-03-20T12:00:00Z", tick=False)
async def test_real_health_history_and_nested_metric_keep_receipts_scoped(
    sessions, tmp_path, monkeypatch
):
    host = make_host(sessions, tmp_path)
    await record_measurement(sessions, value=3.25, key="invented-broker-series")
    args = list(asdict(WINDOW).values())
    refs = []
    replay_prior = False
    async with running_worker(monkeypatch) as worker:
        outer = None

        async def compute(call, window):
            assert outer is not None and outer.sdk_scope is not None
            result = await broker(call).invoke(
                outer.sdk_scope.request,
                call_payload(
                    "health", callback=9, args=["result", args, refs[0] if replay_prior else None]
                ),
            )
            assert result.kind is Kind.OK
            prepared = decode_prepared(json.dumps(result.payload["value"]))
            refs.append(prepared.inputs[0])
            return prepared

        register(host, compute)
        async with host.runtime.admit(OWNER):
            call = host.contexts.job(OWNER)
            outer = broker(call)
            done = await outer.invoke(
                worker.request, call_payload("health", args=["refresh", args, METRIC])
            )
            assert done.kind is Kind.OK and done.payload == {"value": None}
            local = await health(call, "read", args, METRIC)
            remote = await invoke(worker, call, "health", "read", args, METRIC)
            assert remote.kind is Kind.OK
            assert _without_ephemeral_refs(remote.payload["value"]) == _without_ephemeral_refs(
                local
            )
            assert remote.payload["value"][0]["ref"] != local[0]["ref"]
            replay_prior = True
            outer = broker(call)
            denied = await outer.invoke(
                worker.request, call_payload("health", args=["refresh", args, METRIC])
            )
            assert denied.kind is Kind.ERR and denied.payload == {"code": "invalid_ref"}
        [published] = (await history(host)).items
        assert published.provenance == "host_read" and published.value == 0


@time_machine.travel("2004-03-20T12:00:00Z", tick=False)
async def test_capabilities_derive_from_local_context_and_missing_declaration_keeps_code(
    sessions, tmp_path, monkeypatch
):
    host = make_host(sessions, tmp_path)

    async def compute(_call, _window):
        pytest.fail("unexpected callback")

    register(host, compute, declaration="none")
    async with running_worker(monkeypatch) as worker, host.runtime.admit(OWNER):
        call = host.contexts.read(OWNER)
        actual = await invoke(worker, call, "matrix")
        assert actual.payload["value"] == ["db", "archive", "work"]
        denied = await invoke(
            worker,
            call,
            "raw",
            Op.HEALTH_DAILY.value,
            {"window": asdict(WINDOW), "metric": "resting_bpm", "contract_version": 1},
        )
        assert denied.payload == {"value": {"code": "sdk_unavailable"}}
        declared = await invoke(
            worker, host.contexts.job(OWNER), "health", "read", list(asdict(WINDOW).values())
        )
        assert declared.kind is Kind.ERR and declared.payload == {
            "code": "health_declaration_required"
        }


def test_remote_sdk_imports_without_database_fastapi_or_service_modules():
    root = Path(__file__).resolve().parents[1]
    source = """
import sys
sys.path.insert(0, sys.argv[1])
import app.plugin_sdk_remote
prohibited = ('sqlalchemy', 'asyncpg', 'fastapi', 'app.db', 'app.services')
loaded = sorted(name for name in sys.modules if name.startswith(prohibited))
if loaded:
    raise SystemExit(repr(loaded))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", source, str(root)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_explicit_sql_cell_codecs_preserve_types_and_immutable_collections():
    instant = datetime(2044, 2, 3, tzinfo=UTC)
    cells = (
        date(2044, 2, 3),
        instant,
        Decimal("2500.0001"),
        b"fixture\x00",
        UUID(int=19),
        MappingProxyType({"fixture": ("bytes", "literal-array")}),
    )
    result = SqlResult(("day", "instant", "number", "payload", "id", "json"), (cells,), None)
    decoded = sql_from_wire(sql_to_wire(result))
    assert decoded == result
    with pytest.raises(TypeError):
        decoded.rows[0][-1]["fixture"] = None
