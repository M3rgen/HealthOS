"""Load a local checkout without installing it, and verify safe-mode isolation."""

import asyncio
import os
import signal
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import func, select

from app import main
from app.cli.plugin_authoring import new_project
from app.core.config import Settings
from app.models.plugins import InstalledPlugin
from app.plugin_development_runtime import DevelopmentRuntime
from app.services.operations.plugin_loader import PluginLoadError

OWNER = "example.starter"
TOKEN = "synthetic-plugin-developer-ui-token"


def local_app(monkeypatch, sessions, tmp_path, checkout, *, env="test"):
    settings = Settings(
        _env_file=None,
        app_env=env,
        app_ui_token=TOKEN,
        healthos_sources="none",
        healthos_plugin_registry="off",
        healthos_plugin_managed_restart="off",
        healthos_plugin_dev_dir=checkout,
        healthos_plugin_state_dir=tmp_path / "state",
        healthos_plugin_code_dir=tmp_path / "code",
        healthos_plugin_secrets_dir=tmp_path / "secrets",
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    return main.create_app()


@pytest.mark.parametrize(("production", "safe"), [(True, False), (False, True)])
async def test_disabled_dev_never_touches_project_or_registry(production, safe, monkeypatch):
    probe = Mock(side_effect=AssertionError("access to development project"))
    monkeypatch.setattr("app.plugin_development_runtime.checkout", probe)
    settings = SimpleNamespace(
        production=production,
        healthos_plugins_safe_mode=safe,
        healthos_plugins_enabled=True,
        healthos_plugin_dev_dir="/nonexistent",
    )
    dev = DevelopmentRuntime(settings, None, None, None, "0.2.5.1")
    await dev.boot(safe_mode=safe)
    assert dev.loaded is None
    probe.assert_not_called()


async def test_dev_starter_loads_route_and_pinned_asset_without_install(
    sessions, monkeypatch, tmp_path
):
    project = new_project(OWNER, tmp_path / "project")
    app = local_app(monkeypatch, sessions, tmp_path, project)
    host = app.state.runtime.plugins
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://localhost",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as client:
        await host.boot()
        try:
            release = await host.active_plugin(OWNER)
            assert release is not None
            assert release.process.pid != os.getpid()
            route = f"/api/plugins/{OWNER}/status"
            assert (await client.get(route)).json() == {"enabled": True}
            path = f"/api/plugins/{OWNER}/assets/{release.record.archive_sha256}/frontend/main.js"
            assert (await client.get(path)).content == (project / "frontend/main.js").read_bytes()
            (project / "frontend/main.js").write_text("changed on disk")
            assert (await client.get(path)).status_code == 404
            assert await host.contexts.call(OWNER).secrets.read("token") is None
            async with sessions() as db:
                assert await db.scalar(select(func.count()).select_from(InstalledPlugin)) == 0
        finally:
            await host.shutdown()
        assert (await client.get(route)).status_code == 404
        assert await host.active_plugin(OWNER) is None


async def test_dev_rejects_untrusted_project_origin(sessions, monkeypatch, tmp_path):
    project = new_project(OWNER, tmp_path / "project")
    backend = project / "plugin_example__starter" / "__init__.py"
    replacement = tmp_path / "elsewhere.py"
    backend.rename(replacement)
    backend.symlink_to(replacement)
    host = local_app(monkeypatch, sessions, tmp_path, project).state.runtime.plugins
    with pytest.raises(PluginLoadError, match="development_load_failed"):
        await host.boot()
    assert OWNER not in host.registry.snapshot()
    assert not host.contexts.candidates


async def test_development_inventory_exposes_only_verified_share_fields(
    sessions, monkeypatch, tmp_path
):
    from tests.test_plugin_authoring import command

    project = new_project(OWNER, tmp_path / "private-path")
    app = local_app(monkeypatch, sessions, tmp_path, project)
    host = app.state.runtime.plugins
    expected = {
        "repository": "https://github.com/example/healthos-starter",
        "tag": "v0.1.0",
        "version": "0.1.0",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://localhost"
    ) as client:
        path = "/api/plugins?include_share=true"
        assert (await client.get(path)).status_code == 401
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        empty = {"safe_mode": False, "plugins": []}
        assert (await client.get(path)).json() == empty
        await host.boot()
        try:
            loaded = await host.active_plugin(OWNER)
            assert loaded is not None
            record = loaded.record
            release = {
                "id": OWNER,
                "version": record.version,
                "generation": record.generation,
                "archive_sha256": record.archive_sha256,
            }
            assert 2**52 <= record.generation < 2**53
            base = empty | {"development": release}
            for invalid in (
                "/api/plugins?unknown=true",
                "/api/plugins?include_share=yes",
                "/api/plugins?include_share=true&include_share=true",
                "/api/plugins/catalog?include_share=true",
            ):
                assert (await client.get(invalid)).status_code == 400
            assert (await client.get("/api/plugins")).json() == base
            assert (await client.get("/api/plugins?include_share=false")).json() == base
            assert (await client.get(path)).json() == empty | {
                "development": release | {"share": expected}
            }
            assert str(tmp_path) not in (await client.get(path)).text
            command(project, "tag", "-d", "v0.1.0")
            assert (await client.get(path)).json() == base
            command(project, "tag", "v0.1.0")
            command(project, "remote", "set-url", "origin", "https://example.org/private")
            assert (await client.get(path)).json() == base
            command(project, "remote", "set-url", "origin", expected["repository"])
            entry = project / "frontend" / "main.js"
            entry.write_text(entry.read_text() + "\n// Changed since boot\n")
            assert (await client.get(path)).json() == base
            command(project, "add", "frontend/main.js")
            command(
                project,
                "-c",
                "user.name=Example",
                "-c",
                "user.email=example@example.org",
                "commit",
                "-m",
                "Synthetic change",
            )
            command(project, "tag", "-f", "v0.1.0")
            assert (await client.get(path)).json() == base, "the running code differs from HEAD"
            async with sessions() as db:
                assert not await db.scalar(select(func.count()).select_from(InstalledPlugin))
        finally:
            await host.shutdown()
        assert (await client.get(path)).json() == empty
        await host.development.boot(safe_mode=False)
        try:
            next_release = (await client.get(path)).json()["development"]
            assert next_release["version"] == release["version"]
            assert next_release["generation"] != release["generation"]
            assert next_release["archive_sha256"] != release["archive_sha256"]
            assert next_release["share"] == expected
        finally:
            await host.shutdown()


async def test_dev_worker_exit_removes_periodic_and_queue_jobs(sessions, monkeypatch, tmp_path):
    project = new_project(OWNER, tmp_path / "project")
    manifest = project / "healthos-plugin.toml"
    manifest.write_text(
        manifest.read_text().replace('["routes", "frontend"]', '["routes", "frontend", "jobs"]')
    )
    backend = project / "plugin_example__starter" / "__init__.py"
    code = backend.read_text().replace(
        "    ctx.routes.add",
        '    ctx.jobs.add("periodic", periodic, interval_seconds=600)\n    ctx.routes.add',
    )
    backend.write_text(code + "\nasync def periodic(call):\n    return None\n")
    app = local_app(monkeypatch, sessions, tmp_path, project, env="development")
    host = app.state.runtime.plugins
    async with app.router.lifespan_context(app):
        scheduler = app.state.runtime.scheduler
        periodic, queue = f"plugin:{OWNER}:periodic", "plugin-core:job-queue"
        assert all(scheduler.get_job(key) for key in (periodic, queue))
        worker = await host.active_plugin(OWNER)
        assert worker is not None
        os.kill(worker.process.pid, signal.SIGTERM)
        await asyncio.wait_for(host.development._watch, 5)
        assert OWNER not in host.registry.snapshot()
        assert all(scheduler.get_job(key) is None for key in (periodic, queue))
