"""Invoke the fixed Typer verbs over real configuration, lifecycle, intake and archive services."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_plugin_archive import BINDING, PLUGIN, raw_record
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_imports import ZERO, host
from test_plugin_lifecycle import Harness, installed, seed_catalog
from test_plugin_lifecycle import storage as storage
from test_plugin_settings import MANIFEST, PUBLISHER, SECRET, TOKEN, Interrupted
from test_plugin_settings import PLUGIN as SECRET_OWNER
from test_plugin_settings import configuration as configuration
from typer.testing import CliRunner

from app.cli.plugin_commands import PluginCommands, plugin_app
from app.cli.plugin_development import DevelopmentHost
from app.cli.plugin_operator import CoreRecovery, PluginOperator, ReceiverStatus, ReplayBinding
from app.models.plugin_archive import PluginImportOperation, PluginRecord, PluginWebhookDelivery
from app.models.plugins import InstalledPlugin, PluginAudit, PluginVersion
from app.services.archive.plugin_records import ArchiveContext, PluginArchive
from app.services.operations.plugin_settings import PrivateSecrets
from app.services.providers.plugin_imports import PluginImports


def unavailable(*args, **kwargs):
    raise AssertionError("unrelated host capability requested")


def invoke(*args, operator=unavailable, recovery=unavailable, development=unavailable):
    return CliRunner().invoke(
        plugin_app,
        [str(value) for value in args],
        obj=PluginCommands(operator, recovery, development),
    )


def test_authoring_examples_are_offline_positional_and_nonexecuting(tmp_path):
    project = tmp_path / "daily"
    assert invoke("new", "example.daily", project).exit_code == 0
    assert json.loads(invoke("check", project).stdout) == {"status": "checked"}
    index = Path(__file__).resolve().parents[1] / "docs/plugins/examples/registry-index.json"
    assert json.loads(invoke("check", index).stdout) == {"status": "checked"}
    assert isinstance(json.loads(invoke("check", "--runtime-packages").stdout), dict)
    assert invoke("check", project, "--runtime-packages").exit_code == 2
    assert invoke("check").exit_code == 2
    shared = invoke("share", project, "--tag", "v0.1.0")
    assert shared.exit_code == 0 and shared.stdout.startswith("https://github.com/")
    assert "submit" in shared.stderr and str(project) not in shared.stdout


def test_development_safe_boot_and_supervisor_contract(tmp_path):
    project = tmp_path.resolve() / "source"
    assert invoke("new", "example.daily", project).exit_code == 0
    requests, markers = [], []

    def select(*, prod=False, safe=False):
        return lambda: DevelopmentHost(
            prod, safe, lambda r: requests.append(r) or 0, markers.append
        )

    dev = invoke("dev", project, development=select())
    assert dev.exit_code == 0 and "full HealthOS process access" in dev.stderr
    assert requests[-1].development_directory == project
    assert invoke("serve", development=select(safe=True)).exit_code == 0
    assert requests[-1].safe_mode and requests[-1].development_directory is None
    assert invoke("safe-mode", "--on", development=select()).exit_code == 0
    assert invoke("safe-mode", "--off", development=select()).exit_code == 0
    assert markers == [True, False]
    alias = project.with_name("alias")
    alias.symlink_to(project)
    assert invoke("dev", alias, development=select()).exit_code == 2
    assert invoke("dev", project, development=select(prod=True)).exit_code == 2
    assert (
        invoke("dev", project, development=select(safe=True)).stderr.strip() == "safe_mode_active"
    )
    project.chmod(0o777)
    assert invoke("dev", project, development=select()).exit_code == 2
    assert invoke("serve", "--host", "0.0.0.0", development=select()).exit_code == 2
    assert len(requests) == 2


@pytest.mark.parametrize("day", ["2026-2-03", "2026-02-30", "2026-02-03T00:00:00Z"])
def test_reject_invalid_arguments_before_host_access(tmp_path, day):
    result = invoke("replay", PLUGIN, "--since", day)
    assert result.exit_code == 2 and not result.stdout and "invalid_utc_date" in result.stderr
    assert invoke("import", PLUGIN, "file", tmp_path / "missing").exit_code == 2
    assert invoke("token", PLUGIN, SECRET, "--file", tmp_path / "missing").exit_code == 2
    assert invoke("status", "not a plugin").exit_code == 2


async def test_private_token_generation_adoption_and_source_rotation(configuration, tmp_path):
    sessions, settings = configuration
    async with sessions.begin() as session:
        plugin = await session.get(InstalledPlugin, SECRET_OWNER)
        plugin.current_version = "1.0.0"
        session.add(
            PluginVersion(
                plugin_id=SECRET_OWNER,
                version="1.0.0",
                repository=PUBLISHER["repository"],
                tag="v1.0.0",
                commit="a" * 40,
                archive_sha256="b" * 64,
                manifest_sha256="c" * 64,
                manifest=MANIFEST,
                migrations=[],
                publisher=PUBLISHER,
                directory_generation=1,
                checker_version="1",
            )
        )
    operator = PluginOperator(sessions, settings, None, unavailable, unavailable)

    async def command(*args):
        return await asyncio.to_thread(
            invoke, "token", SECRET_OWNER, SECRET, *args, operator=lambda: operator
        )

    generated = await command()
    assert generated.exit_code == 0 and not generated.stderr
    store = settings.secrets(SECRET_OWNER, MANIFEST)
    assert generated.stdout.strip() == await store.read(SECRET)
    managed = settings.secret_root / f"{SECRET_OWNER}.{SECRET}"
    assert managed.stat().st_mode & 0o777 == 0o600
    assert settings.secret_root.stat().st_mode & 0o777 == 0o700
    duplicate = await command()
    assert duplicate.exit_code == 2 and not duplicate.stdout
    rotated = await command("--rotate")
    assert rotated.stdout.strip() == await store.read(SECRET)
    assert generated.stdout != rotated.stdout
    await settings.remove_secret(SECRET_OWNER, MANIFEST, SECRET, actor_category="operator")
    original = tmp_path.resolve() / "legacy"
    original.write_text(TOKEN)
    original.chmod(0o600)
    adopted = await command("--file", original)
    assert json.loads(adopted.stdout) == {"status": "bound"} and TOKEN not in adopted.output
    assert (await command("--rotate")).stderr.strip() == "rotate_at_source"
    other = tmp_path.resolve() / "different"
    other.write_text(TOKEN)
    other.chmod(0o600)
    wrong = await command("--rotate", "--file", other)
    assert wrong.exit_code == 2 and not wrong.stdout
    original.chmod(0o400)
    refused = await command("--rotate", "--file", original)
    assert refused.exit_code == 2 and not refused.stdout
    original.chmod(0o600)
    replacement = await command("--rotate", "--file", original)
    assert replacement.exit_code == 0 and not replacement.stderr
    assert replacement.stdout.strip() == original.read_text() == await store.read(SECRET)
    assert original.read_text() != TOKEN and not managed.exists()


async def test_interrupted_source_rotation_cannot_claim_an_external_replacement(
    configuration, tmp_path, monkeypatch
):
    sessions, config = configuration
    source = tmp_path.resolve() / "owner-source"
    source.write_text(TOKEN)
    source.chmod(0o600)
    await config.adopt_secret(SECRET_OWNER, MANIFEST, SECRET, source, actor_category="operator")

    def interrupt(*args):
        raise Interrupted

    with monkeypatch.context() as crash:
        crash.setattr(PrivateSecrets, "rotate_source", interrupt)
        with pytest.raises(Interrupted):
            await config.rotate_adopted_secret(SECRET_OWNER, MANIFEST, SECRET, source)
    replacement = source.with_name("owner-replacement")
    replacement.write_text(TOKEN + "-updated")
    replacement.chmod(0o600)
    replacement.replace(source)
    await config.reconcile_pending()
    async with sessions() as session:
        outcome = (
            await session.scalars(
                select(PluginAudit).filter_by(action="secret_rotate_source", result="failed")
            )
        ).one()
        assert outcome.error_code == "configuration_mutation_interrupted"
    assert await config.secrets(SECRET_OWNER, MANIFEST).read(SECRET) == TOKEN + "-updated"


async def test_file_progress_stdout_status_and_safe_failed_import_evidence(
    archive_sessions, capacity, tmp_path
):
    async def callback(call, chunks, op):
        async for _chunk in chunks:
            pass
        await op.progress(stage="processing", completed=1, total=1)
        return ZERO | {"records": 1}

    async def receiver(_id):
        return ReceiverStatus(handler_enabled=True, token_present=True)

    intake = PluginImports(host(archive_sessions, capacity(), importer=callback, upload=4))
    operator = PluginOperator(archive_sessions, None, intake, receiver, unavailable)
    local = tmp_path / "synthetic-private-name.xml"
    local.write_bytes(b"x" * 80)
    imported = await asyncio.to_thread(
        invoke, "import", PLUGIN, "file", local, operator=lambda: operator
    )
    assert imported.exit_code == 0 and json.loads(imported.stdout) == ZERO | {"records": 1}
    assert "transfer 80/80" in imported.stderr and "processing 1/1" in imported.stderr
    assert local.name not in imported.output
    now = datetime.now(UTC)
    async with archive_sessions.begin() as session:
        for offset in range(11):
            session.add(
                PluginImportOperation(
                    id=str(uuid4()),
                    plugin_id=PLUGIN,
                    channel="file",
                    status="failed",
                    progress={"stage": "failed", "private": TOKEN},
                    error_code=TOKEN,
                    started_at=now + timedelta(seconds=offset + 1),
                )
            )
        webhook_id = str(uuid4())
        session.add(
            PluginImportOperation(
                id=webhook_id,
                plugin_id=PLUGIN,
                channel="file",
                status="succeeded",
                progress={},
                started_at=now + timedelta(days=1),
            )
        )
        await session.flush()
        session.add(
            PluginWebhookDelivery(
                plugin_id=PLUGIN,
                source="file",
                delivery_id="delivery",
                import_id=webhook_id,
                status="succeeded",
            )
        )
    status = await asyncio.to_thread(invoke, "status", PLUGIN, operator=lambda: operator)
    result = json.loads(status.stdout)
    assert webhook_id not in status.stdout
    assert result.pop("imports")[0]["error_code"] == "import_failed"
    assert len(json.loads(status.stdout)["imports"]) == 10 and TOKEN not in status.output
    assert result == dict(
        installed=True,
        active=True,
        handler_enabled=True,
        public_grant=False,
        ingress_verified=False,
        token_present=True,
    )
    intake.host.registry.withdraw(PLUGIN)
    assert not (await operator.status(PLUGIN))["active"]


async def test_replay_latest_at_utc_midnight_rolls_back_and_retries(archive_sessions, capacity):
    archive = PluginArchive(
        archive_sessions,
        BINDING,
        capacity(),
        context=ArchiveContext(transaction_session=lambda tx: tx),
    )
    await archive.append_records(
        [
            raw_record("earlier") | {"start_time": "2025-12-31T23:59:59Z"},
            raw_record("midnight", {"value": 1}),
            raw_record("midnight", {"value": 2}),
        ]
    )
    seen = []
    fail = True

    async def normalize(call, batch, page):
        seen.append([(record["key"], record["body"]) for record in page])
        result = await batch.append_records([raw_record("projection") | {"kind": "normalized"}])
        if fail:
            raise ValueError(TOKEN)
        return sum(not record.duplicate for record in result)

    @asynccontextmanager
    async def scope(plugin_id):
        call = SimpleNamespace(
            plugin_id=plugin_id,
            archive=archive,
            db=SimpleNamespace(transaction=archive_sessions.begin),
        )
        yield ReplayBinding(call, {"quantity": normalize})

    operator = PluginOperator(archive_sessions, None, None, unavailable, scope)

    async def replay():
        return await asyncio.to_thread(
            invoke, "replay", PLUGIN, "--since", "2026-01-01", operator=lambda: operator
        )

    failed = await replay()
    assert failed.exit_code == 1 and not failed.stdout and TOKEN not in failed.stderr
    async with archive_sessions() as session:
        assert not await session.scalar(
            select(func.count()).select_from(PluginRecord).where(PluginRecord.kind == "normalized")
        )
    fail = False
    assert json.loads((await replay()).stdout) == {"records": 1, "rows": 1}
    assert json.loads((await replay()).stdout) == {"records": 1, "rows": 0}
    assert seen == [[("midnight", {"value": 2})]] * 3


@pytest.mark.parametrize(("action", "expected"), [("remove", "removed"), ("disable", "disabled")])
async def test_recovery_finishes_on_fresh_safe_boot_without_plugin_code(storage, action, expected):
    sessions, _ = storage
    harness = Harness(*storage)
    prior = await installed(harness, await seed_catalog(sessions))
    await prior.shutdown()
    harness.events.clear()
    safe = harness.service(3, safe=True)
    await safe.boot()
    result = await asyncio.to_thread(
        invoke, action, "example.daily", recovery=lambda: CoreRecovery(safe)
    )
    assert result.exit_code == 0 and json.loads(result.stdout)["status"] == "pending_restart"
    [finished] = await harness.service(4, safe=True).boot()
    assert finished.status == expected and set(harness.events) <= {"drain", "retire"}
    async with sessions() as session:
        assert (await session.get(InstalledPlugin, "example.daily")).state == expected
        assert await session.scalar(select(func.count()).select_from(PluginVersion)) == 1


async def test_operator_read_errors_keep_value_free_cli_exit_codes(configuration):
    sessions, settings = configuration

    async def flags(_plugin_id):
        return ReceiverStatus()

    operator = PluginOperator(sessions, settings, None, flags, unavailable)
    missing = await asyncio.to_thread(
        invoke, "token", SECRET_OWNER, SECRET, operator=lambda: operator
    )
    assert missing.exit_code == 2 and not missing.stdout
    assert missing.stderr.strip() == "plugin_not_installed"

    async with sessions.begin() as session:
        session.add(
            PluginImportOperation(
                id="obsolete-import-identity",
                plugin_id=SECRET_OWNER,
                channel="file",
                status="failed",
                progress={},
            )
        )
    invalid = await asyncio.to_thread(invoke, "status", SECRET_OWNER, operator=lambda: operator)
    assert invalid.exit_code == 1 and not invalid.stdout
    assert invalid.stderr.strip() == "invalid_import_receipt"


def test_umay_catalog_prints_exact_bytes_and_digest_apart():
    import hashlib

    from typer.testing import CliRunner

    catalog = b'{"owners":[],"sources":[],"tools":[]}'
    digest = hashlib.sha256(catalog).hexdigest()

    async def read():
        return catalog, digest

    commands = PluginCommands(unavailable, unavailable, unavailable, umay_catalog=read)
    result = CliRunner().invoke(plugin_app, ["umay-catalog"], obj=commands)
    assert result.exit_code == 0
    assert result.stdout_bytes == catalog
    assert result.stderr == f"sha256={digest}\n"
    missing = CliRunner().invoke(
        plugin_app, ["umay-catalog"], obj=PluginCommands(unavailable, unavailable, unavailable)
    )
    assert (missing.exit_code, missing.stderr) == (1, "plugin_runtime_unavailable\n")
