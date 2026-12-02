"""Load candidate encoding, the chunked LOAD exchange and the worker plugin handle.

The LOAD exchange runs over an in-process channel pair: the host side is
``_registered`` and the worker side is ``pull_candidate``, as in a real worker.
"""

import asyncio
import json
import socket
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from app.core.plugin_types import DEFAULT_BUDGETS, LegacySourceBinding
from app.core.plugin_wire import Frame, Kind, ReplyCode, WorkerCode
from app.core.plugin_wire_values import MAX_CHUNK, WireError, encode_bytes
from app.services.operations import plugin_worker_loader as loader
from app.services.operations.plugin_loader import PluginLoadError, RecordedPlugin
from app.services.operations.plugin_process import WorkerIdentity
from app.services.operations.plugin_process_watch import (
    Channel,
    ChannelClosed,
    Response,
    WorkerUnavailable,
)
from app.services.operations.plugin_registry import CallbackAddress

EPOCH = "f" * 32
WAIT = 2.0
RECORD = RecordedPlugin(
    "synthetic-plugin",
    "1.2.3",
    "a" * 64,
    "b" * 64,
    {"id": "synthetic-plugin", "version": "1.2.3"},
    5,
)
IDENTITY = WorkerIdentity(1, "synthetic-build", 5, "a" * 64, "b" * 64)


def _candidate(**changes):
    candidate = loader.LoadCandidate(
        Path("/srv/synthetic/code"),
        1234,
        RECORD,
        loader.ApprovedRelease.from_record(RECORD),
        {"unit": "metric"},
        DEFAULT_BUDGETS,
        {"steps": LegacySourceBinding("synthetic-plugin", "synthetic", "s-", "SYN")},
        False,
    )
    return replace(candidate, **changes)


def _deadline(seconds=5.0):
    return asyncio.get_running_loop().time() + seconds


def _document(**changes):
    document = json.loads(_candidate().encode())
    document.update(changes)
    return document


# Encoding and validation of the candidate document.


def test_candidate_round_trips_without_the_receiver_owner():
    candidate = _candidate()
    data = candidate.encode()
    assert "receiver_owner" not in json.loads(data)["record"]
    assert loader.LoadCandidate.decode(loader.read_metadata(data)) == candidate


@pytest.mark.parametrize(
    "document",
    [
        [],
        {"root": "/srv"},
        _document(root=7),
        _document(development=1),
        _document(helper_uid=True),
        _document(helper_uid=-1),
        _document(settings=[]),
        _document(record={**_document()["record"], "receiver_owner": "other"}),
        _document(record={**_document()["record"], "manifest": "inline"}),
        _document(bindings={"steps": "SYN"}),
    ],
    ids=[
        "not-object",
        "fields",
        "root",
        "development",
        "uid-bool",
        "uid-negative",
        "settings",
        "receiver-owner",
        "manifest",
        "binding",
    ],
)
def test_candidate_documents_with_the_wrong_shape_are_protocol_errors(document):
    with pytest.raises(WireError):
        loader.LoadCandidate.decode(document)


@pytest.mark.parametrize(
    "data",
    [b"", b"{", b'{"a":1,"a":2}', b'{"a":NaN}', b"\xff", b"[" * 2_000 + b"]" * 2_000],
    ids=["empty", "truncated", "duplicate", "nan", "utf8", "deep"],
)
def test_metadata_that_is_not_bounded_json_is_a_protocol_error(data):
    with pytest.raises(WireError):
        loader.read_metadata(data)


def test_candidate_check_requires_the_identity_of_the_approved_release():
    _candidate().check(IDENTITY)
    with pytest.raises(PluginLoadError, match="candidate_invalidated"):
        _candidate(approved=replace(_candidate().approved, generation=6)).check(IDENTITY)
    with pytest.raises(PluginLoadError, match="candidate_invalidated"):
        _candidate().check(replace(IDENTITY, archive_digest="c" * 64))


def test_registration_chunks_carry_length_offset_and_bytes():
    data = bytes(range(256)) * (MAX_CHUNK // 128)
    first = loader.registration_chunk(data, 0)
    second = loader.registration_chunk(data, MAX_CHUNK)
    assert (first["length"], first["offset"], first["raw_len"]) == (len(data), 0, MAX_CHUNK)
    assert (second["offset"], second["raw_len"]) == (MAX_CHUNK, len(data) - MAX_CHUNK)


def test_reply_errors_become_load_errors_with_their_code():
    loader._raise_reply(Frame(Kind.REGISTERED, 1, None, EPOCH, {}))
    with pytest.raises(PluginLoadError, match="^setup_failed$"):
        loader._raise_reply(Frame(Kind.ERR, 1, None, EPOCH, {"code": "setup_failed"}))


@pytest.mark.parametrize(
    ("payload", "size"),
    [
        ({"offset": 1, "length": 4, **encode_bytes(b"abcd")}, 4),
        ({"offset": 0, "length": 5, **encode_bytes(b"abcd")}, 4),
        ({"offset": 0, "length": 8, **encode_bytes(b"abcd")}, 8),
    ],
    ids=["offset", "length", "short"],
)
def test_registration_chunks_out_of_order_or_short_are_refused(payload, size):
    with pytest.raises(WireError):
        loader._take_chunk(Frame(Kind.REGISTERED, 1, None, EPOCH, payload), bytearray(), size)


# The LOAD exchange over a channel pair.


@pytest.fixture
async def channels():
    host_sock, worker_sock = socket.socketpair()
    host_sock.setblocking(False)
    worker_sock.setblocking(False)
    host = Channel(host_sock, EPOCH, host=True)
    worker = Channel(worker_sock, EPOCH, host=False)
    roots = []

    def serve(handler):
        roots.append(asyncio.create_task(worker.serve_roots(handler)))

    yield host, worker, serve
    for task in roots:
        task.cancel()
    await asyncio.gather(*roots, return_exceptions=True)
    await host.close()
    await worker.close()


def _registering_worker(descriptions, pulled, *, reply=None):
    async def handler(scope):
        payload = scope.frame.payload
        if "length" in payload:
            pulled.append(await loader.pull_candidate(scope, payload["length"]))
            if reply is not None:
                return reply
        return Response(Kind.REGISTERED, loader.registration_chunk(descriptions, payload["offset"]))

    return handler


async def test_large_candidate_and_descriptions_cross_in_chunks(channels):
    host, _worker, serve = channels
    candidate = _candidate(settings={"notes": ["x" * 200] * 400})
    assert len(candidate.encode()) > MAX_CHUNK
    descriptions = json.dumps({"routes": ["r" * 50] * 3_000}).encode()
    assert len(descriptions) > 2 * MAX_CHUNK
    pulled = []
    serve(_registering_worker(descriptions, pulled))
    result = await asyncio.wait_for(loader._registered(host, candidate.encode(), _deadline()), WAIT)
    assert result == json.loads(descriptions)
    assert pulled == [candidate]


async def test_worker_error_reply_to_load_is_a_load_error(channels):
    host, _worker, serve = channels
    pulled = []
    serve(
        _registering_worker(
            b"{}", pulled, reply=Response(Kind.ERR, {"code": ReplyCode.SETUP_FAILED.value})
        )
    )
    with pytest.raises(PluginLoadError, match="^setup_failed$"):
        await asyncio.wait_for(loader._registered(host, _candidate().encode(), _deadline()), WAIT)
    assert pulled == [_candidate()]


async def test_registration_before_the_whole_candidate_was_read_is_refused(channels):
    host, _worker, serve = channels

    async def impatient(scope):
        return Response(Kind.REGISTERED, loader.registration_chunk(b"{}", 0))

    serve(impatient)
    with pytest.raises(WireError):
        await asyncio.wait_for(loader._registered(host, _candidate().encode(), _deadline()), WAIT)


async def test_registration_length_outside_the_metadata_bound_is_refused(channels):
    host, _worker, serve = channels

    async def oversized(scope):
        await loader.pull_candidate(scope, scope.frame.payload["length"])
        chunk = loader.registration_chunk(b"{}", 0)
        return Response(Kind.REGISTERED, {**chunk, "length": loader.MAX_METADATA + 1})

    serve(oversized)
    with pytest.raises(WireError):
        await asyncio.wait_for(loader._registered(host, _candidate().encode(), _deadline()), WAIT)


async def test_worker_pull_refuses_an_error_instead_of_data(channels):
    host, _worker, serve = channels
    outcome = asyncio.get_running_loop().create_future()

    async def puller(scope):
        try:
            await loader.pull_candidate(scope, scope.frame.payload["length"])
        except WireError as error:
            outcome.set_result(error)
        return Response(Kind.ERR, {"code": ReplyCode.CANDIDATE_INVALIDATED.value})

    async def refuse(scope):
        return Response(Kind.ERR, {"code": ReplyCode.INVALID_STREAM.value})

    serve(puller)
    reply = await asyncio.wait_for(
        host.request(Kind.LOAD, {"offset": 0, "length": 10}, deadline=_deadline(), handler=refuse),
        WAIT,
    )
    assert reply.payload == {"code": ReplyCode.CANDIDATE_INVALIDATED.value}
    assert isinstance(await asyncio.wait_for(outcome, WAIT), WireError)


async def test_worker_pull_refuses_a_chunk_of_the_wrong_size(channels):
    host, _worker, serve = channels
    outcome = asyncio.get_running_loop().create_future()

    async def puller(scope):
        try:
            await loader.pull_candidate(scope, scope.frame.payload["length"])
        except WireError as error:
            outcome.set_result(error)
        return Response(Kind.ERR, {"code": ReplyCode.CANDIDATE_INVALIDATED.value})

    async def short(scope):
        return Response(Kind.DATA, {"offset": 0, **encode_bytes(b"abc")})

    serve(puller)
    reply = await asyncio.wait_for(
        host.request(Kind.LOAD, {"offset": 0, "length": 10}, deadline=_deadline(), handler=short),
        WAIT,
    )
    assert reply.payload == {"code": ReplyCode.CANDIDATE_INVALIDATED.value}
    assert isinstance(await asyncio.wait_for(outcome, WAIT), WireError)


async def test_host_refuses_a_pull_at_an_unexpected_offset(channels):
    host, _worker, serve = channels

    async def skipping(scope):
        await scope.request(
            Kind.NEXT, {"stream": loader.LOAD_STREAM, "offset": 5}, deadline=_deadline()
        )
        return Response(Kind.ERR, {"code": ReplyCode.CANDIDATE_INVALIDATED.value})

    serve(skipping)
    with pytest.raises(ChannelClosed):
        await asyncio.wait_for(loader._registered(host, _candidate().encode(), _deadline()), WAIT)
    assert host.done.result() == WorkerCode.PROTOCOL


# The worker plugin handle, with a stand-in process and asset lease.


@dataclass(frozen=True)
class Registrations:
    dispatch: object = None
    archive_sha256: str = ""


class Assets:
    def __init__(self):
        self.record = RECORD
        self.registrations = Registrations()
        self.strings = {"en": {"title": "Synthetic"}}
        self.closed = 0
        self.reads = []

    def close(self):
        self.closed += 1

    async def read_asset(self, name):
        self.reads.append(name)
        return b"asset"


class Process:
    def __init__(self):
        self.returncode = None
        self.available = True
        self.requests = []
        self.exited = asyncio.get_running_loop().create_future()

    async def wait_closed(self):
        return await asyncio.shield(self.exited)

    async def close(self, *, deadline=None):
        if not self.exited.done():
            self.exited.set_result(None)
        return None

    async def abort(self):
        self.returncode = -9
        if not self.exited.done():
            self.exited.set_result(WorkerCode.CRASHED)

    async def wait_unavailable(self):
        return None

    async def request(self, kind, payload, *, deadline, handler=None):
        self.requests.append((kind, payload))
        return Frame(Kind.OK, 3, None, EPOCH, {"value": None})


def _plugin():
    owner = object()
    process, assets = Process(), Assets()
    dispatches = []

    def factory(plugin, generation):
        dispatches.append(generation)
        return "dispatch"

    plugin = loader.WorkerPlugin(process, assets, owner, dispatch_factory=factory)
    return plugin, process, assets, owner, dispatches


async def test_worker_plugin_binds_dispatch_and_releases_assets_once_on_close():
    plugin, _process, assets, _owner, dispatches = _plugin()
    assert dispatches == [RECORD.generation]
    assert plugin.registrations == Registrations("dispatch", RECORD.archive_sha256)
    assert plugin.available
    await plugin.wait_unavailable()
    assert await plugin.close() is None
    assert await plugin.close() is None
    assert assets.closed == 1


async def test_worker_plugin_abort_waits_for_the_asset_release():
    plugin, process, assets, _owner, _dispatches = _plugin()
    await plugin.abort()
    assert process.returncode == -9
    assert assets.closed == 1
    assert await plugin.wait_closed() == WorkerCode.CRASHED


async def test_assets_are_unavailable_once_the_worker_exited():
    plugin, process, assets, _owner, _dispatches = _plugin()
    assert await plugin.read_asset("index.js") == b"asset"
    process.returncode = 0
    with pytest.raises(PluginLoadError, match="asset_unavailable"):
        await plugin.read_asset("index.js")
    assert assets.reads == ["index.js"]
    await plugin.close()


async def test_asset_read_racing_the_worker_exit_is_unavailable():
    plugin, process, assets, _owner, _dispatches = _plugin()

    async def exiting_read(name):
        process.returncode = 1
        return b"asset"

    assets.read_asset = exiting_read
    with pytest.raises(PluginLoadError, match="asset_unavailable"):
        await plugin.read_asset("index.js")
    await plugin.close()


async def test_callback_addresses_belong_to_their_owner_and_generation():
    plugin, process, _assets, owner, _dispatches = _plugin()
    address = CallbackAddress("readers", "merge_devices", 4, owner)
    policy = loader.callback_proxy(address)
    callback = loader.callback_proxy(replace(address, slot="callback", interface="routes"))
    assert isinstance(policy, loader.PolicyCallbackProxy)
    assert isinstance(callback, loader.AsyncCallbackProxy)
    assert plugin.address(policy, RECORD.generation) is address
    with pytest.raises(RuntimeError, match="async dispatcher"):
        policy()
    with pytest.raises(RuntimeError, match="requires a dispatcher"):
        await callback()
    foreign = loader.callback_proxy(replace(address, owner=object()))
    for proxy, generation in ((foreign, RECORD.generation), (policy, 6), (object(), 5)):
        with pytest.raises(PluginLoadError, match=ReplyCode.INVALID_CALLBACK_OWNER.value):
            plugin.address(proxy, generation)
    with pytest.raises(PluginLoadError, match=ReplyCode.INVALID_CALLBACK_OWNER.value):
        await plugin.call(replace(address, owner=object()), [], None, deadline=_deadline())
    assert process.requests == []
    await plugin.call(address, [1], {"day": "2097-01-01"}, deadline=_deadline())
    assert process.requests == [
        (
            Kind.CALL,
            {
                "interface": "readers",
                "slot": "merge_devices",
                "callback": 4,
                "args": [1],
                "context": {"day": "2097-01-01"},
                "remaining_ms": 1,
            },
        )
    ]
    await plugin.close()


# Asset verification against the startup deadline.


class SlowLoader(loader.WorkerLoader):
    def __init__(self, delay):
        super().__init__(
            Path("/srv/synthetic/code"), 1234, "synthetic-build", dispatch_factory=None
        )
        self.delay = delay
        self.released = asyncio.Event()

    async def _verify_assets(self, record):
        await asyncio.sleep(self.delay)
        stack = ExitStack()
        stack.callback(self.released.set)
        return loader._VerifiedAssets(stack, 7, {}, {})


async def test_verified_assets_arrive_before_the_deadline():
    verified = await SlowLoader(0)._verify_before(RECORD, _deadline())
    assert verified.tree == 7
    verified.lease.close()


async def test_expired_deadline_refuses_verification_up_front():
    slow = SlowLoader(0)
    with pytest.raises(WorkerUnavailable) as refused:
        await slow._verify_before(RECORD, asyncio.get_running_loop().time())
    assert refused.value.args == (WorkerCode.TIMEOUT,)


async def test_late_verification_times_out_and_releases_its_lease():
    slow = SlowLoader(0.05)
    with pytest.raises(WorkerUnavailable) as refused:
        await slow._verify_before(RECORD, _deadline(0.01))
    assert refused.value.args == (WorkerCode.TIMEOUT,)
    await asyncio.wait_for(slow.released.wait(), WAIT)


async def test_cancelled_verification_releases_its_late_lease():
    slow = SlowLoader(0.05)
    waiting = asyncio.create_task(slow._verify_before(RECORD, _deadline()))
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await asyncio.wait_for(slow.released.wait(), WAIT)
