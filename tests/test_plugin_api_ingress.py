"""Canonical public HTTP matching and first-body-read admission on an unpublished ASGI fixture."""

import json
from unittest.mock import AsyncMock

import httpx
from test_plugin_archive import capacity as capacity
from test_plugin_dispatch import application, client
from test_plugin_imports import ZERO
from test_plugin_registry import builder
from test_plugin_settings import (
    ACTOR,
    DESCRIPTOR,
    ENDPOINT,
    MANIFEST,
    ORIGIN,
    PLUGIN,
    PUBLISHER,
    SECRET,
    TOKEN,
    set_release,
)
from test_plugin_settings import configuration as configuration

import app.main as main
from app.api.plugin_api import PluginAPI
from app.api.plugin_dispatch import PluginExtensions
from app.api.plugin_webhooks import deliver_public, match_public_receiver, public_receiver
from app.core.config import Settings
from app.services.operations.plugin_registry import PluginRegistry
from app.services.operations.plugin_settings import ReceiverGrants, receiver_grant, receiver_owner
from app.services.providers.plugin_ingress import IngressHost
from app.services.providers.plugin_webhooks import PluginWebhooks, ReceiverPolicy
from app.services.synchronization.plugin_runtime import PluginRuntime


def scope(app, **overrides):
    path = b"/webhooks/example-hook"
    return (
        dict(
            type="http",
            method="POST",
            path=path.decode(),
            raw_path=path,
            query_string=b"",
            headers=[(b"host", b"receiver.example")],
            app=app,
        )
        | overrides
    )


def test_public_match_is_literal_and_ignores_forwarded_headers():
    endpoint = receiver_grant(PLUGIN, receiver_owner(ORIGIN, PUBLISHER), DESCRIPTOR, ENDPOINT)

    def lookup(url):
        return endpoint if url == ENDPOINT else None

    assert (
        match_public_receiver(scope(None, headers=[(b"host", b"RECEIVER.EXAMPLE:443")]), lookup)
        == endpoint
    )
    for change in [
        {"method": "GET"},
        {"type": "websocket"},
        {"query_string": b"a=1"},
        {"raw_path": b"/webhooks/%65xample-hook"},
        {"path": "/webhooks/example-hook/"},
        {"headers": [(b"host", b"receiver.example"), (b"host", b"receiver.example")]},
        {"headers": [(b"host", b"localhost"), (b"x-forwarded-host", b"receiver.example")]},
        {"headers": [(b"host", b"receiver.example:8443")]},
        {"headers": [(b"host", b"receiver.example"), (b"upgrade", b"websocket")]},
        {"headers": [(b"host", b"receiver.example"), (b"connection", b"keep-alive,\tUpgrade")]},
    ]:
        assert match_public_receiver(scope(None, **change), lookup) is None


async def test_phone_delivery_and_local_duplicate_credentials_before_receive(
    configuration, capacity, tmp_path, monkeypatch
):
    sessions, config = configuration
    path = tmp_path.resolve() / "receiver-token"
    path.write_text(TOKEN)
    path.chmod(0o600)
    await config.adopt_secret(PLUGIN, MANIFEST, SECRET, path, actor_category=ACTOR)
    await set_release(sessions, "0.1.0", DESCRIPTOR)
    grant = receiver_grant(PLUGIN, receiver_owner(ORIGIN, PUBLISHER), DESCRIPTOR, ENDPOINT)
    grants = ReceiverGrants(sessions, tmp_path / "grant-state")
    await grants.initialize()
    calls = []

    async def webhook(call, data):
        calls.append((data, dict(call.headers)))
        return ZERO

    published = builder(["webhooks"], receiver=True)
    published.context.webhooks.add(
        "ingest", webhook, secret=SECRET, max_body_bytes=33554432, requests_per_minute=30
    )
    reg = PluginRegistry()
    reg.publish(published.seal())
    runtime = PluginRuntime(reg.snapshot)

    async def policy(owner, handler):
        return ReceiverPolicy(max_body_bytes=64)

    async def secret(owner, name):
        return await config.secrets(owner, MANIFEST).read(name)

    hooks = PluginWebhooks(
        IngressHost(sessions, capacity(), reg, runtime, lambda call: call),
        secret=secret,
        policy=policy,
        grants=grants,
    )
    app = application(
        PluginExtensions(
            webhooks=hooks, public_lookup=lambda url: grant if url == ENDPOINT else None
        )
    )
    assert await public_receiver(scope(app)) is None
    await grants.grant(grant, actor_category=ACTOR)
    assert await public_receiver(scope(app)) == grant

    async def post(headers, body=b"", *, forbid=False):
        messages = []
        consumed = []

        async def receive():
            assert not forbid
            consumed.append(True)
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        request = scope(app, headers=scope(app)["headers"] + headers)
        await deliver_public(grant, request, receive, send)
        assert dict(messages[0]["headers"])[b"cache-control"] == b"no-store"
        return messages[0]["status"], json.loads(messages[1]["body"]), consumed

    auth = (b"authorization", b"Bearer " + TOKEN.encode())
    for headers in [
        [],
        [auth, auth],
        [(b"x-healthos-webhook-token", TOKEN.encode())],
        [(b"authorization", b"Bearer other-handler-secret")],
    ]:
        assert (await post(headers, forbid=True))[0] == 401
    assert (await post([auth, (b"content-length", b"65")], forbid=True))[0] == 413
    assert (await post([auth, (b"content-length", b"5")], b"day"))[0] == 400
    assert (await post([auth], b"x" * 65))[0] == 413
    assert (await post([auth], b"daily"))[:2] == (200, ZERO)
    assert (await post([auth], b"daily"))[:2] == (200, ZERO)
    assert calls == [(b"daily", {})]
    async with client(app) as api:
        local = f"/api/plugins/{PLUGIN}/webhooks/ingest"
        assert (
            await api.post(local, headers={"authorization": "Bearer " + TOKEN}, content=b"local")
        ).status_code == 401
        accepted = await api.post(
            local, headers={"x-healthos-webhook-token": TOKEN}, content=b"local"
        )
        assert accepted.status_code == 200 and accepted.json() == ZERO
    original_lookup = main.plugin_webhooks.lookup_public_receiver
    for login in (None, "synthetic-local-private-request-test-value"):
        settings = Settings(_env_file=None, app_ui_token=login)
        monkeypatch.setattr(main, "get_settings", lambda settings=settings: settings)
        lookup = AsyncMock(wraps=original_lookup)
        monkeypatch.setattr(main.plugin_webhooks, "lookup_public_receiver", lookup)
        mounted = main.create_app(plugins=PluginAPI(extensions=app.state.plugin_api.extensions))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mounted), base_url="https://receiver.example"
        ) as phone:
            accepted = await phone.post(
                "/webhooks/example-hook",
                headers={"authorization": "Bearer " + TOKEN},
                content=b"daily",
            )
            assert accepted.status_code == 200 and accepted.json() == ZERO
            lookup.assert_awaited_once()
            assert accepted.headers["cache-control"] == "no-store"
            assert accepted.headers["x-content-type-options"] == "nosniff"
            assert (
                "content-security-policy" in accepted.headers
                and "set-cookie" not in accepted.headers
            )
            assert (await phone.get(f"/api/plugins/{PLUGIN}/receiver-status")).status_code >= 400
    await grants.revoke(PLUGIN, "ingest", actor_category=ACTOR)
    assert await public_receiver(scope(app)) is None
    assert (await post([auth], forbid=True))[0] == 404
