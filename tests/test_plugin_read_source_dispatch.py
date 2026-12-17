"""Private production dispatch and worker-wire access to a single approved GET."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from support.plugin_inprocess_worker_peer import FakeHost
from support.plugin_read_source import BASE, ID, RELEASE, TOKEN, bound, prepare

from app.api.plugin_dispatch import PluginExtensions
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_manifest import read_manifest
from app.core.plugin_wire import Kind
from app.plugin_sdk_broker import SdkBroker
from app.plugin_sdk_remote import remote_call
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.synchronization.plugin_runtime import PluginRuntime
from tests.support.plugin_read_source import MANIFEST, OLD_MANIFEST
from tests.test_plugin_dispatch import application, client, context


async def configured_routes(sessions, tmp_path):
    service, network = await prepare(sessions, tmp_path)

    async def route(call):
        if not hasattr(call, "read_source_url"):
            return {"eligible": False}
        result = await call.http.request("GET", call.read_source_url + "?fixture=visible")
        return {"eligible": True, "marker": result.body.decode()}

    registry = PluginRegistry()
    for owner in (ID, "example.other"):
        document = read_manifest(MANIFEST.replace(ID.encode(), owner.encode()))
        builder = RegistrationBuilder(document, settings={}, resources=SimpleNamespace(), work=None)
        for method in ("GET", "HEAD", "POST"):
            builder.context.routes.add(method, "/sample", route)
        registry.publish(replace(builder.seal(), archive_sha256=RELEASE))
    runtime = PluginRuntime(registry.snapshot)
    admission = []

    async def bind(owner, end):
        admission.append(owner.plugin_id)
        return await service.bind(
            owner.plugin_id, RELEASE, 0, end, runtime.work_guard(owner.plugin_id)
        )

    return (
        application(PluginExtensions(runtime=runtime, context=context, read_source=bind)),
        network,
        admission,
    )


async def test_route_get_has_single_bound_client(sessions, tmp_path):
    app, network, grants = await configured_routes(sessions, tmp_path)
    async with client(app) as api:
        result = await api.get(f"/api/plugins/{ID}/sample")
    assert result.json() == {"eligible": True, "marker": "synthetic-result"}
    assert grants == [ID] and len(network.requests) == 1
    assert network.requests[0].target == "/intervals?fixture=visible"


async def test_api_1_route_under_read_source_still_registers_and_dispatches():
    async def status(call):
        return {"enabled": True}

    builder = RegistrationBuilder(
        read_manifest(OLD_MANIFEST), settings={}, resources=SimpleNamespace(), work=None
    )
    builder.context.routes.add("GET", "/read-source/status", status)
    registry = PluginRegistry()
    registry.publish(builder.seal())
    runtime = PluginRuntime(registry.snapshot)
    app = application(PluginExtensions(runtime=runtime, context=context))
    async with client(app) as api:
        result = await api.get(f"/api/plugins/{ID}/read-source/status")
    assert result.status_code == 200 and result.json() == {"enabled": True}


async def test_head_post_job_metric_sender_and_other_owner_isolation(sessions, tmp_path):
    app, network, grants = await configured_routes(sessions, tmp_path)
    async with client(app) as api:
        assert (await api.head(f"/api/plugins/{ID}/sample")).content == b""
        assert (await api.post(f"/api/plugins/{ID}/sample")).json() == {"eligible": False}
        assert (await api.get("/api/plugins/example.other/sample")).json() == {"eligible": False}
    assert grants == ["example.other"] and not network.requests


async def test_worker_cannot_override_method_or_headers(sessions, tmp_path):
    service, network = await prepare(sessions, tmp_path)
    http = await bound(service)
    call = SimpleNamespace(plugin_id=ID, http=http, read_source_url=BASE)
    broker = SdkBroker(call, deadline=http.deadline)
    peer = FakeHost()
    worker = peer.call_scope("routes", "read", None, broker.context()).frame
    assert TOKEN not in repr(worker) and worker.payload["context"]["read_source_url"] == BASE

    class Bridge:
        async def request(self, op, **args):
            payload = {**args}
            from app.core.plugin_sdk_protocol import request_out, result_in

            encoded = request_out(op, payload)
            scope = peer.scope(Kind.SDK, {"op": op.value, "args": encoded})
            scope.frame = replace(scope.frame, parent=worker.id)
            reply = await broker._handle_sdk(scope)
            if reply.kind is Kind.ERR:
                raise PluginHttpError(reply.payload["code"])
            return result_in(op, reply.payload["value"], args)

    async with broker.scope():
        proxy = remote_call(None, broker.context(), transport=Bridge())
        assert proxy.read_source_url == BASE
        assert (await proxy.http.request("GET", BASE)).body == b"synthetic-result"
        for method, options in [
            ("POST", {}),
            ("GET", {"headers": {"Cookie": "sample=other"}}),
            ("GET", {"body": b"x"}),
            ("GET", {"idempotency_key": "synthetic"}),
        ]:
            with pytest.raises(PluginHttpError):
                await proxy.http.request(method, BASE, **options)
        assert not broker.may_have_committed
    assert len(network.requests) == 1 and TOKEN not in repr(broker.context())
