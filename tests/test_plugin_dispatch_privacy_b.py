"""Compare opaque author exceptions and verify the fixed worker reveals no diagnostics."""

import os
from contextlib import AsyncExitStack
from unittest.mock import Mock

import pytest
from support.plugin_dispatch_project import project
from test_plugin_dispatch_process import WINDOW, callback, context, in_process, read_chunks
from test_plugin_worker_registration import ALL_CALLBACKS, ALL_EXTENSIONS, deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.api.plugin_extension_http import ExtensionError
from app.core import plugin_sdk as sdk
from app.core.plugin_dispatch_port import ReplayUnit, dispatch_for
from app.plugin_dispatch_results import CallbackFailed
from app.services.operations.plugin_export import ExportError

PRIVATE = "invented-opaque-callback-data"
CODE = (
    f"PRIVATE = {PRIVATE!r}\n"
    + ALL_CALLBACKS.replace("fixture_hook", "fixture-hook")
    + """
import os
from pathlib import Path

def observed():
    with Path(AUDIT).open("a") as audit:
        audit.write(str(os.getpid()) + chr(10))

class AuthorFailure(RuntimeError):
    pass

async def fail(call, *args):
    observed()
    raise AuthorFailure(PRIVATE)

def fail_policy(*args):
    observed()
    raise AuthorFailure(PRIVATE)

original = setup
def setup(ctx):
    global general, normalizer, webhook, bounds, policy, merge
    general = normalizer = webhook = bounds = fail
    policy = merge = fail_policy
    original(ctx)
"""
)


async def invoke(path, registrations, interface, slot=None):
    proxy = callback(registrations, interface, slot=slot)
    call = context(body=b"synthetic", operation=None)
    kwargs = {"deadline": deadline()}
    batch = Mock(spec=sdk.ArchiveBatch)
    batch.session = None
    if interface == "readers":
        if slot in ("duplicate_policy", "source_match"):
            return await path.workout_policy(proxy, slot, (), **kwargs)
        if slot == "merge_devices":
            return await path.device_policy(proxy, (), **kwargs)
        return await path.read(proxy, slot, call, WINDOW, **kwargs)
    if interface == "normalizers":
        return await path.normalize(proxy, call, [], unit=ReplayUnit(batch), **kwargs)
    if interface == "imports":
        return await path.import_file(
            proxy, call, read_chunks(b"synthetic"), input_limit=128, **kwargs
        )
    if interface in ("routes", "exporters"):
        async with AsyncExitStack() as stack:
            invocation = (
                path.route(proxy, call, **kwargs)
                if interface == "routes"
                else path.export(proxy, call, {}, **kwargs)
            )
            return await stack.enter_async_context(invocation)
    if interface == "events":
        return await path.event(
            proxy, call, sdk.SyncEvent("synthetic", "synthetic", WINDOW, {}), **kwargs
        )
    if interface == "webhooks":
        return await path.webhook(proxy, call, call.body, **kwargs)
    if interface == "metrics":
        return await path.metric(proxy, call, WINDOW, **kwargs)
    if interface in ("senders", "umay"):
        return await getattr(path, "sender" if interface == "senders" else "umay")(
            proxy, call, {}, **kwargs
        )
    return await getattr(path, "source" if interface == "sources" else "job")(proxy, call, **kwargs)


async def test_all_callback_failure_families_are_value_free(tmp_path, worker, caplog, capsys):
    audit = tmp_path / "callback-pids"
    code = f"AUDIT = {str(audit)!r}\n" + CODE
    await worker.load(project(tmp_path, code, extensions=ALL_EXTENSIONS, receiver=True))
    local, remote = in_process(worker, code), worker.loaded.registrations
    reader_slots = (
        "daily",
        "heart_rate",
        "workouts",
        "archive_bounds",
        "devices",
        "availability",
        "duplicate_policy",
        "source_match",
        "merge_devices",
    )
    cases = [
        *(("readers", slot) for slot in reader_slots),
        *((item.interface, None) for item in remote.descriptors if item.interface != "readers"),
    ]
    child = worker.loaded.process.pid
    assert child != os.getpid()
    for index, (interface, slot) in enumerate(cases, start=1):
        with pytest.raises(RuntimeError) as local_error:
            await invoke(dispatch_for(local), local, interface, slot)
        assert type(local_error.value).__name__ == "AuthorFailure"
        family = {"routes": ExtensionError, "exporters": ExportError}.get(interface, CallbackFailed)
        with pytest.raises(family) as remote_error:
            await invoke(dispatch_for(remote), remote, interface, slot)
        error = remote_error.value
        if interface == "routes":
            assert (error.status_code, error.detail) == (500, "route_failed")
        else:
            assert str(error) in {"callback_failed", "export_failed"}
        assert PRIVATE not in repr(error)
        assert audit.read_text().splitlines() == [str(os.getpid()), str(child)] * index
    captured = capsys.readouterr()
    assert PRIVATE not in caplog.text + captured.out + captured.err


async def test_source_and_umay_total_json_budgets(tmp_path, worker, caplog):
    from test_plugin_umay import dispatch as dispatch_tool
    from test_plugin_umay import tool_host

    from app.core.plugin_callback_values import json_reply
    from app.core.plugin_wire_values import WireError

    source = """
async def oversized(call, *args):
    return {str(index): "v" * 8192 for index in range(9)}

def setup(ctx):
    label = {"tr": "Deneme", "en": "Synthetic"}
    ctx.sources.add("synthetic-source", pull=oversized, label=label)
    ctx.umay.add("synthetic-tool", oversized, description=label, effect="read",
                 input_schema={"type": "object", "properties": {}, "additionalProperties": False})
"""
    await worker.load(project(tmp_path, source, extensions=("sources", "frontend", "umay_tools")))
    local, remote = in_process(worker, source), worker.loaded.registrations
    raw = await dispatch_for(local).source(
        callback(local, "sources"), context(), deadline=deadline()
    )
    with pytest.raises(WireError):
        json_reply(raw)
    with pytest.raises(CallbackFailed, match="^callback_failed$"):
        await dispatch_for(remote).source(
            callback(remote, "sources"), context(), deadline=deadline()
        )

    for registrations in (local, remote):
        path = dispatch_for(registrations)
        proxy = callback(registrations, "umay")

        async def invoke_tool(_, args, path=path, proxy=proxy):
            return await path.umay(proxy, context(), args, deadline=deadline())

        host = tool_host(invoke_tool)
        reply = await dispatch_tool(host, host.snapshot(), {"n": 17})
        assert reply == ({"error": "plugin_tool_refused"}, False)
    assert "v" * 8192 not in caplog.text
