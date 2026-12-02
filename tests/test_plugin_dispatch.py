"""HTTP adapters over real P07, P09, P10 and P11 services with synthetic callbacks."""

import asyncio
import io
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from test_plugin_archive import PLUGIN, seed_plugins
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_imports import MEDIA, ZERO, host
from test_plugin_registry import LABEL, builder
from test_plugin_sending import SELECTION, URL, Transport, base_send, registry, seed, service
from test_plugin_state import storage as storage

import app.main as main
from app.api import plugin_dispatch, plugin_imports, plugin_webhooks
from app.api.plugin_api import PluginAPI
from app.api.plugin_dispatch import PluginExtensions
from app.core.config import Settings
from app.core.plugin_sdk import Download, ImportLimitExceeded, resolve_source_binding
from app.core.plugin_types import DEFAULT_BUDGETS
from app.services.operations.plugin_export import PluginExport
from app.services.operations.plugin_registry import PluginRegistry
from app.services.providers.plugin_imports import PluginImports
from app.services.providers.plugin_ingress import IngressHost
from app.services.synchronization.plugin_runtime import PluginRuntime


def application(extensions):
    app = FastAPI()
    app.state.plugin_api = SimpleNamespace(extensions=extensions)
    for router in (plugin_imports.router, plugin_webhooks.router, plugin_dispatch.router):
        app.include_router(router)
    return app


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


def context(plugin):
    return SimpleNamespace(
        plugin_id=plugin,
        settings={},
        work=None,
        secrets=None,
        download=Download,
        archive=SimpleNamespace(query=None, daily=None),
        jobs=None,
        db=None,
        metrics=None,
        http=None,
    )


async def test_private_routes_validate_parameters_control_effects_and_headers():
    manifest = builder(["routes"], plugin_id=PLUGIN)

    async def details(call):
        assert "authorization" not in call.headers and not hasattr(call, "jobs")
        assert not hasattr(call.archive, "append_records")
        return {"day": call.path["day"], "limit": call.query["limit"]}

    async def persist(call):
        assert hasattr(call, "jobs") and call.body
        return call.json

    async def receipt(call):
        return Download(b"abc", "text/csv", "safe.csv")

    async def invalid(call):
        return httpx.Response(302, headers={"location": "https://private.example"})

    async def failure(call):
        raise ValueError("private value")

    routes = manifest.context.routes
    routes.add(
        "GET",
        "/details/{day}",
        details,
        query_fields={"limit": {"type": "integer", "minimum": 1, "x-labels": LABEL}},
    )
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"limit": {"type": "integer", "x-labels": LABEL}},
    }
    routes.add("PATCH", "/edit", persist, input_schema=schema, max_body_bytes=20)
    routes.add("GET", "/file", receipt)
    routes.add("HEAD", "/file", receipt)
    routes.add("GET", "/invalid", invalid)
    routes.add("GET", "/failed", failure)
    routes.add("POST", "/assets/write", failure)
    reg = PluginRegistry()
    reg.publish(manifest.seal())
    runtime = PluginRuntime(reg.snapshot)
    app = application(PluginExtensions(runtime=runtime, context=context))
    root = f"/api/plugins/{PLUGIN}"
    async with client(app) as api:
        res = await api.get(
            root + "/details/2026-11-20?limit=2", headers={"Authorization": "secret"}
        )
        assert res.status_code == 200 and res.json() == {"day": "2026-11-20", "limit": "2"}
        assert res.headers["cache-control"] == "no-store"
        for query in ("limit=0", "limit=1&limit=2", "other=1"):
            assert (await api.get(root + "/details/a?" + query)).status_code == 400
        assert (await api.patch(root + "/edit", json={"limit": 3})).json() == {"limit": 3}
        assert (await api.patch(root + "/edit", json={"limit": "x"})).status_code == 400
        assert (await api.patch(root + "/edit", json={"limit": "x" * 30})).status_code == 413
        download = await api.get(root + "/file")
        assert (
            download.content == b"abc"
            and 'filename="safe.csv"' in download.headers["content-disposition"]
        )
        assert not (await api.head(root + "/file")).content
        assert (await api.get(root + "/invalid")).status_code == 502
        failed = await api.get(root + "/failed")
        assert failed.status_code == 500 and "private value" not in failed.text
        assert (await api.post(root + "/assets/write")).status_code == 404
        reg.withdraw(PLUGIN)
        assert (await api.get(root + "/file")).status_code == 404
    assert runtime.in_use == 0


async def test_namespaced_raw_import_progress_and_status(archive_sessions, capacity):
    seen = []

    async def ingest(call, chunks, operation):
        first = await anext(chunks)

        async def replay():
            yield first
            async for block in chunks:
                yield block

        def parse(blocks):
            tag = ET.fromstring(b"".join(blocks)).tag
            yield {"kind": "fixture", "key": tag, "body": {"tag": tag}}

        async def consume(records):
            assert [r["key"] for r in records] == ["HealthData"]

        count = await operation.parse(
            replay(), parse, consume, encoding="zip-xml" if first.startswith(b"PK") else "xml"
        )
        seen.append((call.filename, first, dict(call.headers), operation.id))
        return ZERO | {"records": count}

    async def status(_plugin):
        return {
            "installed": True,
            "active": True,
            "handler_enabled": True,
            "public_grant": False,
            "ingress_verified": False,
            "token_present": True,
            "imports": [],
            "private": "private-status-content",
        }

    setup = builder(["imports"], plugin_id=PLUGIN)
    types = ["text/xml", "application/xml", "application/zip", "application/octet-stream"]
    setup.context.imports.add(
        "file", ingest, media_types=types, max_upload_bytes=512, max_uncompressed_bytes=128
    )
    reg = PluginRegistry()
    reg.publish(setup.seal())
    runtime = PluginRuntime(reg.snapshot)
    imports = PluginImports(
        IngressHost(archive_sessions, capacity(), reg, runtime, lambda call: call)
    )
    app = application(
        PluginExtensions(
            imports=imports,
            receiver_status=status,
            sources=lambda owner: [resolve_source_binding(owner)],
        )
    )
    root = f"/api/plugins/{PLUGIN}"
    async with client(app) as api:
        compressed = io.BytesIO()
        with zipfile.ZipFile(compressed, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
            zipped.writestr("record.xml", b"<HealthData/>")
        for media in types:
            sample = (
                compressed.getvalue()
                if media in {"application/zip", "application/octet-stream"}
                else b"<HealthData/>"
            )
            response = await api.post(
                root + "/imports/file",
                headers={
                    "content-type": media,
                    "x-healthos-export-filename": "day%20one.xml",
                    "authorization": "private",
                },
                content=sample,
            )
            assert response.status_code == 200 and response.json() == ZERO | {"records": 1}
            filename, raw, headers, op = seen[-1]
            assert filename == "day one.xml" and raw == sample and "authorization" not in headers
            progress = await api.get(root + "/operations/" + op)
            assert (
                progress.json()["stage"] == "complete"
                and progress.json()["summary"] == response.json()
            )
            assert progress.headers["cache-control"] == "no-store"
        assert (await api.get("/api/plugins/example.other/operations/" + op)).status_code == 404
        assert (await api.post(root + "/imports/file", content=b"bad")).status_code == 415
        invalid = await api.post(
            root + "/imports/file",
            headers={"content-type": "text/xml", "x-healthos-export-filename": "bad%2Fname"},
            content=b"some",
        )
        assert invalid.status_code == 400 and len(seen) == 4
        active = await imports.acquire(PLUGIN, "file", 64, 128)
        status_response = await api.get(root + "/receiver-status")
        assert status_response.json()["current_import"]["operation_id"] == active.id
        assert "private-status-content" not in status_response.text
        await active.finish(result=ZERO)
        assert (
            status_response.json()["sources"][0]["provider"]
            == resolve_source_binding(PLUGIN).provider
        )
        assert app.openapi()["paths"].get("/webhooks/apple-health") is None


async def test_namespaced_import_parser_limit_returns_413_and_finishes_operation(
    sessions, capacity
):
    await seed_plugins(sessions, PLUGIN)
    operations = []

    def parse(blocks):
        if sum(map(len, blocks)) > 3:
            raise ImportLimitExceeded("synthetic parser diagnostic")
        return []

    async def ingest(call, incoming, operation):
        operations.append(operation.id)
        await operation.parse(incoming, parse, call.archive.append_records)
        return ZERO

    service = PluginImports(host(sessions, capacity(), importer=ingest))
    root = f"/api/plugins/{PLUGIN}"
    async with client(application(PluginExtensions(imports=service))) as api:
        response = await api.post(
            root + "/imports/file", headers={"content-type": MEDIA}, content=b"cube"
        )
        assert response.status_code == 413
        assert response.json() == {"detail": "ingress_failed"}
        failed = await api.get(root + "/operations/" + operations[0])
        assert failed.status_code == 200 and failed.json()["stage"] == "failed"
        retry = await api.post(
            root + "/imports/file", headers={"content-type": MEDIA}, content=b"box"
        )
        assert retry.status_code == 200 and retry.json() == ZERO


async def test_guarded_sender_and_streamed_export_use_real_services(storage):
    sessions, _ = storage
    await seed(sessions)

    async def exporter(ctx, selection):
        async def chunks():
            yield b"one"
            yield b"two"

        return Download(chunks(), "text/plain", "summary.txt")

    reg = registry(base_send, export=exporter)
    transport = Transport()
    sender = service(sessions, reg, transport)
    export = PluginExport(sender.runtime, lambda plugin, http: SimpleNamespace())
    app = application(PluginExtensions(sending=sender, exports=export))
    from test_plugin_sending import PLUGIN as send_owner

    root = f"/api/plugins/{send_owner}"
    async with client(app) as api:
        response = await api.post(root + "/exports/summary", json=SELECTION)
        assert response.status_code == 200 and response.content == b"onetwo"
        assert response.headers["cache-control"] == "no-store" and sender.runtime.in_use == 0
        send_url = root + "/send/summary"
        assert (await api.post(send_url, json=SELECTION)).status_code == 403
        await sender.enable(send_owner, "summary", endpoint=URL)
        for _ in range(2):
            answer = await api.post(
                send_url, json=SELECTION, headers={"idempotency-key": "local-operation"}
            )
            assert answer.json()["status"] == "delivered"
        assert len(transport.requests) == 1
        assert (
            await api.post(send_url, json=SELECTION | {"destination": "other"})
        ).status_code == 400


async def test_outer_guard_rejects_registered_content_length_before_consumption(monkeypatch):
    from test_plugin_api_guards import call

    reached = []

    async def route(ctx):
        reached.append(True)
        return {}

    setup = builder(["routes"], plugin_id=PLUGIN)
    setup.context.routes.add("PATCH", "/short", route, max_body_bytes=4)
    reg = PluginRegistry()
    reg.publish(setup.seal())
    token = "synthetic-local-private-request-test-value"
    monkeypatch.setattr(main, "get_settings", lambda: Settings(_env_file=None, app_ui_token=token))
    host = main.create_app(
        plugins=PluginAPI(
            extensions=PluginExtensions(runtime=PluginRuntime(reg.snapshot), context=context),
            budgets=replace(DEFAULT_BUDGETS, json_input_bytes=64),
        )
    )
    result, reads = await call(
        httpx.ASGITransport(app=host),
        "PATCH",
        path=f"/api/plugins/{PLUGIN}/short",
        headers=[
            ("authorization", "Bearer " + token),
            ("x-healthos-request", "1"),
            ("content-length", "5"),
        ],
        chunks=[b"12345"],
    )
    assert result.status_code == 413 and reads == [] and reached == []


async def test_generic_read_deadline_holds_until_stream_close_and_zero_uses_runtime_default():
    closed = []

    async def slow(call):
        await asyncio.Future()

    async def streaming(call):
        async def chunks():
            try:
                yield b"first"
                await asyncio.Future()
            finally:
                closed.append(True)

        return Download(chunks(), "text/plain", "example.txt")

    setup = builder(["routes"], plugin_id=PLUGIN)
    setup.context.routes.add("GET", "/slow", slow)
    setup.context.routes.add("GET", "/stream", streaming)
    reg = PluginRegistry()
    reg.publish(setup.seal())
    runtime = PluginRuntime(reg.snapshot)
    app = application(PluginExtensions(runtime=runtime, context=context))
    app.state.settings = SimpleNamespace(api_read_statement_timeout_seconds=0.02)
    async with client(app) as api:
        failed = await api.get(f"/api/plugins/{PLUGIN}/slow")
        assert failed.status_code == 504
        with pytest.raises(RuntimeError, match="^plugin_stream_interrupted$"):
            await api.get(f"/api/plugins/{PLUGIN}/stream")
    assert closed == [True] and runtime.in_use == 0
    app.state.settings = SimpleNamespace(api_read_statement_timeout_seconds=0)
    delayed = []

    async def wait_then_pass(call):
        await asyncio.sleep(0.03)
        delayed.append(True)
        return {}

    next_setup = builder(["routes"], plugin_id=PLUGIN)
    next_setup.context.routes.add("HEAD", "/fast", wait_then_pass)
    reg.withdraw(PLUGIN)
    reg.publish(next_setup.seal())
    async with client(app) as api:
        assert (await api.head(f"/api/plugins/{PLUGIN}/fast")).status_code == 200
    assert delayed == [True]
