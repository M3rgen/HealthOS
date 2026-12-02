"""Exercise local confirmation, durable receiver grants and phone deliveries on PostgreSQL."""

import json
from secrets import token_urlsafe
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_pg_app_role import provisioned as provisioned
from test_plugin_archive import capacity as capacity
from test_plugin_imports import ZERO
from test_plugin_registry import EXAMPLES
from test_plugin_settings import DESCRIPTOR, ENDPOINT, ORIGIN, PLUGIN, PUBLISHER

import app.main as main
from app.api.plugin_api import PluginAPI
from app.api.plugin_dispatch import PluginExtensions
from app.core.auth import COOKIE_NAME
from app.core.config import Settings
from app.models.plugin_archive import PluginPayload, PluginWebhookDelivery
from app.models.plugins import InstalledPlugin, PluginVersion
from app.services.operations.plugin_management import (
    ManagementPolicy,
    PluginManagement,
    ReceiverDeployment,
)
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_settings import (
    PluginConfiguration,
    ReceiverGrants,
    receiver_grant,
    receiver_owner,
)
from app.services.operations.plugin_state import PluginStateStore
from app.services.operations.plugin_state_storage import ActivationPointers
from app.services.providers.plugin_ingress import IngressHost
from app.services.providers.plugin_webhooks import PluginWebhooks, ReceiverPolicy
from app.services.synchronization.plugin_runtime import PluginRuntime

pytestmark = pytest.mark.integration
LOCAL = "http://healthos.localhost:8000"
BASE = f"/api/plugins/{PLUGIN}/receivers/ingest"


async def test_operator_grants_phone_delivery_revokes_and_rejects_stale_confirmation(
    provisioned, capacity, tmp_path, monkeypatch
):
    _, engine = provisioned
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    manifest = json.loads((EXAMPLES / "manifest-receiver.json").read_text())
    async with sessions.begin() as db:
        db.add(
            InstalledPlugin(
                id=PLUGIN,
                state="active",
                enabled=True,
                current_version=manifest["version"],
                registry_identity=ORIGIN,
            )
        )
        await db.flush()
        db.add(
            PluginVersion(
                plugin_id=PLUGIN,
                version=manifest["version"],
                repository=PUBLISHER["repository"],
                tag="v" + manifest["version"],
                commit="c" * 40,
                archive_sha256="a" * 64,
                manifest_sha256="b" * 64,
                manifest=manifest,
                migrations=[],
                publisher=PUBLISHER,
                directory_generation=1,
                checker_version="1",
            )
        )
    delivered = []

    async def hook(call, body):
        delivered.append((body, dict(call.headers)))
        return ZERO

    setup = RegistrationBuilder(manifest, settings={}, resources=object(), work=object())
    setup.context.webhooks.add(
        "ingest",
        hook,
        secret="receiver_token",
        max_body_bytes=DESCRIPTOR["max_body_bytes"],
        requests_per_minute=30,
    )
    registry = PluginRegistry()
    registry.publish(setup.seal())
    runtime = PluginRuntime(registry.snapshot)
    config = PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache")
    grants = ReceiverGrants(sessions, tmp_path / "grants")
    await grants.initialize()
    grant = receiver_grant(PLUGIN, receiver_owner(ORIGIN, PUBLISHER), DESCRIPTOR, ENDPOINT)

    async def policy(plugin, handler):
        return ReceiverPolicy(max_body_bytes=128)

    async def secret(plugin, name):
        return await config.secrets(plugin, manifest).read(name)

    hooks = PluginWebhooks(
        IngressHost(sessions, capacity(), registry, runtime, lambda call: call),
        secret=secret,
        policy=policy,
        grants=grants,
    )
    state = PluginStateStore(sessions, ActivationPointers(tmp_path / "pointers"))
    management = PluginManagement(
        None,
        SimpleNamespace(state=state, configuration=config, safe_mode=False),
        ManagementPolicy(
            "0.3.0",
            receiver_deployment=lambda owner, handler: ReceiverDeployment(ENDPOINT, True, False),
        ),
        grants=grants,
    )
    settings = Settings(_env_file=None, app_ui_token=token_urlsafe(32))
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app(
        plugins=PluginAPI(
            management=management,
            extensions=PluginExtensions(
                webhooks=hooks,
                public_lookup=lambda endpoint: grant if endpoint == ENDPOINT else None,
            ),
        )
    )
    transport = httpx.ASGITransport(app=app)
    gesture = {"origin": LOCAL, "x-healthos-request": "1"}
    async with (
        httpx.AsyncClient(transport=transport, base_url=LOCAL, headers=gesture) as owner,
        httpx.AsyncClient(transport=transport) as phone,
    ):
        session = app.state.ui_sessions.issue()
        owner.cookies.set(COOKIE_NAME, session)
        secret_path = f"/api/plugins/{PLUGIN}/secrets/receiver_token/generate"
        issued = await owner.post(secret_path, json={})
        assert issued.status_code == 200, issued.text
        auth = {"authorization": "Bearer " + issued.json()["token"]}

        async def send():
            return await phone.post(ENDPOINT, headers=auth, content=b'{"sample":1}')

        assert (await send()).status_code in {400, 404}
        info = (await owner.get(BASE)).json()
        assert info["handler_enabled"] and info["token_present"]
        assert not info["granted"] and not info["ingress_verified"]
        confirmation = {"confirmation": info["confirmation"]}
        other = await phone.post(
            LOCAL + BASE + "/grant",
            json=confirmation,
            headers={**gesture, "cookie": f"{COOKIE_NAME}={app.state.ui_sessions.issue()}"},
        )
        assert other.status_code == 409 and (await send()).status_code in {400, 404}
        approved = await owner.post(BASE + "/grant", json=confirmation)
        assert approved.status_code == 200 and approved.json()["granted"]
        for _ in range(2):
            result = await send()
            assert result.status_code == 200 and result.json() == ZERO, result.text
            assert result.headers["cache-control"] == "no-store"
        assert len(delivered) == 1 and "authorization" not in delivered[0][1]
        assert (await owner.post(BASE + "/revoke", json={})).status_code == 200
        assert (await send()).status_code in {400, 404}
        assert (await owner.post(BASE + "/grant", json=confirmation)).status_code == 409
        assert not (await owner.get(BASE)).json()["granted"]
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(PluginWebhookDelivery)) == 1
        assert await db.scalar(select(func.count()).select_from(PluginPayload)) == 1
