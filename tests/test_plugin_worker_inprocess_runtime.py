"""WorkerRuntime phase transitions and CALL handling, driven in-process.

The runtime is the fixed entry point that a plugin worker process serves. These tests stage a
synthetic release with the plugin test kit, hand the runtime its LOAD candidate through an
in-process host peer, and drive START, CALL and STOP frames directly.
"""

import asyncio
import contextlib
import itertools
import os
import shutil
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import pytest
from support.plugin_inprocess_worker_peer import FakeHost

from app.cli.plugin_authoring import new_project
from app.core.plugin_sdk_schema import Op
from app.core.plugin_types import DEFAULT_BUDGETS
from app.core.plugin_wire import Kind, ReplyCode
from app.core.plugin_wire_values import MAX_CHUNK, WireError, decode_bytes
from app.plugin_sdk_remote import remote_call
from app.plugin_worker import Phase, WorkerRuntime
from app.services.operations.plugin_development_tree import checkout_tree
from app.services.operations.plugin_process import WorkerIdentity
from app.services.operations.plugin_worker_loader import (
    ApprovedRelease,
    LoadCandidate,
    read_metadata,
)
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker

MODULE = "plugin_fixture__worker"
CONTEXT = {
    "plugin_id": "fixture.worker",
    "caps": [],
    "handles": {},
    "metrics_result": None,
    "metrics_window": None,
}
ROUTES = """
EVENTS = []

async def status(call):
    return {"state": "fixture"}

async def boom(call):
    raise RuntimeError("synthetic")

async def wide(call):
    return list(range(10_001))

async def secret(call):
    return {"secret": await call.secrets.read("token")}

def setup(ctx):
    ctx.routes.add("GET", "/status", status)
    ctx.routes.add("GET", "/boom", boom)
    ctx.routes.add("GET", "/wide", wide)
    ctx.routes.add("GET", "/secret", secret)
"""
HOOKS = """
EVENTS = []

class Hooks:
    def __init__(self, fail_start, fail_stop):
        self.fail_start, self.fail_stop = fail_start, fail_stop

    async def start(self):
        EVENTS.append("start")
        if self.fail_start:
            raise RuntimeError("synthetic start failure")

    async def stop(self):
        EVENTS.append("stop")
        if self.fail_stop:
            raise RuntimeError("synthetic stop failure")

async def status(call):
    return {"events": list(EVENTS)}

async def release():
    EVENTS.append("released")

def setup(ctx):
    ctx.routes.add("GET", "/status", status)
    ctx.resources.add(object(), close=release)
    return Hooks(FAIL_START, FAIL_STOP)
"""


class Staged:
    def __init__(self, worker, record, path):
        self.worker = worker
        self.record = record
        self.path = path
        self.identity = WorkerIdentity(
            1,
            version("healthos"),
            record.generation,
            record.archive_sha256,
            record.manifest_sha256,
        )

    def candidate(self, **changes) -> bytes:
        fields = dict(
            root=self.worker.code,
            helper_uid=os.geteuid(),
            record=self.record,
            approved=ApprovedRelease.from_record(self.record),
            settings={},
            budgets=DEFAULT_BUDGETS,
            bindings={},
            development=False,
        )
        fields.update(changes)
        return LoadCandidate(**fields).encode()


@pytest.fixture(name="stage", scope="module")
def stage_fixture(tmp_path_factory):
    """Stage each synthetic release once per module; runtimes load it independently."""
    root = tmp_path_factory.mktemp("inprocess-worker")
    staged: dict[tuple, Staged] = {}
    indexes = itertools.count()
    template = new_project("fixture.worker", root / "template")

    def stage(source, *, extensions=("routes", "frontend")):
        key = (source, extensions)
        if key not in staged:
            index = next(indexes)
            path = root / f"source-{index}"
            shutil.copytree(template, path, ignore=shutil.ignore_patterns(".git"))
            (path / MODULE / "__init__.py").write_text(source)
            manifest = path / "healthos-plugin.toml"
            manifest.write_text(
                manifest.read_text().replace(
                    '["routes", "frontend"]', repr(list(extensions)).replace("'", '"')
                )
            )
            worker = PluginWorker(root / f"worker-{index}")
            staged[key] = Staged(worker, worker.stage(path), path)
        return staged[key]

    try:
        yield stage
    finally:
        # Sealed release trees are read-only; let the temporary directory be removed.
        for directory, _, _ in os.walk(root):
            Path(directory).chmod(0o700)


@contextlib.asynccontextmanager
async def restored_task_factory():
    """An SDK runtime installs a task factory on LOAD; undo it before the loop is reused."""
    loop = asyncio.get_running_loop()
    factory = loop.get_task_factory()
    try:
        yield
    finally:
        loop.set_task_factory(factory)


@pytest.fixture(name="runtimes")
def runtimes_fixture():
    """Close every runtime's import hooks and threads."""
    created = []

    def make(identity, call_factory=None, *, use_sdk=False):
        runtime = WorkerRuntime(identity, call_factory, use_sdk=use_sdk)
        created.append(runtime)
        return runtime

    try:
        yield make
    finally:
        for runtime in created:
            runtime._code.close()
            runtime._work.close()


def stub_factory(scope, fields):
    return SimpleNamespace(**fields)


async def load(runtime, host, data):
    """Send LOAD, serve the candidate, and collect the complete registration description."""
    assert host.transfers.open(data)["stream"] == 1
    response = await runtime(host.scope(Kind.LOAD, {"offset": 0, "length": len(data)}))
    if response.kind is not Kind.REGISTERED:
        return response, None
    description = bytearray()
    while True:
        payload = response.payload
        assert payload["offset"] == len(description)
        description.extend(decode_bytes({k: payload[k] for k in ("base64", "raw_len")}))
        if len(description) == payload["length"]:
            return response, read_metadata(bytes(description))
        response = await runtime(host.scope(Kind.LOAD, {"offset": len(description)}))
        assert response.kind is Kind.REGISTERED


def callbacks(descriptions):
    return {
        (item["interface"], item["local_id"]): item["callbacks"]["callback"]
        for item in descriptions
    }


async def call(runtime, host, ids, local_id, *, context=None, interface="routes"):
    from app.services.operations.plugin_registry import route_id

    ident = ids[(interface, route_id("GET", local_id) if interface == "routes" else local_id)]
    scope = host.call_scope(interface, "callback", [], {} if context is None else context)
    scope.frame.payload["callback"] = ident
    return await runtime(scope)


async def started(stage, runtimes, source=ROUTES, *, call_factory=stub_factory, use_sdk=False):
    staged = stage(source)
    runtime = runtimes(staged.identity, call_factory, use_sdk=use_sdk)
    host = FakeHost()
    response, descriptions = await load(runtime, host, staged.candidate())
    assert response.kind is Kind.REGISTERED
    assert (await runtime(host.scope(Kind.START, {}))).payload == {"value": None}
    return runtime, host, callbacks(descriptions)


async def test_loaded_release_registers_starts_and_answers_calls(stage, runtimes):
    runtime, host, ids = await started(stage, runtimes)
    assert runtime._phase is Phase.ACTIVE
    response = await call(runtime, host, ids, "/status")
    assert (response.kind, response.payload) == (Kind.OK, {"value": {"state": "fixture"}})
    assert host.pulls == [(Kind.NEXT, {"stream": 1, "offset": 0})]


async def test_callback_failure_keeps_the_worker_active(stage, runtimes):
    runtime, host, ids = await started(stage, runtimes)
    assert (await call(runtime, host, ids, "/boom")).payload == {"code": "route_failed"}
    assert (await call(runtime, host, ids, "/status")).kind is Kind.OK
    assert runtime._active_calls == 0


async def test_route_result_over_the_json_node_limit_is_an_invalid_route_result(stage, runtimes):
    runtime, host, ids = await started(stage, runtimes)
    response = await call(runtime, host, ids, "/wide")
    assert response.payload == {"code": ReplyCode.INVALID_ROUTE_RESULT.value}


async def test_unknown_callback_and_calls_before_start_fail(stage, runtimes):
    staged = stage(ROUTES)
    runtime = runtimes(staged.identity, stub_factory)
    host = FakeHost()
    _, descriptions = await load(runtime, host, staged.candidate())
    ids = callbacks(descriptions)
    assert (await call(runtime, host, ids, "/status")).payload == {"code": "callback_failed"}
    assert (await runtime(host.scope(Kind.START, {}))).kind is Kind.OK
    scope = host.call_scope("routes", "callback", [], {}, callback=999)
    assert (await runtime(scope)).payload == {"code": "callback_failed"}


async def test_sdk_runtime_builds_the_call_view_from_the_host_context(stage, runtimes):
    async with restored_task_factory():
        runtime, host, ids = await started(stage, runtimes, call_factory=remote_call, use_sdk=True)
        host.responder = lambda request: "synthetic-secret"
        context = {**CONTEXT, "caps": [Op.SECRETS_READ.value]}
        response = await call(runtime, host, ids, "/secret", context=context)
    assert response.payload == {"value": {"secret": "synthetic-secret"}}
    assert host.ops == [Op.SECRETS_READ]


async def test_sdk_runtime_refuses_a_call_with_an_empty_context(stage, runtimes):
    async with restored_task_factory():
        runtime, host, ids = await started(stage, runtimes, call_factory=remote_call, use_sdk=True)
        response = await call(runtime, host, ids, "/status", context={})
    assert response.payload == {"code": ReplyCode.SDK_UNAVAILABLE.value}


async def test_stop_runs_hooks_and_releases_resources_once(stage, runtimes):
    source = "FAIL_START = FAIL_STOP = False\n" + HOOKS
    runtime, host, ids = await started(stage, runtimes, source)
    response = await call(runtime, host, ids, "/status")
    assert response.payload == {"value": {"events": ["start"]}}
    events = next(iter(runtime._callbacks.values())).__globals__["EVENTS"]
    assert (await runtime(host.scope(Kind.STOP, {}))).payload == {"value": None}
    assert runtime._phase is Phase.STOPPED
    # The stop hook runs before setup resources are released.
    assert events == ["start", "stop", "released"]
    # A repeated STOP reports the same outcome without running the hooks again.
    assert (await runtime(host.scope(Kind.STOP, {}))).payload == {"value": None}
    assert events == ["start", "stop", "released"]
    assert (await call(runtime, host, ids, "/status")).payload == {"code": "callback_failed"}


async def test_failed_stop_hook_is_reported_on_every_stop(stage, runtimes):
    source = "FAIL_START = False\nFAIL_STOP = True\n" + HOOKS
    runtime, host, _ = await started(stage, runtimes, source)
    for _ in range(2):
        response = await runtime(host.scope(Kind.STOP, {}))
        assert response.payload == {"code": ReplyCode.STOP_FAILED.value}


async def test_failed_start_hook_reports_startup_failed(stage, runtimes):
    staged = stage("FAIL_START = True\nFAIL_STOP = False\n" + HOOKS)
    runtime = runtimes(staged.identity, stub_factory)
    host = FakeHost()
    await load(runtime, host, staged.candidate())
    response = await runtime(host.scope(Kind.START, {}))
    assert response.payload == {"code": ReplyCode.STARTUP_FAILED.value}
    assert runtime._phase is Phase.FAILED
    assert (await runtime(host.scope(Kind.START, {}))).payload == {
        "code": ReplyCode.INVALID_WORKER_STATE.value
    }
    # The stop hook still runs after an attempted start.
    assert (await runtime(host.scope(Kind.STOP, {}))).payload == {"value": None}


async def test_stop_before_load_succeeds_without_hooks(runtimes):
    runtime = runtimes(WorkerIdentity(1, "0", 1, "0" * 64, "0" * 64))
    host = FakeHost()
    assert (await runtime(host.scope(Kind.STOP, {}))).payload == {"value": None}
    assert (await runtime(host.scope(Kind.START, {}))).payload == {
        "code": ReplyCode.INVALID_WORKER_STATE.value
    }


async def test_stop_during_an_active_call_is_refused(stage, runtimes):
    source = """
import asyncio
GATE = {}

async def slow(call):
    GATE["entered"].set()
    await GATE["release"].wait()
    return {"done": True}

def setup(ctx):
    ctx.routes.add("GET", "/slow", slow)
"""
    runtime, host, ids = await started(stage, runtimes, source)
    gate = next(iter(runtime._callbacks.values())).__globals__["GATE"]
    gate.update(entered=asyncio.Event(), release=asyncio.Event())
    task = asyncio.create_task(call(runtime, host, ids, "/slow"))
    await gate["entered"].wait()
    assert (await runtime(host.scope(Kind.STOP, {}))).payload == {
        "code": ReplyCode.INVALID_WORKER_STATE.value
    }
    gate["release"].set()
    assert (await task).payload == {"value": {"done": True}}
    assert (await runtime(host.scope(Kind.STOP, {}))).payload == {"value": None}


async def test_cancelled_stop_hook_is_a_stop_failure_while_the_channel_lives(stage, runtimes):
    source = """
import asyncio

class Hooks:
    async def start(self):
        pass

    async def stop(self):
        raise asyncio.CancelledError()

async def status(call):
    return {}

def setup(ctx):
    ctx.routes.add("GET", "/status", status)
    return Hooks()
"""
    runtime, host, _ = await started(stage, runtimes, source)
    response = await runtime(host.scope(Kind.STOP, {}))
    assert response.payload == {"code": ReplyCode.STOP_FAILED.value}


async def test_cancelled_stop_propagates_once_the_channel_is_done(stage, runtimes):
    source = """
import asyncio

class Hooks:
    async def start(self):
        pass

    async def stop(self):
        raise asyncio.CancelledError()

async def status(call):
    return {}

def setup(ctx):
    ctx.routes.add("GET", "/status", status)
    return Hooks()
"""
    runtime, host, _ = await started(stage, runtimes, source)
    host.channel.done.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await runtime(host.scope(Kind.STOP, {}))
    assert runtime._phase is Phase.STOPPED


async def test_failing_setup_reports_setup_failed(stage, runtimes):
    staged = stage("def setup(ctx):\n    raise RuntimeError('synthetic')\n")
    runtime = runtimes(staged.identity, stub_factory)
    response, _ = await load(runtime, FakeHost(), staged.candidate())
    assert response.payload == {"code": ReplyCode.SETUP_FAILED.value}
    assert runtime._phase is Phase.FAILED


async def test_setup_registering_an_undeclared_extension_reports_setup_failed(stage, runtimes):
    source = """
async def job(call):
    return None

def setup(ctx):
    ctx.jobs.add("fixture-job", job, cron={"minute": "0"})
"""
    staged = stage(source)
    runtime = runtimes(staged.identity, stub_factory)
    response, _ = await load(runtime, FakeHost(), staged.candidate())
    assert response.payload == {"code": ReplyCode.SETUP_FAILED.value}


async def test_candidate_for_another_identity_is_invalidated(stage, runtimes):
    staged = stage(ROUTES)
    other = WorkerIdentity(1, version("healthos"), staged.record.generation + 1, "0" * 64, "0" * 64)
    runtime = runtimes(other, stub_factory)
    response, _ = await load(runtime, FakeHost(), staged.candidate())
    assert response.payload == {"code": ReplyCode.CANDIDATE_INVALIDATED.value}
    assert runtime._phase is Phase.FAILED
    # A failed load cannot be retried in the same worker.
    host = FakeHost()
    retry = await runtime(host.scope(Kind.LOAD, {"offset": 0, "length": 1}))
    assert retry.payload == {"code": ReplyCode.INVALID_WORKER_STATE.value}


async def test_candidate_with_a_missing_release_tree_is_invalidated(stage, runtimes, tmp_path):
    staged = stage(ROUTES)
    runtime = runtimes(staged.identity, stub_factory)
    response, _ = await load(runtime, FakeHost(), staged.candidate(root=tmp_path / "missing"))
    assert response.payload == {"code": ReplyCode.CANDIDATE_INVALIDATED.value}


async def test_registration_larger_than_one_chunk_is_served_in_order(stage, runtimes):
    routes = "\n".join(
        f'    ctx.routes.add("GET", "/item-{i:03d}-{"x" * 180}", status)' for i in range(400)
    )
    source = f"async def status(call):\n    return {{}}\n\ndef setup(ctx):\n{routes}\n"
    staged = stage(source)
    runtime = runtimes(staged.identity, stub_factory)
    host = FakeHost()
    response, descriptions = await load(runtime, host, staged.candidate())
    assert response.payload["length"] > MAX_CHUNK
    assert len(descriptions) == 400
    # The complete description was released after its last chunk.
    assert runtime._descriptions == b""
    again = await runtime(host.scope(Kind.LOAD, {"offset": response.payload["length"]}))
    assert again.payload == {"code": ReplyCode.INVALID_WORKER_STATE.value}
    assert (await runtime(host.scope(Kind.START, {}))).kind is Kind.OK


async def test_start_before_the_registration_was_read_completely_is_refused(stage, runtimes):
    routes = "\n".join(
        f'    ctx.routes.add("GET", "/item-{i:03d}-{"x" * 180}", status)' for i in range(400)
    )
    staged = stage(f"async def status(call):\n    return {{}}\n\ndef setup(ctx):\n{routes}\n")
    runtime = runtimes(staged.identity, stub_factory)
    host = FakeHost()
    host.transfers.open(data := staged.candidate())
    first = await runtime(host.scope(Kind.LOAD, {"offset": 0, "length": len(data)}))
    assert first.kind is Kind.REGISTERED
    assert (await runtime(host.scope(Kind.START, {}))).payload == {
        "code": ReplyCode.INVALID_WORKER_STATE.value
    }
    wrong = await runtime(host.scope(Kind.LOAD, {"offset": 1}))
    assert wrong.payload == {"code": ReplyCode.INVALID_WORKER_STATE.value}


@pytest.mark.parametrize(
    "payload",
    [
        {"offset": -1, "length": 10},
        {"offset": "0", "length": 10},
        {"offset": 1, "length": 10},
        {"offset": 0, "length": 0},
        {"offset": 0, "length": 5 * 1024 * 1024},
    ],
)
async def test_malformed_load_frames_are_protocol_errors(runtimes, payload):
    runtime = runtimes(WorkerIdentity(1, "0", 1, "0" * 64, "0" * 64))
    with pytest.raises(WireError):
        await runtime(FakeHost().scope(Kind.LOAD, payload))


async def test_continuation_before_registration_is_refused(runtimes):
    runtime = runtimes(WorkerIdentity(1, "0", 1, "0" * 64, "0" * 64))
    response = await runtime(FakeHost().scope(Kind.LOAD, {"offset": 0}))
    assert response.payload == {"code": ReplyCode.INVALID_WORKER_STATE.value}


async def test_undecodable_candidate_is_a_protocol_error_and_fails_the_worker(runtimes):
    runtime = runtimes(WorkerIdentity(1, "0", 1, "0" * 64, "0" * 64))
    with pytest.raises(WireError):
        await load(runtime, FakeHost(), b'{"root": 1}')
    assert runtime._phase is Phase.FAILED


async def test_frames_outside_the_host_request_set_are_refused(runtimes):
    runtime = runtimes(WorkerIdentity(1, "0", 1, "0" * 64, "0" * 64))
    response = await runtime(FakeHost().scope(Kind.NEXT, {"stream": 1, "offset": 0}))
    assert response.payload == {"code": ReplyCode.INVALID_WORKER_STATE.value}


async def test_reader_result_too_large_for_one_frame_fails_without_the_sdk(stage, runtimes):
    # Without the SDK transport a large reader result cannot be sent as a transfer.
    source = """
from app.core.plugin_sdk import ArchiveBounds, CandidateKey, DeviceCandidate, SourceSelection

async def general(call, *args):
    return []

async def devices(call, window):
    key = CandidateKey("sample", "fixture", "synthetic-id")
    return [DeviceCandidate(key, "Fixture device " + "x" * 1000)] * 200

async def bounds(call, window):
    return ArchiveBounds()

def policy(candidates):
    return SourceSelection(())

def merge(candidates):
    return []

def setup(ctx):
    label = {"tr": "Deneme", "en": "Fixture"}
    ctx.routes.add("GET", "/status", general)
    ctx.sources.add("fixture-source", pull=general, label=label)
    ctx.readers.add("fixture-reader", source_code="fixture.worker", label=label,
                    daily=general, heart_rate=general, workouts=general, archive_bounds=bounds,
                    devices=devices, availability=general, duplicate_policy=policy,
                    source_match=policy, merge_devices=merge)
"""
    staged = stage(source, extensions=("routes", "frontend", "sources"))
    runtime = runtimes(staged.identity, stub_factory)
    host = FakeHost()
    response, descriptions = await load(runtime, host, staged.candidate())
    assert response.kind is Kind.REGISTERED, response.payload
    assert (await runtime(host.scope(Kind.START, {}))).kind is Kind.OK
    (reader,) = [item for item in descriptions if item["interface"] == "readers"]
    window = {
        "start": "2099-01-01T00:00:00.000000Z",
        "stop": "2099-01-02T00:00:00.000000Z",
        "timezone": "UTC",
        "metrics": [],
        "sources": [],
    }
    for slot, expected in (
        ("archive_bounds", {"value": {"earliest": None, "latest": None}}),
        ("devices", {"code": ReplyCode.CALLBACK_FAILED.value}),
    ):
        scope = host.call_scope("readers", slot, [window], {}, callback=reader["callbacks"][slot])
        assert (await runtime(scope)).payload == expected


def development_record(staged):
    with contextlib.ExitStack() as stack:
        record, _, _ = checkout_tree(staged.path, version("healthos"), stack)
    return record


async def test_development_checkout_loads_from_the_project_tree(stage, runtimes):
    staged = stage(ROUTES)
    record = development_record(staged)
    identity = WorkerIdentity(
        1, version("healthos"), record.generation, record.archive_sha256, record.manifest_sha256
    )
    runtime = runtimes(identity, stub_factory)
    host = FakeHost()
    data = staged.candidate(
        root=staged.path,
        record=record,
        approved=ApprovedRelease.from_record(record),
        development=True,
    )
    response, descriptions = await load(runtime, host, data)
    assert response.kind is Kind.REGISTERED
    assert (await runtime(host.scope(Kind.START, {}))).kind is Kind.OK
    reply = await call(runtime, host, callbacks(descriptions), "/status")
    assert reply.payload == {"value": {"state": "fixture"}}


async def test_development_checkout_changed_after_approval_is_invalidated(stage, runtimes):
    staged = stage(ROUTES)
    record = development_record(staged)
    approved = replace(record, manifest={**record.manifest, "version": "0.1.1"})
    identity = WorkerIdentity(
        1, version("healthos"), record.generation, record.archive_sha256, record.manifest_sha256
    )
    runtime = runtimes(identity, stub_factory)
    data = staged.candidate(
        root=staged.path,
        record=approved,
        approved=ApprovedRelease.from_record(approved),
        development=True,
    )
    response, _ = await load(runtime, FakeHost(), data)
    assert response.payload == {"code": ReplyCode.CANDIDATE_INVALIDATED.value}


async def test_declared_extension_left_unregistered_fails_when_sealed(stage, runtimes):
    staged = stage("def setup(ctx):\n    return None\n")
    runtime = runtimes(staged.identity, stub_factory)
    response, _ = await load(runtime, FakeHost(), staged.candidate())
    assert response.payload == {"code": ReplyCode.SETUP_FAILED.value}
    assert runtime._phase is Phase.FAILED


MEMORY = """
class Hooks:
    async def start(self):
        if WHERE == "start":
            raise MemoryError()

    async def stop(self):
        if WHERE == "stop":
            raise MemoryError()

async def status(call):
    return {}

def setup(ctx):
    if WHERE == "setup":
        raise MemoryError()
    ctx.routes.add("GET", "/status", status)
    return Hooks()
"""


@pytest.mark.parametrize("where", ["setup", "start", "stop"])
async def test_memory_errors_from_author_code_are_never_converted(stage, runtimes, where):
    staged = stage(f"WHERE = {where!r}\n" + MEMORY)
    runtime = runtimes(staged.identity, stub_factory)
    host = FakeHost()
    with pytest.raises(MemoryError):
        await load(runtime, host, staged.candidate())
        await runtime(host.scope(Kind.START, {}))
        await runtime(host.scope(Kind.STOP, {}))
