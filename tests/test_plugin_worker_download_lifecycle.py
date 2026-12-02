"""Compare worker download lifetime and failures with the local attachment owner."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from types import SimpleNamespace

import pytest
from support.plugin_dispatch_project import project
from test_plugin_dispatch_process import callback, context, dispatcher, in_process
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.api.plugin_extension_http import ScopedResponse, attachment
from app.core.plugin_byte_stream import ByteReader
from app.core.plugin_wire import Frame, Kind
from app.core.plugin_wire_values import MAX_CHUNK, WireError, encode_bytes
from app.services.operations.plugin_export import (
    DEFAULT_EXPORT_LIMITS,
    ExportError,
    ExportLimits,
    open_attachment,
)
from app.services.operations.plugin_process_watch import Channel

SOURCE = """
import asyncio
from contextvars import Context

from app.core.plugin_sdk import Download

closed = 0
children_closed = 0

class ProducerFailure(Exception):
    pass

class Body:
    def __init__(self, mode):
        self.mode = mode
        self.read = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.mode == "read_error":
            raise ProducerFailure("fictional producer failure")
        if self.read:
            raise StopAsyncIteration
        self.read = True
        return b"" if self.mode == "empty_chunk" else b"sample"

    async def aclose(self):
        global closed
        closed += 1
        if self.mode == "close_error":
            raise ProducerFailure("fictional close failure")

class ClosingBody(Body):
    def __init__(self, call):
        super().__init__("normal")
        self.call = call

    async def aclose(self):
        try:
            await self.call.secrets.read("closing")
        finally:
            await super().aclose()

async def exported(call, selected):
    mode = selected["mode"]
    if mode == "ready":
        return Download(b"p" * 131073, "text/plain", "sample.txt")
    if mode == "ready_empty":
        return Download(b"", "text/plain", "sample.txt")
    if mode == "missing":
        return None
    if mode == "execution":
        raise ProducerFailure()
    if mode == "gated_close":
        return Download(ClosingBody(call), "text/plain", "sample.txt")
    if mode.startswith("boundary/"):
        from app import plugin_worker_calls
        _, maximum, size = mode.split("/")
        if call.settings.get("bounded_wire"):
            plugin_worker_calls.DOWNLOAD_LIMIT = int(maximum)
        return Download(b"t" * int(size), "text/plain", "sample.txt")
    if mode == "helper":
        demand = asyncio.Event()
        async def helper():
            await demand.wait()
            return await call.secrets.read("fixture")
        task = asyncio.create_task(helper())
        async def generate():
            demand.set()
            yield (await task).encode()
        return Download(generate(), "text/plain", "sample.txt")
    return Download(Body(mode), None if mode == "bad_meta" else "text/plain", "sample.txt")

async def route(call):
    global children_closed
    if call.settings.get("child"):
        started = asyncio.Event()
        async def child():
            global children_closed
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                children_closed += 1
        asyncio.create_task(child(), context=Context())
        await started.wait()
    return {"closed": closed, "children": children_closed}

def setup(ctx):
    ctx.exporters.add("sample", exported)
    ctx.routes.add("GET", "/status", route)
"""


@pytest.fixture
async def download_paths(tmp_path, worker):
    await worker.load(project(tmp_path, SOURCE, extensions=("routes", "frontend", "exporters")))
    dispatch = dispatcher(worker)
    local = in_process(worker, SOURCE)
    remote = worker.loaded.registrations

    async def read(name):
        assert name == "fixture"
        return "sample"

    call = context(secrets=SimpleNamespace(read=read), download=object)

    async def worker_status(**settings):
        async with dispatch.route(
            callback(remote, "routes"), context(settings=settings), deadline=deadline()
        ) as value:
            return value

    def worker_export(mode, *, source=read):
        return dispatch.export(
            callback(remote, "exporters"),
            context(
                secrets=SimpleNamespace(read=source),
                download=object,
                settings={"bounded_wire": True},
            ),
            {"mode": mode},
            deadline=deadline(),
        )

    async def local_export(mode):
        try:
            result = await callback(local, "exporters")(call, {"mode": mode})
        except Exception:
            raise ExportError("export_failed") from None
        if result is None:
            raise ExportError("invalid_download")
        return result

    async def local_status(**settings):
        return await callback(local, "routes")(context(settings=settings))

    return worker_export, local_export, worker_status, local_status


async def body_bytes(result):
    async with open_attachment(result, DEFAULT_EXPORT_LIMITS, lambda: True) as attachment:
        return b"".join([part async for part in attachment.body])


async def test_b03_download_helper_sdk_request_uses_call_owner(download_paths):
    remote, local, *_ = download_paths
    expected = await body_bytes(await local("helper"))
    async with remote("helper") as result:
        assert await body_bytes(result) == expected == b"sample"


@pytest.mark.parametrize(
    ("mode", "code", "closed"),
    [
        ("read_error", "export_failed", 1),
        ("close_error", "export_failed", 1),
        ("bad_meta", "invalid_download", 1),
        ("missing", "invalid_download", 0),
        ("execution", "export_failed", 0),
        ("empty_chunk", "invalid_download", 1),
    ],
)
async def test_download_errors_match_local_and_preserve_worker(download_paths, mode, code, closed):
    remote, local, worker_status, local_status = download_paths
    with pytest.raises(ExportError, match=f"^{code}$"):
        await body_bytes(await local(mode))
    with pytest.raises(ExportError, match=f"^{code}$"):
        async with remote(mode) as result:
            await body_bytes(result)
    assert await worker_status() == await local_status() == {"closed": closed, "children": 0}


@pytest.mark.parametrize("size", [0, 131073])
async def test_b09_ready_download_needs_demand_and_b18_open_carries_length(
    download_paths, monkeypatch, size
):
    remote, local, *_ = download_paths
    reads = []
    original = ByteReader.__anext__

    async def read(self):
        reads.append(self.offset)
        return await original(self)

    monkeypatch.setattr(ByteReader, "__anext__", read)
    mode = "ready" if size else "ready_empty"
    expected = await local(mode)
    async with remote(mode) as head:
        assert (head.filename, head.media_type) == (expected.filename, expected.media_type)
        assert reads == []
        assert head.body.length == size
    assert reads == []
    async with remote(mode) as result:
        assert not reads
        assert await body_bytes(result) == expected.body
    assert reads[0] == 0 and reads[-1] == size


async def test_b08_clean_context_does_not_detach_the_child(download_paths):
    _, _, status, _ = download_paths
    await status(child=True)
    assert await status() == {"closed": 0, "children": 1}


async def test_live_and_finite_sources_share_the_same_budget():
    from app.core.plugin_byte_stream import DOWNLOAD_LIMIT
    from app.core.plugin_sdk_protocol import SdkError
    from app.core.plugin_sdk_schema import Op
    from app.plugin_sdk_remote_transport import Remote

    scope = SimpleNamespace(deadline=deadline())
    remote = Remote(scope)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def request(op, **args):
        entered.set()
        await finish.wait()

    remote.request = request

    async def chunks():
        yield b"sample"

    work = asyncio.create_task(remote.send_bytes(Op.EXPORT, chunks(), DOWNLOAD_LIMIT))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        streams = []
        for _ in range(3):
            remote._publish(b"sample", streams)
        with pytest.raises(SdkError, match="sdk_payload_budget"):
            remote._publish(b"sample", streams)
    finally:
        finish.set()
        await work
    remote._publish(b"sample", streams)
    remote.streams.close()
    assert remote.budget.open_count == 0


async def test_close_ack_waits_for_closer_after_the_last_data(download_paths, monkeypatch):
    remote, _, status, _ = download_paths
    started, release = asyncio.Event(), asyncio.Event()
    trace = []
    receive = Channel._receive_terminal

    def record(self, frame):
        pending = self._pending.get(frame.id)
        if self._host and pending and pending.frame.kind in (Kind.NEXT, Kind.CLOSE):
            trace.append((pending.frame.kind, frame.kind))
        receive(self, frame)

    monkeypatch.setattr(Channel, "_receive_terminal", record)

    async def closer(name):
        assert name == "closing"
        started.set()
        await release.wait()

    async with remote("gated_close", source=closer) as result:
        assert await anext(result.body) == b"sample"
        closing = asyncio.create_task(result.body.aclose())
        try:
            await asyncio.wait_for(started.wait(), 5)
            assert not closing.done()
            assert trace == [(Kind.NEXT, Kind.DATA)]
            assert (await status())["closed"] == 0
        finally:
            release.set()
            await closing
        assert trace == [(Kind.NEXT, Kind.DATA), (Kind.CLOSE, Kind.OK)]
        assert (await status())["closed"] == 1


async def test_cancel_while_close_waits_keeps_the_worker_reusable(download_paths):
    remote, _, status, _ = download_paths
    started, settled = asyncio.Event(), asyncio.Event()

    async def closer(name):
        try:
            assert name == "closing"
            started.set()
            await asyncio.Event().wait()
        finally:
            settled.set()

    async def consume():
        async with remote("gated_close", source=closer) as result:
            assert await anext(result.body) == b"sample"

    task = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert settled.is_set()
    assert (await status())["closed"] == 1


@pytest.mark.parametrize("delta", [-1, 0, 1])
async def test_download_boundary_and_digest(download_paths, monkeypatch, delta):
    remote, local, *_ = download_paths
    maximum = 2 * MAX_CHUNK
    size = maximum + delta
    monkeypatch.setattr("app.plugin_dispatch_streams.DOWNLOAD_LIMIT", maximum)
    mode = f"boundary/{maximum}/{size}"

    async def digest(item):
        async with open_attachment(item, ExportLimits(total_bytes=maximum), lambda: True) as body:
            return sha256(b"".join([chunk async for chunk in body.body])).hexdigest()

    if delta == 1:
        with pytest.raises(ExportError, match="^export_limit$"):
            await digest(await local(mode))
        with pytest.raises(ExportError, match="^export_limit$"):
            async with remote(mode) as result:
                await digest(result)
    else:
        async with remote(mode) as result:
            assert await digest(result) == await digest(await local(mode))


@pytest.mark.parametrize("head", [True, False])
async def test_asgi_head_and_disconnect_after_headers_have_matching_lifetime(download_paths, head):
    remote, local, worker_status, local_status = download_paths

    @asynccontextmanager
    async def local_dispatch():
        yield await local("normal")

    async def serve(dispatch):
        @asynccontextmanager
        async def response():
            async with (
                dispatch as result,
                open_attachment(result, DEFAULT_EXPORT_LIMITS, lambda: True) as item,
            ):
                yield attachment(item, head=head)

        sent = []

        async def send(message):
            sent.append(message)
            if not head and message["type"] == "http.response.body":
                raise OSError("fictional client left")

        async def receive():
            return {"type": "http.disconnect"}

        scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
        if head:
            await ScopedResponse(response)(scope, receive, send)
        else:
            with pytest.raises(RuntimeError, match="^plugin_stream_interrupted$"):
                await ScopedResponse(response)(scope, receive, send)
        return sent

    assert await serve(remote("normal")) == await serve(local_dispatch())
    assert await worker_status() == await local_status() == {"closed": 1, "children": 0}


@pytest.mark.parametrize("actual", [1, 3])
async def test_declared_length_checks_data_and_end(actual):
    async def pull(kind, payload):
        fields = (
            {"offset": 0, **encode_bytes(b"z" * actual)}
            if not payload["offset"]
            else {"total": actual}
        )
        return Frame(Kind.END if payload["offset"] else Kind.DATA, 1, 2, "0" * 32, fields)

    descriptor = {"stream": 1, "encoding": "bytes", "limit": 3, "length": 2}
    with pytest.raises(WireError):
        ByteReader(descriptor | {"length": 4}, 4, pull)
    reader = ByteReader(descriptor, 4, pull)
    if actual == 1:
        assert await anext(reader) == b"z"
    with pytest.raises(WireError):
        await anext(reader)
