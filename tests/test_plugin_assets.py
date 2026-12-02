"""Exercise digest-scoped assets against a promoted immutable release and real loader."""

import asyncio
import hashlib
import os
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Response
from support.plugin_lifecycle_worker import worker_loader
from test_plugin_state import storage as storage

from app.api.plugin_assets import PluginAssets, PluginWorkerGuard, router
from app.cli.plugin_author_template import project_files
from app.core.plugin_code import tree_inventory
from app.core.plugin_manifest import read_manifest
from app.core.plugin_types import ActivationLease
from app.core.security_headers import SecurityHeadersMiddleware, app_policy
from app.models.plugins import InstalledPlugin, PluginVersion
from app.services.operations import plugin_loader
from app.services.operations.plugin_lifecycle import PluginLifecycle
from app.services.operations.plugin_loader import RecordedPlugin
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_worker_ownership import WorkerFailureMarkers
from app.services.synchronization.plugin_runtime import PluginRuntime
from scripts.plugin_migration_worker import publish, unseal_directories

OWNER = "example.daily"
BASE = "http://localhost:8123"
FILES = {
    "frontend/skin.css": b".score { color: green; }",
    "frontend/images/icon.png": b"synthetic PNG",
    "frontend/images/icon.webp": b"synthetic WebP",
    "frontend/font.woff2": b"synthetic font",
    "frontend/chunk.js": b"export const score = 2;",
    "frontend/unlisted.js": b"unlisted",
    "frontend/page.html": b"html",
    "frontend/icon.svg": b"svg",
    "frontend/main.js.map": b"map",
}


def app_with_assets(assets):
    app = FastAPI()
    app.state.plugin_api = SimpleNamespace(assets=assets)
    app.include_router(router)
    app.add_middleware(PluginWorkerGuard)
    app.add_middleware(SecurityHeadersMiddleware)
    return app


@pytest.fixture
async def serving(tmp_path, storage):
    source, root = tmp_path / "source", tmp_path / "code"
    root.mkdir()
    files = project_files(OWNER, "https://github.com/example/healthos-daily")
    files["healthos-plugin.toml"] = (
        files["healthos-plugin.toml"]
        .replace("styles = []", 'styles = ["frontend/skin.css"]')
        .replace(
            "assets = []",
            'assets = ["frontend/images/icon.png", "frontend/images/icon.webp",'
            ' "frontend/font.woff2", "frontend/chunk.js"]',
        )
    )
    for name, body in {**{k: v.encode() for k, v in files.items()}, **FILES}.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    raw = files["healthos-plugin.toml"].encode()
    digest = hashlib.sha256(b"synthetic published archive").hexdigest()
    publish(root, source, digest, tree_inventory(source, seal=True))
    record = RecordedPlugin(
        OWNER, "0.1.0", digest, hashlib.sha256(raw).hexdigest(), read_manifest(raw), 1
    )
    sessions, pointers = storage
    operation = str(uuid4())
    async with sessions.begin() as db:
        db.add(
            InstalledPlugin(
                id=OWNER,
                current_version=record.version,
                state="active",
                generation=1,
                enabled=True,
                registry_identity="fixture",
                operation_id=operation,
            )
        )
        await db.flush()
        db.add(
            PluginVersion(
                plugin_id=OWNER,
                version=record.version,
                repository=record.manifest["repository"],
                tag="v0.1.0",
                commit="a" * 40,
                archive_sha256=record.archive_sha256,
                manifest_sha256=record.manifest_sha256,
                manifest=record.manifest,
                migrations=[],
                publisher={},
                directory_generation=1,
                checker_version="1",
            )
        )
    registry = PluginRegistry()
    runtime = PluginRuntime(registry.snapshot)
    state = AsyncMock()
    state.sessions = sessions
    state.pointers = pointers
    state.worker_failure_markers = WorkerFailureMarkers(pointers.root)
    state.recover.return_value = None
    state.active_ids.return_value = (OWNER,)
    state.begin_boot.return_value = ActivationLease(operation, OWNER, 1, 1, 1)
    state.boot_release.return_value = record
    state.finish_ready.side_effect = lambda *args, publish: publish()
    configuration = AsyncMock()
    configuration.read.return_value = {"values": {}, "secrets_present": {}}
    lifecycle = PluginLifecycle(
        state=state,
        boot_generation=1,
        safe_mode=False,
        loader=worker_loader(root, os.geteuid(), "0.3.0"),
        registry=registry,
        configuration=configuration,
        builder=lambda rec, settings: RegistrationBuilder(
            rec.manifest, settings=settings, resources=None, work=runtime.work(OWNER)
        ),
        migrate=AsyncMock(),
        drain=runtime.drain,
        retire_code=AsyncMock(),
    )
    try:
        [result] = await lifecycle.boot()
        assert result.status == "active"
        app = app_with_assets(PluginAssets(runtime, lifecycle.active_plugin))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            yield SimpleNamespace(
                sessions=sessions,
                client=client,
                app=app,
                service=lifecycle,
                runtime=runtime,
                root=root / digest,
                base=f"/api/plugins/{OWNER}/assets/{digest}/",
                module=files["frontend/main.js"].encode(),
            )
    finally:
        lifecycle.safe_mode = False
        await lifecycle.shutdown()
        unseal_directories(root / digest)


async def test_slot_description_exposes_verified_active_release_only(serving):
    path = f"/api/plugins/{OWNER}/assets"
    response = await serving.client.get(path)
    assert response.status_code == 200
    release = response.json()
    assert release["archive_sha256"] == serving.root.name
    assert release["id"] == OWNER and release["version"] == "0.1.0" and release["generation"] == 1
    assert release["frontend"]["module"] == "frontend/main.js"
    assert release["strings"] == {
        "en": {"title": "Plugin status"},
        "tr": {"title": "Eklenti durumu"},
    }
    assert response.headers["cache-control"] == "no-store"
    async with serving.sessions.begin() as db:
        installed = await db.get(InstalledPlugin, OWNER)
        installed.enabled = False
    assert (await serving.client.get(path)).status_code == 404


async def test_declared_immutable_files_fixed_mime_and_get_head_metadata(serving):
    for name, mime in {
        "frontend/main.js": "text/javascript",
        "frontend/skin.css": "text/css",
        "frontend/images/icon.png": "image/png",
        "frontend/images/icon.webp": "image/webp",
        "frontend/font.woff2": "font/woff2",
        "frontend/chunk.js": "text/javascript",
    }.items():
        body = FILES.get(name, serving.module)
        url = serving.base + name
        get, head = await serving.client.get(url), await serving.client.head(url)
        assert get.status_code == head.status_code == 200
        assert get.content == body and head.content == b""
        for response in (get, head):
            assert response.headers["content-type"] == mime
            assert response.headers["content-length"] == str(len(body))
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["content-security-policy"] == app_policy("localhost:8123")
            assert response.headers["cache-control"] == "no-store"
            assert "service-worker-allowed" not in response.headers


async def test_disabled_inactive_wrong_digest_and_unlisted_paths_are_unavailable(serving):
    url = serving.base + "frontend/main.js"
    for name in (
        "frontend/page.html",
        "frontend/icon.svg",
        "frontend/main.js.map",
        "frontend/unlisted.js",
        "locales/tr.json",
        "LICENSE",
        "main.js",
    ):
        assert (await serving.client.get(serving.base + name)).status_code == 404
    for different in (
        url.replace(OWNER, "example.other"),
        url.replace(serving.root.name, "f" * 64),
        url.replace(serving.root.name, "bad"),
    ):
        assert (await serving.client.head(different)).status_code == 404
    serving.service.safe_mode = True
    assert (await serving.client.get(url)).status_code == 404
    serving.service.safe_mode = False
    serving.service.registry.withdraw(OWNER)
    assert (await serving.client.get(url)).status_code == 404
    serving.app.state.plugin_api = SimpleNamespace(assets=None)
    assert (await serving.client.get(url)).status_code == 404


async def test_durable_disable_and_release_change_close_an_old_process_asset_route(serving):
    url = serving.base + "frontend/main.js"
    async with serving.sessions.begin() as session:
        installed = await session.get(InstalledPlugin, OWNER)
        installed.enabled = False
    assert OWNER in serving.service.registry.snapshot()
    assert (await serving.client.get(url)).status_code == 404
    async with serving.sessions.begin() as session:
        installed = await session.get(InstalledPlugin, OWNER)
        installed.enabled = True
        installed.generation += 1
    assert (await serving.client.head(url)).status_code == 404


async def test_incomplete_restoration_cannot_serve_changed_file_or_head_metadata(serving):
    name = "frontend/chunk.js"
    asset = serving.root / name
    asset.chmod(0o644)
    asset.write_bytes(b"restored from a different version")
    asset.chmod(0o444)
    for method in ("GET", "HEAD"):
        response = await serving.client.request(method, serving.base + name)
        assert response.status_code == 404
        assert b"restored" not in response.content


@pytest.mark.parametrize("drain", [False, True], ids=["withdraw", "withdraw-and-drain"])
async def test_withdrawal_during_verified_read_discards_the_old_response(
    serving, monkeypatch, drain
):
    reached, resume = threading.Event(), threading.Event()
    read = plugin_loader.read_regular_file

    def paused(*args, **kwargs):
        reached.set()
        if not resume.wait(5):
            raise RuntimeError("fixture timeout")
        return read(*args, **kwargs)

    monkeypatch.setattr(plugin_loader, "read_regular_file", paused)
    request = asyncio.create_task(serving.client.get(serving.base + "frontend/main.js"))
    draining = None
    try:
        assert await asyncio.to_thread(reached.wait, 5)
        serving.service.registry.withdraw(OWNER)
        if drain:
            draining = asyncio.create_task(serving.runtime.drain(OWNER))
            await asyncio.sleep(0)
            assert request.cancelling() and not draining.done()
        assert serving.runtime.in_use == 1
    finally:
        resume.set()
    if draining is None:
        assert (await request).status_code == 404
    else:
        await draining
        with pytest.raises(asyncio.CancelledError):
            await request
    assert serving.runtime.in_use == 0


async def test_global_registration_guard_preserves_normal_requests_and_core_policy():
    app = app_with_assets(None)
    dispatched = []

    @app.get("/core/asset.js")
    @app.get("/api/plugins/example.daily/routes/script")
    async def script():
        dispatched.append(True)
        return Response(
            b"script", media_type="text/javascript", headers={"Service-Worker-Allowed": "/"}
        )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
        for path in ("/core/asset.js", "/api/plugins/example.daily/routes/script", "/docs"):
            for headers in (
                {"Service-Worker": "script"},
                {"Sec-Fetch-Dest": "serviceworker"},
                [("sec-fetch-dest", "script"), ("sec-fetch-dest", "ServiceWorker")],
            ):
                blocked = await client.get(path, headers=headers)
                assert blocked.status_code == 403 and blocked.headers["cache-control"] == "no-store"
        assert not dispatched
        for destination in ("script", "worker", "sharedworker"):
            normal = await client.get("/core/asset.js", headers={"Sec-Fetch-Dest": destination})
            assert normal.content == b"script" and normal.status_code == 200
            assert "service-worker-allowed" not in normal.headers
            assert normal.headers["content-security-policy"] == app_policy("localhost:8123")
        assert len(dispatched) == 3
