import json
from dataclasses import replace

import pytest
from sqlalchemy import func, select
from test_plugin_archive import PLUGIN
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_imports import ZERO, chunks, host

from app.models.plugin_archive import (
    PluginImportOperation,
    PluginPayload,
    PluginRecord,
    PluginWebhookDelivery,
)
from app.services.operations.plugin_settings import ReceiverGrant
from app.services.providers.plugin_ingress import IngressError
from app.services.providers.plugin_webhooks import PluginWebhooks, ReceiverPolicy, SourceReplay

KEY = "a" * 48
AUTH = [(b"x-healthos-webhook-token", KEY.encode())]


class Controls:
    def __init__(self):
        self.key = KEY
        self.config = ReceiverPolicy()
        self.reads = 0

    async def secret(self, plugin, name):
        self.reads += 1
        return self.key

    async def policy(self, plugin, name):
        return self.config


async def stored(session, model):
    return await session.scalar(select(func.count()).select_from(model))


async def test_rotation_and_isolated_credentials_budgets_before_body_or_archive(
    archive_sessions, capacity
):
    calls = []

    async def cb(call, body):
        calls.append((dict(call.headers), body))
        return ZERO

    ctrl = Controls()
    ctrl.config = ReceiverPolicy(authorized_per_minute=1, unauthorized_per_minute=1)
    service = PluginWebhooks(
        host(archive_sessions, capacity(), receiver=cb), secret=ctrl.secret, policy=ctrl.policy
    )

    async def untouched():
        raise AssertionError("body read")
        yield b""

    async def refuse(headers, code, **kwargs):
        with pytest.raises(IngressError) as caught:
            await service.receive(PLUGIN, "inbox", headers, untouched(), **kwargs)
        assert caught.value.status_code == code

    await refuse(AUTH + AUTH, 401)
    await refuse([], 429)
    async with archive_sessions() as session:
        assert not await stored(session, PluginPayload)
    fields = AUTH + [(b"cookie", b"unavailable"), (b"automation-id", b"private metadata")]
    assert await service.receive(PLUGIN, "inbox", fields, chunks(b"{}")) == ZERO
    assert calls == [({"automation-id": "private metadata"}, b"{}")]
    await refuse(AUTH, 429)
    ctrl.key = "b" * 48
    ctrl.config = ReceiverPolicy(authorized_per_minute=3, unauthorized_per_minute=3)
    await refuse(AUTH, 401)
    next_auth = [(b"x-healthos-webhook-token", ctrl.key.encode())]
    assert await service.receive(PLUGIN, "inbox", next_auth, chunks(b"{}")) == ZERO
    assert len(calls) == 1
    ctrl.key = None
    await refuse(next_auth, 503)
    ctrl.config = ReceiverPolicy(enabled=False)
    await refuse(next_auth, 404)


async def test_lengths_public_grant_and_independent_header_contract(archive_sessions, capacity):
    async def cb(call, body):
        return ZERO

    ctrl = Controls()
    private = host(archive_sessions, capacity(), receiver=cb)
    service = PluginWebhooks(private, secret=ctrl.secret, policy=ctrl.policy)

    async def refuse(headers, status, body, **kwargs):
        with pytest.raises(IngressError) as caught:
            await service.receive(PLUGIN, "inbox", headers, body, **kwargs)
        assert caught.value.status_code == status

    async def uncalled():
        raise AssertionError("body read")
        yield b""

    await refuse(AUTH + [(b"content-length", b"129")], 413, uncalled())
    await refuse(AUTH + [(b"content-length", b"0"), (b"content-length", b"0")], 400, uncalled())
    await refuse(AUTH + [(b"content-length", b"9")], 400, chunks(b"123"))
    await refuse(AUTH, 413, chunks(b"a" * 100, b"b" * 29))
    grant = ReceiverGrant(PLUGIN, "inbox", "a" * 64, "b" * 64, "https://example.org/webhooks/inbox")
    await refuse(AUTH, 404, uncalled(), grant=grant)
    await refuse([(b"authorization", b"Bearer " + KEY.encode())], 401, uncalled())
    async with archive_sessions() as session:
        assert not await stored(session, PluginPayload)


async def test_committed_malformed_evidence_duplicates_and_retryable_callbacks(
    archive_sessions, capacity
):
    ctrl = Controls()
    runs = []

    async def cb(call, body):
        runs.append(body)
        receipt = await call.archive.append_payload(body, media_type="application/json")
        await call.archive.append_records(
            [{"kind": "quantity", "key": "example", "body": {"n": 1}, "payload_id": receipt.id}]
        )
        if body == b"once" and runs.count(body) == 1:
            raise RuntimeError("private parser note")
        if body != b"once":
            json.loads(body)
        return ZERO | {"records": 1, "new": 1}

    service = PluginWebhooks(
        host(archive_sessions, capacity(), receiver=cb), secret=ctrl.secret, policy=ctrl.policy
    )
    for _ in range(2):
        with pytest.raises(IngressError, match="^invalid_delivery$"):
            await service.receive(PLUGIN, "inbox", AUTH, chunks(b"ordinary malformed JSON"))
    with pytest.raises(IngressError, match="^delivery_incomplete$"):
        await service.receive(PLUGIN, "inbox", AUTH, chunks(b"once"))
    async with archive_sessions() as session:
        assert not await stored(session, PluginRecord)
    expected = ZERO | {"records": 1, "new": 1}
    for _ in range(2):
        assert await service.receive(PLUGIN, "inbox", AUTH, chunks(b"once")) == expected
    assert runs == [b"ordinary malformed JSON", b"once", b"once"]
    async with archive_sessions() as session:
        assert await stored(session, PluginPayload) == 2
        assert await stored(session, PluginImportOperation) == 2
        assert await stored(session, PluginRecord) == 1
        assert await stored(session, PluginWebhookDelivery) == 2
        assert (
            await session.scalar(select(PluginPayload.body).where(PluginPayload.body_size == 23))
        ) == b"ordinary malformed JSON"


async def test_fresh_source_ids_and_nonce_keys_are_bound_to_one_effect(archive_sessions, capacity):
    ctrl = Controls()
    ctrl.config = replace(ctrl.config, replay=SourceReplay(b"x-id", b"x-time", b"x-nonce", 30))
    seen = []

    async def cb(call, body):
        seen.append(body)
        return ZERO

    service = PluginWebhooks(
        host(archive_sessions, capacity(), receiver=cb),
        secret=ctrl.secret,
        policy=ctrl.policy,
        clock=lambda: 1000,
    )

    def headers(key, nonce, stamp=b"1000"):
        return AUTH + [(b"x-id", key), (b"x-nonce", nonce), (b"x-time", stamp)]

    with pytest.raises(IngressError, match="expired"):
        await service.receive(PLUGIN, "inbox", headers(b"a", b"one", b"700"), chunks(b"data"))
    for _ in range(2):
        assert (
            await service.receive(PLUGIN, "inbox", headers(b"a", b"one"), chunks(b"data")) == ZERO
        )
    with pytest.raises(IngressError, match="nonce_conflict"):
        await service.receive(PLUGIN, "inbox", headers(b"b", b"one"), chunks(b"data"))
    with pytest.raises(IngressError, match="delivery_conflict"):
        await service.receive(PLUGIN, "inbox", headers(b"a", b"two"), chunks(b"new"))
    assert seen == [b"data"]


async def test_public_grant_checks_active_descriptor_and_rereads_dedicated_file(
    tmp_path, archive_sessions, capacity
):
    from app.services.operations.plugin_settings import (
        PrivateSecrets,
        receiver_grant,
        secret_filename,
    )

    async def cb(call, body):
        assert not call.headers
        return ZERO

    h = host(archive_sessions, capacity(), receiver=cb, public=True)
    descriptor = h.registry.snapshot()[PLUGIN].receivers[0]
    grant = receiver_grant(
        PLUGIN, "d" * 64, dict(descriptor), "https://example.org/webhooks/example"
    )

    class Grants:
        enabled = True

        async def allows(self, request, *, handler_enabled):
            return self.enabled and handler_enabled and request == grant

    root = tmp_path / "secrets"
    root.mkdir(mode=0o700)
    path = root / secret_filename(PLUGIN, "receiver_token")

    def change(value):
        path.touch(mode=0o600)
        path.write_text(value)

    secrets = PrivateSecrets(root, PLUGIN, [{"name": "receiver_token", "min_length": 32}])

    async def read(plugin, secret):
        return await secrets.read(secret)

    grants = Grants()
    ctrl = Controls()
    service = PluginWebhooks(h, secret=read, policy=ctrl.policy, grants=grants)
    auth = [(b"authorization", b"Bearer " + KEY.encode())]

    async def stop():
        raise AssertionError("read before admission")
        yield b""

    for body, code in (("", 503), ("short", 503), (KEY + "other", 401)):
        change(body)
        with pytest.raises(IngressError) as error:
            await service.receive(PLUGIN, "inbox", auth, stop(), grant=grant)
        assert error.value.status_code == code
    change(KEY)
    for wrong in (AUTH, auth + auth):
        with pytest.raises(IngressError, match="invalid_credentials"):
            await service.receive(PLUGIN, "inbox", wrong, stop(), grant=grant)
    assert await service.receive(PLUGIN, "inbox", auth, chunks(b"{}"), grant=grant) == ZERO
    grants.enabled = False
    with pytest.raises(IngressError, match="handler_unavailable"):
        await service.receive(PLUGIN, "inbox", auth, stop(), grant=grant)


async def test_receiver_media_policy_limits_declared_body_before_read(archive_sessions, capacity):
    from sqlalchemy.exc import OperationalError

    async def cb(call, body):
        return ZERO

    async def unread():
        raise AssertionError("unexpected read")
        yield b""

    ctrl = Controls()
    ctrl.config = ReceiverPolicy(
        max_body_bytes=5, media_types=("application/json",), allow_missing_media=False
    )
    service = PluginWebhooks(
        host(archive_sessions, capacity(), receiver=cb), secret=ctrl.secret, policy=ctrl.policy
    )
    for headers, code in (
        ([], 415),
        ([(b"content-type", b"text/xml")], 415),
        ([(b"content-length", b"6")], 413),
        ([(b"content-length", b"1"), (b"transfer-encoding", b"chunked")], 400),
    ):
        with pytest.raises(IngressError) as error:
            await service.receive(PLUGIN, "inbox", AUTH + headers, unread())
        assert error.value.status_code == code
    assert (
        await service.receive(
            PLUGIN, "inbox", AUTH + [(b"content-type", b"application/json")], chunks(b"{}")
        )
        == ZERO
    )

    async def unavailable(*args):
        raise OperationalError(
            "private statement", {"private": "value"}, Exception("private backend error")
        )

    service.capture = unavailable
    with pytest.raises(IngressError, match="^ingress_unavailable$") as error:
        await service.receive(
            PLUGIN, "inbox", AUTH + [(b"content-type", b"application/json")], chunks(b"{}")
        )
    assert error.value.__suppress_context__
