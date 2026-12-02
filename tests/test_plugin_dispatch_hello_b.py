"""Reject incompatible callback schemas during HELLO with the fixed worker entry."""

import pytest

from app.core import plugin_sdk_schema as schema
from app.core import plugin_wire as wire
from app.services.operations import plugin_process
from app.services.operations.plugin_process import PluginProcess, WorkerIdentity
from app.services.operations.plugin_process_watch import WorkerUnavailable


@pytest.mark.parametrize(
    "field", ["import_summary", "context", "byte_stream", "selection", "length", "progress"]
)
async def test_b17_hello_rejects_different_callback_contract(monkeypatch, field):
    if field == "context":
        monkeypatch.setattr(
            schema, "CALL_CONTEXT_OPTIONAL", (*schema.CALL_CONTEXT_OPTIONAL, "fixture")
        )
    elif field == "length":
        monkeypatch.delitem(schema.CALLBACK_OBJECTS["byte_stream"], "length?", raising=False)
    elif field == "progress":
        result = schema.sdk_schema_signature()[schema.Op.OPERATION_PARSE.value].get("result", {})
        monkeypatch.delitem(result, "progress", raising=False)
    else:
        monkeypatch.setitem(
            schema.CALLBACK_OBJECTS, field, {**schema.CALLBACK_OBJECTS[field], "fixture": "integer"}
        )
    changed = wire.contract_digest()
    assert changed != wire.SCHEMA_DIGEST
    monkeypatch.setattr(plugin_process, "SCHEMA_DIGEST", changed)
    identity = WorkerIdentity(1, "fixture-build", 1, "1" * 64, "2" * 64)
    with pytest.raises(WorkerUnavailable, match="^worker_protocol$"):
        process = await PluginProcess.start(identity)
        await process.close()
