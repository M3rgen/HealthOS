"""Boot a sealed receiver through the serving app and exercise its real ingress boundary."""

import json
import os
import time
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import main
from app.core.config import Settings
from app.core.plugin_code import tree_inventory
from app.core.plugin_manifest import read_manifest
from app.core.plugin_types import (
    ActorId,
    ArchiveDigest,
    CandidateIdentity,
    ManifestDigest,
    PluginId,
)
from app.db.role_check import database_role_risk
from app.google_health.client import Page
from app.models.plugins import InstalledPlugin, PluginJobRun
from app.plugin_dispatch_adapters import WorkerDispatcher
from app.services.operations.plugin_process import PluginProcess
from app.services.operations.plugin_restart import Boot
from app.services.operations.plugin_settings import SecretWrite
from app.services.operations.plugin_state import ActivationRequest, DatabaseCatalogStore, digest
from scripts.plugin_migration_worker import publish, unseal_directories
from tests.test_plugin_state import (
    ACTOR,
    PLUGIN,
    activate_release,
    catalog_document,
    manifest_toml,
    snapshot_for,
)

PATH = "/webhooks/example-daily"
GOOGLE = "https://google.example/webhooks/google-health"
TOKEN = "synthetic-dedicated-receiver-credential"
UI_TOKEN = "synthetic-private-operator-session-token"
GOOGLE_AUTH = "Bearer synthetic-google-only-credential"
SOURCE = """
def setup(ctx):
    async def webhook(call, data):
        assert not call.headers.get("authorization")
        return dict(status="complete", records=len(data), new=0, rows=0, skipped=0, invalid=0)
    ctx.webhooks.add("daily", webhook, secret="receiver_token", max_body_bytes=33554432,
                     requests_per_minute=30)
"""
FIELDS = b"""
[settings_schema.properties.receiver_enabled]
type = "boolean"
default = false
x-labels = {tr = "Alici", en = "Receiver"}
[settings_schema.properties.receiver_endpoint_uri]
type = "string"
maxLength = 512
x-labels = {tr = "Adres", en = "Endpoint"}
"""


@pytest.fixture
async def serving_sessions(sessions):
    """Use the provisioned application identity on disposable PostgreSQL databases."""
    url = sessions.kw["bind"].url
    if url.get_backend_name() != "postgresql":
        yield sessions
        return
    import psycopg
    from psycopg import sql

    from scripts.provision_app_role import provision

    role = "healthos_test_" + uuid4().hex[:12]
    password = "synthetic-app-role-" + uuid4().hex
    owner_dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(owner_dsn) as conn:
        provision(conn, role, password)
    engine = create_async_engine(url.set(username=role, password=password))
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            assert await database_role_risk(session) is None
        yield factory
    finally:
        await engine.dispose()
        with psycopg.connect(owner_dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def application(
    monkeypatch, sessions, root, *, ui, safe=False, generation=3, operation=None, scheduler=False
):
    settings = Settings(
        _env_file=None,
        app_env="development" if scheduler else "test",
        watchdog_enabled=False,
        reconciliation_enabled=False,
        catch_up_enabled=False,
        app_ui_token=ui,
        healthos_plugins_safe_mode=safe,
        healthos_plugin_registry="off",
        healthos_plugin_managed_restart="off",
        healthos_plugin_helper_uid=max(1, os.geteuid()),
        healthos_plugin_code_dir=root / "code",
        healthos_plugin_state_dir=root / "state",
        healthos_plugin_secrets_dir=root / "secrets",
        google_health_webhook_endpoint_uri=GOOGLE,
        google_health_webhook_authorization=GOOGLE_AUTH,
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    app = main.create_app()
    host = app.state.runtime.plugins
    # The supervisor supplies the serving process with its generation and clock sample.
    # Retain the real durable state, lifecycle, receipt verifier, middleware and loader.
    monkeypatch.setattr(
        host.supervisor,
        "probe",
        lambda: Boot(generation, operation, True, time.time(), time.monotonic()),
    )
    return app


async def prepare(
    app,
    root,
    endpoint,
    *,
    source=SOURCE,
    additional_extensions=(),
    manifest_transform=None,
    actor=ACTOR,
    pending=False,
):
    host = app.state.runtime.plugins
    doc, now = catalog_document()
    release = doc["plugins"][0]["releases"][0]
    release["migrations"] = []
    release["compatibility"]["healthos_min"] = "0.2.0"
    snap, catalog = snapshot_for(doc, now)
    await DatabaseCatalogStore(host.sessions).accept(snap, catalog, previous=None)
    raw = (
        manifest_toml(release).replace(b'healthos_min = "0.3.0"', b'healthos_min = "0.2.0"')
        + FIELDS
    )
    if additional_extensions:
        raw = raw.replace(
            b'["webhooks"]', json.dumps(["webhooks", *additional_extensions]).encode()
        )
    if manifest_transform is not None:
        raw = manifest_transform(raw)
    identity = CandidateIdentity(
        ActorId(actor),
        "synthetic-session",
        snap.registry,
        snap.generation,
        snap.digest,
        PluginId(PLUGIN),
        release["version"],
        release["commit"],
        ArchiveDigest(release["sha256"]),
        ManifestDigest(digest(raw)),
    )
    request = ActivationRequest(PLUGIN, "install", actor, "operator", "prepare", "a" * 64, identity)
    code, candidate = root / "code", root / "candidate"
    (root / "state").mkdir(mode=0o700, exist_ok=True)
    code.mkdir(mode=0o755)
    candidate.mkdir()
    (candidate / "healthos-plugin.toml").write_bytes(raw)
    package = candidate / "daily_plugin"
    package.mkdir()
    (package / "__init__.py").write_text(source)
    for name in ("LICENSE", "README.md", "PROVENANCE.md"):
        (candidate / name).write_text("Synthetic fixture")
    store = host.lifecycle.state
    lease = None
    if pending:
        lease = (await store.admit(request, boot_generation=1)).lease
        assert lease is not None
        await store.record_release(lease, release, raw, checker_version="1")
        await store.mark_pending_restart(lease)
        await store.publish_pointer(lease)
    else:
        await activate_release(store, request, release, raw, boot=1)
    publish(code, candidate, release["sha256"], tree_inventory(candidate, seal=True))
    if os.geteuid() == 0:
        for path in (code, *code.rglob("*")):
            os.chown(path, app.state.settings.healthos_plugin_helper_uid, -1)
    manifest = read_manifest(raw, plugin_id=PLUGIN)
    await host.config.write(
        PLUGIN,
        manifest,
        {"days": 1, "receiver_enabled": True, "receiver_endpoint_uri": endpoint},
        actor_category="operator",
    )
    await host.config.set_secret(
        PLUGIN, manifest, "receiver_token", SecretWrite(TOKEN), actor_category="operator"
    )
    return lease


def phone(app, host):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://" + host)


@pytest.mark.parametrize("ui", [None, UI_TOKEN], ids=["tokenless", "ui-token"])
@pytest.mark.parametrize(
    "receiver_host", ["receiver.example", "google.example"], ids=["separate", "shared"]
)
async def test_published_receiver_uses_durable_grant_and_dedicated_token(
    serving_sessions, tmp_path, monkeypatch, ui, receiver_host
):
    sessions = serving_sessions
    app = application(monkeypatch, sessions, tmp_path, ui=ui)
    host = app.state.runtime.plugins
    endpoint = "https://" + receiver_host + PATH
    public = {"authorization": "Bearer " + TOKEN}
    try:
        await prepare(app, tmp_path, endpoint)
        async with app.router.lifespan_context(app), phone(app, receiver_host) as client:
            assert PLUGIN in host.registry.snapshot()
            worker = await host.active_plugin(PLUGIN)
            assert worker.process.pid != os.getpid()
            assert isinstance(worker.registrations.dispatch, WorkerDispatcher)
            assert worker.registrations.dispatch.worker is worker
            assert (await client.post(PATH, headers=public, content=b"daily")).status_code == 400
            grant = await host.public_lookup(endpoint)
            assert grant is not None
            await host.grants.grant(grant, actor_category="operator")
            for credentials in (
                {},
                {"authorization": "Bearer " + UI_TOKEN},
                {"authorization": GOOGLE_AUTH},
            ):
                rejected = await client.post(PATH, headers=credentials, content=b"private")
                assert rejected.status_code == 401
                assert rejected.headers["cache-control"] == "no-store"
            accepted = await client.post(PATH, headers=public, content=b"daily")
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["records"] == 5
            assert accepted.headers["x-content-type-options"] == "nosniff"
            assert accepted.headers["cache-control"] == "no-store"
            assert "content-security-policy" in accepted.headers
            for path in (PATH + "/", PATH + "?extra=1", "/api/plugins"):
                assert (await client.post(path, headers=public)).status_code == 400
            assert (await client.get(PATH, headers=public)).status_code == 400
            async with phone(app, "google.example") as google:
                challenge = {"type": "verification"}
                response = await google.post(
                    GOOGLE, headers={"authorization": GOOGLE_AUTH}, json=challenge
                )
                assert response.status_code == 201, response.text
                assert (
                    await google.post(GOOGLE, headers=public, json=challenge)
                ).status_code == 401
                if receiver_host != "google.example":
                    assert (await google.post(PATH, headers=public)).status_code == 400
                    assert (
                        await client.post(
                            "/webhooks/google-health", headers={"authorization": GOOGLE_AUTH}
                        )
                    ).status_code == 400
            record, values = host.contexts.record(PLUGIN)
            await host.config.write(
                PLUGIN,
                record.manifest,
                dict(values, receiver_enabled=False),
                actor_category="operator",
            )
            assert (await client.post(PATH, headers=public)).status_code == 400
            await host.config.write(PLUGIN, record.manifest, values, actor_category="operator")
            await host.grants.revoke(PLUGIN, "daily", actor_category="operator")
            assert (await client.post(PATH, headers=public)).status_code == 400
            await host.grants.grant(grant, actor_category="operator")
        spawn = AsyncMock()
        monkeypatch.setattr(PluginProcess, "start", spawn)
        safe = application(monkeypatch, sessions, tmp_path, ui=ui, safe=True, generation=4)
        async with safe.router.lifespan_context(safe), phone(safe, receiver_host) as client:
            assert not safe.state.runtime.plugins.registry.snapshot()
            assert (await client.post(PATH, headers=public)).status_code == 400
        async with sessions.begin() as session:
            owner = await session.get(InstalledPlugin, PLUGIN)
            owner.enabled, owner.state = False, "disabled"
        disabled = application(monkeypatch, sessions, tmp_path, ui=ui, generation=5)
        async with (
            disabled.router.lifespan_context(disabled),
            phone(disabled, receiver_host) as client,
        ):
            assert not disabled.state.runtime.plugins.registry.snapshot()
            assert (await client.post(PATH, headers=public)).status_code == 400
        spawn.assert_not_awaited()
    finally:
        unseal_directories(tmp_path / "code")


@pytest.mark.parametrize("result", ["success", "failed-start", "other-operation"])
async def test_managed_boot_restores_only_the_exact_successful_activation_session(
    serving_sessions, tmp_path, monkeypatch, result
):
    sessions = serving_sessions
    old = application(monkeypatch, sessions, tmp_path, ui=UI_TOKEN, generation=1)
    try:
        async with old.router.lifespan_context(old):
            continuity = old.state.runtime.restart_sessions
            cookie = await continuity.issue(90)
            unrelated = await continuity.issue(90)
            actor = digest(cookie.encode())
            code = (
                'def setup(ctx):\n    raise ValueError("synthetic startup failure")\n'
                if result == "failed-start"
                else SOURCE
            )
            lease = await prepare(
                old,
                tmp_path,
                "https://receiver.example" + PATH,
                source=code,
                actor=actor,
                pending=True,
            )
            operation = UUID(lease.operation_id)
            supervisor = old.state.runtime.plugins.supervisor
            restarted = []
            monkeypatch.setattr(supervisor, "restart", lambda op, gen: restarted.append((op, gen)))
            await continuity.restart(supervisor, operation, actor)
            assert restarted == [(operation, 1)]

        boot_operation = uuid4() if result == "other-operation" else operation
        app = application(
            monkeypatch, sessions, tmp_path, ui=UI_TOKEN, generation=2, operation=boot_operation
        )
        async with app.router.lifespan_context(app), phone(app, "localhost") as browser:
            assert (PLUGIN in app.state.runtime.plugins.registry.snapshot()) == (
                result != "failed-start"
            )

            async def private_request(value):
                return await browser.get(
                    "/api/plugins/catalog", headers={"cookie": "healthos_ui=" + value}
                )

            assert (await private_request(unrelated)).status_code == 401
            assert (await private_request(cookie)).status_code == (
                200 if result == "success" else 401
            )
    finally:
        unseal_directories(tmp_path / "code")


async def test_startup_schedules_published_jobs_and_delivers_a_committed_sync(
    serving_sessions, tmp_path, monkeypatch
):
    app = application(monkeypatch, serving_sessions, tmp_path, ui=None, scheduler=True)
    runtime = app.state.runtime
    source = (
        SOURCE
        + """
    async def refresh(call):
        return None
    async def after_sync(call, event):
        await call.jobs.enqueue("refresh", dedupe_key=event.id)
    ctx.jobs.add("refresh", refresh, interval_seconds=600)
    ctx.events.subscribe("sync.completed", after_sync)
"""
    )

    async def empty_page(*args, **kwargs):
        return Page([], None)

    try:
        await prepare(
            app,
            tmp_path,
            "https://receiver.example" + PATH,
            source=source,
            additional_extensions=("jobs",),
        )
        monkeypatch.setattr(runtime.google, "list_data_points", empty_page)
        async with app.router.lifespan_context(app):
            scheduler = runtime.scheduler
            assert scheduler.running
            job = scheduler.get_job(f"plugin:{PLUGIN}:refresh")
            delivery = scheduler.get_job("plugin-core:event-deliveries")
            queue = scheduler.get_job("plugin-core:job-queue")
            assert await job.func(*job.args) == "complete"
            # Execute the pump entry points deterministically; time elapsed on a busy runner
            # must not decide which code observed the receipt.
            scheduler.pause()
            await runtime.incremental.run("steps")
            assert await delivery.func(*delivery.args) == ("delivered",)
            assert await queue.func(*queue.args) == ("complete",)
            async with serving_sessions() as db:
                assert (await db.scalar(select(PluginJobRun))).status == "complete"
    finally:
        unseal_directories(tmp_path / "code")
