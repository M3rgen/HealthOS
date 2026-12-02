"""The production entry points with an empty plugin inventory and no published code."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from cli_records import cli_database as cli_database
from typer.testing import CliRunner

import app.main as main
from app.cli import main as cli
from app.core.config import Settings
from app.db.session import get_session
from app.services.operations.plugin_process import PluginProcess


def settings(tmp_path, **values):
    return Settings(
        _env_file=None,
        app_env="test",
        healthos_sources="none",
        healthos_plugin_registry="off",
        healthos_plugin_state_dir=tmp_path / "state",
        healthos_plugin_code_dir=tmp_path / "code",
        healthos_plugin_secrets_dir=tmp_path / "secrets",
        **values,
    )


@pytest.mark.parametrize("enabled", [False, True])
async def test_empty_host_preserves_core_responses_and_blocks_worker_scripts(
    monkeypatch, sessions, tmp_path, enabled
):
    spawn = AsyncMock()
    monkeypatch.setattr(PluginProcess, "start", spawn)
    token = "synthetic-private-plugin-contract-value"
    config = settings(tmp_path, healthos_plugins_enabled=enabled, app_ui_token=token)
    monkeypatch.setattr(main, "get_settings", lambda: config)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    app = main.create_app()

    async def database():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_session] = database
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            base_url="http://healthos.localhost",
            transport=httpx.ASGITransport(app=app),
            headers={"authorization": "Bearer " + token},
        ) as client,
    ):
        for path, expected in (
            ("/health/live", b'{"status":"ok","service":"healthos"}'),
            ("/api/profile", b'{"sex":null,"updated_at":null}'),
        ):
            response = await client.get(path)
            assert response.status_code == 200 and response.content == expected
            worker = await client.get(path, headers={"Service-Worker": "script"})
            assert worker.status_code == 403 and worker.headers["cache-control"] == "no-store"
        inventory = await client.get("/api/plugins")
        if enabled:
            assert inventory.content == b'{"safe_mode":false,"plugins":[]}'
        else:
            assert inventory.status_code == 404
    assert not config.healthos_plugin_code_dir.exists()
    spawn.assert_not_awaited()


@pytest.mark.parametrize("enabled", [False, True])
async def test_forced_bindings_respect_disabled_and_safe_boot(
    monkeypatch, sessions, tmp_path, enabled
):
    from app.api.plugin_api import PluginAPI

    spawn = AsyncMock()
    monkeypatch.setattr(PluginProcess, "start", spawn)
    config = settings(tmp_path, healthos_plugins_enabled=enabled, healthos_plugins_safe_mode=True)
    monkeypatch.setattr(main, "get_settings", lambda: config)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    injected = PluginAPI()
    app = main.create_app(plugins=injected)
    async with app.router.lifespan_context(app):
        if enabled:
            assert app.state.runtime.plugins.lifecycle.safe_mode
            assert app.state.plugin_api.management is app.state.runtime.plugins.management
        else:
            assert getattr(app.state, "plugin_api", None) is None
    spawn.assert_not_awaited()


def test_real_cli_status_in_an_empty_archive(cli_database, tmp_path, monkeypatch):
    config = settings(tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: config)
    result = CliRunner().invoke(cli.app, ["plugin", "status", "example.absent"])
    assert result.exit_code == 0, result.output
    assert not result.stderr
    assert json.loads(result.stdout) == {
        "active": False,
        "installed": False,
        "handler_enabled": False,
        "public_grant": False,
        "ingress_verified": False,
        "token_present": False,
        "imports": [],
    }


def test_real_cli_safe_mode_sets_and_clears_supervisor_marker(tmp_path, monkeypatch):
    config = settings(tmp_path)
    config.healthos_plugin_state_dir.mkdir(mode=0o700)
    monkeypatch.setattr(cli, "get_settings", lambda: config)
    runner = CliRunner()
    marker = config.healthos_plugin_state_dir / "safe-mode"
    for enabled, flag in ((True, "--on"), (False, "--off")):
        result = runner.invoke(cli.app, ["plugin", "safe-mode", flag])
        assert result.exit_code == 0 and json.loads(result.stdout) == {"next_boot_safe": enabled}
        assert marker.exists() is enabled


def test_installed_plugin_commands_use_verified_code_and_one_owned_replay(
    monkeypatch, cli_database, tmp_path
):
    from scripts.plugin_migration_worker import unseal_directories
    from tests.test_plugin_composition import PLUGIN, SOURCE, application, prepare

    app = application(monkeypatch, cli_database, tmp_path, ui=None)
    monkeypatch.setattr(cli, "get_settings", lambda: app.state.settings)
    package = (
        SOURCE.replace("def setup(ctx):", "def setup(ctx):\n    register_import(ctx)")
        + """
def register_import(ctx):
    async def receive(call, chunks, operation):
        data = b"".join([chunk async for chunk in chunks])
        async with call.archive.batch() as batch:
            await batch.append_records([dict(key="sample", kind="quantity",
                body={"length":len(data)}, start_time="2026-01-01T00:00:00Z")])
        return dict(status="complete", records=1, new=1, rows=0, skipped=0, invalid=0)

    async def normalize(call, batch, records):
        assert [record["body"]["length"] for record in records] == [5]
        receipts = await batch.append_records([dict(key="replay", kind="derived", body=5)])
        return sum(not item.duplicate for item in receipts)

    ctx.imports.add("file", receive, media_types=["application/octet-stream"],
                    max_upload_bytes=1024, max_uncompressed_bytes=1024)
    ctx.normalizers.add("quantity", normalize)
"""
    )
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(cli.app, ["plugin", *args])
        assert result.exit_code == 0, result.output
        return result

    async def seed():
        await prepare(
            app,
            tmp_path,
            "https://receiver.example/webhooks/example-daily",
            source=package,
            additional_extensions=("imports", "sources"),
        )

    try:
        asyncio.run(seed())
        secret = invoke("token", PLUGIN, "receiver_token", "--rotate").stdout.strip()
        assert len(secret) >= 32
        path = tmp_path / "private-filename.bin"
        path.write_bytes(b"daily")
        imported = invoke("import", PLUGIN, "file", str(path))
        assert json.loads(imported.stdout)["records"] == 1
        assert "transfer 5/5" in imported.stderr
        assert str(path) not in imported.output
        status = invoke("status", PLUGIN)
        assert secret not in status.output and str(path) not in status.output
        inventory = json.loads(status.stdout)
        assert inventory["active"] and inventory["token_present"]
        assert inventory["imports"][0]["status"] == "succeeded"
        for rows in (1, 0):
            replay = invoke("replay", PLUGIN, "--since", "2026-01-01")
            assert json.loads(replay.stdout) == {"records": 1, "rows": rows}
    finally:
        asyncio.run(app.state.runtime.shutdown())
        unseal_directories(tmp_path / "code")
