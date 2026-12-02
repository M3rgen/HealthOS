"""Operator settings, value-free file secrets and explicit receiver admission."""

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.plugin_manifest import validate_settings
from app.core.plugin_types import PublicReceiver
from app.core.plugin_validation import PluginValidationError
from app.db.base import Base
from app.models.plugins import InstalledPlugin, PluginAudit, PluginSettings, PluginVersion
from app.services.operations import plugin_settings
from app.services.operations.plugin_settings import (
    GRANT_FILE,
    PluginConfiguration,
    PluginSettingsError,
    ReceiverGrants,
    SecretWrite,
    receiver_endpoint,
    receiver_grant,
    receiver_owner,
)

PLUGIN = "example.hook"
PLUGIN_RECEIVER_PATH = "/webhooks/example-hook"
ACTOR = "operator"
TOKEN = "synthetic-receiver-token-for-test-only"
DESCRIPTOR: PublicReceiver = {
    "handler": "ingest",
    "method": "POST",
    "path": PLUGIN_RECEIVER_PATH,
    "secret": "receiver_token",
    "max_body_bytes": 33554432,
    "requests_per_minute": 30,
}
EXAMPLE = Path(__file__).resolve().parents[1] / "docs/plugins/examples/manifest-receiver.json"
SETTINGS_SCHEMA = json.loads(EXAMPLE.read_text(encoding="utf-8"))["settings_schema"]
MANIFEST = {
    "settings_schema": SETTINGS_SCHEMA,
    "secrets": [
        {"name": "receiver_token", "title": {"tr": "Belirteç", "en": "Token"}, "min_length": 32}
    ],
    "public_receivers": [DESCRIPTOR],
}
SECRET = "receiver_token"
ENDPOINT = "https://receiver.example" + PLUGIN_RECEIVER_PATH
PUBLISHER = {
    "owner_id": 17,
    "repository_id": 42,
    "repository": "https://github.com/example/health-source",
}
ORIGIN = "off"


@pytest.fixture
async def configuration(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'settings.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as session:
        session.add(InstalledPlugin(id=PLUGIN, registry_identity=ORIGIN, state="disabled"))
    try:
        yield sessions, PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache")
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("setting", "default", "low", "high"),
    [
        ("receiver_max_body_bytes", 33_554_432, 1_048_576, 268_435_456),
        ("receiver_requests_per_minute", 30, 1, 1_000),
    ],
)
def test_receiver_integer_defaults_and_bounds(setting, default, low, high):
    assert validate_settings(SETTINGS_SCHEMA, {})[setting] == default
    for boundary in (low, high):
        assert validate_settings(SETTINGS_SCHEMA, {setting: boundary})[setting] == boundary
    for invalid in (low - 1, high + 1, True):
        with pytest.raises(PluginValidationError):
            validate_settings(SETTINGS_SCHEMA, {setting: invalid})


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "http://receiver.example",
        "https://receiver.example",
        "https://receiver.example/",
        "https://receiver.example/webhooks/example-hook?",
        "https://receiver.example/webhooks/example-hook#",
        "https://:password" + "@" + "receiver.example/webhooks/example-hook",
        "https://receiver.example/webhooks/example%2Dhook",
        "https://receiver.local/webhooks/example-hook",
        "https://" + ".".join(("0x7f", "0x1")) + PLUGIN_RECEIVER_PATH,
        "https://receiver.example:0/webhooks/example-hook",
    ],
)
def test_invalid_public_endpoint(invalid):
    with pytest.raises(PluginSettingsError, match="invalid_receiver_endpoint"):
        receiver_endpoint(invalid, path=PLUGIN_RECEIVER_PATH)


def test_endpoint_is_normalized_without_aliasing_its_path():
    assert (
        receiver_endpoint(
            "https://Receiver.Example:443" + PLUGIN_RECEIVER_PATH, path=PLUGIN_RECEIVER_PATH
        )
        == "https://receiver.example" + PLUGIN_RECEIVER_PATH
    )


async def test_write_only_secrets_defaults_presence_and_rotation(configuration):
    sessions, config = configuration
    response = await config.read(PLUGIN, MANIFEST)
    assert response["values"]["receiver_enabled"] is False
    assert response["secrets_present"] == {SECRET: False}
    assert (await config.requirements(PLUGIN, MANIFEST, {})).ready
    required = {
        **MANIFEST,
        "secrets": [{**MANIFEST["secrets"][0], "required_for_activation": True}],
    }
    assert (await config.requirements(PLUGIN, required, {})).missing_secrets == (SECRET,)
    assert (
        await config.write(PLUGIN, MANIFEST, {"receiver_enabled": True}, actor_category=ACTOR) == 1
    )
    secrets = config.secrets(PLUGIN, MANIFEST)
    assert await secrets.read(SECRET) is None
    with pytest.raises(PluginSettingsError, match="secret_unavailable"):
        await config.set_secret(
            PLUGIN, MANIFEST, SECRET, SecretWrite("short"), actor_category=ACTOR
        )
    await config.set_secret(PLUGIN, MANIFEST, SECRET, SecretWrite(TOKEN), actor_category=ACTOR)
    with pytest.raises(PluginSettingsError, match="secret_already_set"):
        await config.set_secret(PLUGIN, MANIFEST, SECRET, SecretWrite(TOKEN), actor_category=ACTOR)
    assert await secrets.read(SECRET) == TOKEN
    assert (await config.requirements(PLUGIN, required, {})).ready
    await config.set_secret(
        PLUGIN, MANIFEST, SECRET, SecretWrite(TOKEN + "-rotated", rotate=True), actor_category=ACTOR
    )
    assert await secrets.read(SECRET) == TOKEN + "-rotated"
    result = await config.read(PLUGIN, MANIFEST)
    assert result["secrets_present"] == {SECRET: True}
    assert TOKEN not in repr(result)
    assert config.secret_root.stat().st_mode & 0o777 == 0o700
    assert (config.secret_root / f"{PLUGIN}.{SECRET}").stat().st_mode & 0o777 == 0o600
    async with sessions() as session:
        audits = list(await session.scalars(select(PluginAudit)))
        assert {row.action for row in audits} == {"settings", "secret_set", "secret_rotate"}
        assert all(TOKEN not in repr(row.__dict__) for row in audits)
        assert SECRET not in (await session.get(PluginSettings, PLUGIN)).values


async def test_legacy_binding_validates_path_and_detects_atomic_rotation(configuration, tmp_path):
    _, config = configuration
    original = tmp_path.resolve() / "legacy-token"
    original.write_text("short")
    original.chmod(0o600)
    with pytest.raises(PluginSettingsError, match="secret_unavailable"):
        await config.adopt_secret(PLUGIN, MANIFEST, SECRET, original, actor_category=ACTOR)
    original.write_text(TOKEN + "\n")
    original.chmod(0o000)
    with pytest.raises(PluginSettingsError, match="secret_unavailable"):
        await config.adopt_secret(PLUGIN, MANIFEST, SECRET, original, actor_category=ACTOR)
    original.chmod(0o600)
    alias = original.with_name("alias")
    alias.symlink_to(original)
    with pytest.raises(PluginSettingsError, match="secret_unavailable"):
        await config.adopt_secret(PLUGIN, MANIFEST, SECRET, alias, actor_category=ACTOR)
    await config.adopt_secret(PLUGIN, MANIFEST, SECRET, original, actor_category=ACTOR)
    secrets = config.secrets(PLUGIN, MANIFEST)
    assert await secrets.read(SECRET) == TOKEN
    successor = alias.with_name("successor")
    successor.write_text(TOKEN + "-next\n")
    successor.chmod(0o600)
    os.replace(successor, original)
    assert await secrets.read(SECRET) == TOKEN + "-next"
    await config.remove_secret(PLUGIN, MANIFEST, SECRET, actor_category=ACTOR)
    assert await secrets.read(SECRET) is None
    assert original.read_text() == TOKEN + "-next\n"


async def set_release(sessions, version, descriptor):
    async with sessions.begin() as session:
        plugin = await session.get(InstalledPlugin, PLUGIN)
        before = plugin.current_version
        plugin.state, plugin.enabled, plugin.current_version = "active", True, version
        session.add(
            PluginVersion(
                plugin_id=PLUGIN,
                version=version,
                repository=PUBLISHER["repository"],
                tag=f"v{version}",
                commit="c" * 40,
                archive_sha256="a" * 64,
                manifest_sha256="b" * 64,
                manifest={"public_receivers": [descriptor]},
                migrations=[],
                publisher=PUBLISHER,
                directory_generation=1,
                checker_version="1",
                previous_version=before,
            )
        )


async def test_grant_inventory_defaults_adoption_changed_descriptor_and_revoke(
    configuration, tmp_path
):
    sessions, config = configuration
    root = tmp_path / "state"
    grants = ReceiverGrants(sessions, root)
    await grants.initialize()
    assert json.loads((root / GRANT_FILE).read_text()) == {}
    endpoint = receiver_grant(PLUGIN, receiver_owner(ORIGIN, PUBLISHER), DESCRIPTOR, ENDPOINT)
    assert not await grants.allows(endpoint, handler_enabled=True)
    await set_release(sessions, "1.0.0", DESCRIPTOR)
    legacy_file = tmp_path.resolve() / "legacy-token"
    legacy_file.write_text(TOKEN)
    legacy_file.chmod(0o600)
    await config.adopt_secret(PLUGIN, MANIFEST, SECRET, legacy_file, actor_category=ACTOR)
    assert not await grants.allows(endpoint, handler_enabled=True)
    await grants.grant(endpoint, actor_category=ACTOR)
    reopened = ReceiverGrants(sessions, root)
    assert await reopened.allows(endpoint, handler_enabled=True)
    # The grant file may be ahead of SQL after a crash before commit.
    state_file = root / GRANT_FILE
    inventory = json.loads(state_file.read_text())
    next(iter(inventory.values()))["audit_id"] = "uncommitted"
    state_file.write_text(json.dumps(inventory))
    assert not await reopened.allows(endpoint, handler_enabled=True)
    await grants.grant(endpoint, actor_category=ACTOR)
    assert not await reopened.allows(endpoint, handler_enabled=False)
    alternative = replace(endpoint, endpoint="https://alternate.example" + PLUGIN_RECEIVER_PATH)
    assert not await reopened.allows(alternative, handler_enabled=True)
    original_grant = state_file.read_bytes()
    await reopened.revoke(PLUGIN, "ingest", actor_category=ACTOR)
    assert not await grants.allows(endpoint, handler_enabled=True)
    state_file.write_bytes(original_grant)
    assert not await grants.allows(endpoint, handler_enabled=True)
    await grants.grant(endpoint, actor_category=ACTOR)
    new_grant = state_file.read_bytes()
    state_file.write_bytes(original_grant)
    assert not await grants.allows(endpoint, handler_enabled=True)
    state_file.write_bytes(new_grant)
    assert await grants.allows(endpoint, handler_enabled=True)
    changed: PublicReceiver = {**DESCRIPTOR, "requests_per_minute": 9}
    await set_release(sessions, "1.1.0", changed)
    assert not await grants.allows(endpoint, handler_enabled=True)
    next_endpoint = receiver_grant(PLUGIN, endpoint.owner, changed, ENDPOINT)
    assert not await grants.allows(next_endpoint, handler_enabled=True)
    audit = await config.read(PLUGIN, MANIFEST)
    assert "grants" not in audit
    async with sessions() as session:
        rows = list(await session.scalars(select(PluginAudit)))
        assert any(row.action == "receiver_revoke" for row in rows)
        assert all(
            TOKEN not in repr(row.__dict__) and ENDPOINT not in repr(row.__dict__) for row in rows
        )


async def test_remove_retains_configuration_until_confirmed_purge(configuration, tmp_path):
    sessions, config = configuration
    await config.write(PLUGIN, MANIFEST, {"receiver_enabled": True}, actor_category=ACTOR)
    await config.set_secret(PLUGIN, MANIFEST, SECRET, SecretWrite(TOKEN), actor_category=ACTOR)
    interrupted = config.secret_root / f".{PLUGIN}.{SECRET}.{'a' * 32}.tmp"
    interrupted.write_text(TOKEN)
    cache = config.cache_root / PLUGIN
    config.cache_root.mkdir(mode=0o700)
    cache.mkdir(mode=0o700)
    (cache / "derived-cache").touch()
    outside = tmp_path / "external-evidence"
    outside.touch()
    (cache / "bound-link").symlink_to(outside)
    with pytest.raises(PluginSettingsError, match="purge_requires_removed_plugin"):
        await config.preview_purge(PLUGIN)
    async with sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).state = "removed"
    assert (await config.read(PLUGIN, MANIFEST))["secrets_present"] == {SECRET: True}
    inventory = await config.preview_purge(PLUGIN)
    assert inventory.cache_entries == 2 and inventory.secret_keys == (SECRET,)
    with pytest.raises(PluginSettingsError, match="purge_confirmation_changed"):
        await config.purge(
            PLUGIN, confirmed=replace(inventory, cache_entries=0), actor_category=ACTOR
        )
    await config.purge(PLUGIN, confirmed=inventory, actor_category=ACTOR)
    assert outside.exists() and not cache.exists()
    assert not interrupted.exists()
    assert (await config.read(PLUGIN, MANIFEST))["secrets_present"] == {SECRET: False}
    async with sessions() as session:
        assert (await session.get(InstalledPlugin, PLUGIN)).state == "removed"
        audit = list(await session.scalars(select(PluginAudit)))
        assert {row.result for row in audit if row.action == "purge"} == {"attempt", "succeeded"}
        assert len(audit) == 5


class Interrupted(RuntimeError):
    pass


def crash_before_result(monkeypatch):
    original = plugin_settings.mutation_audit

    def interrupt(session, scope, mutation, result, **options):
        if result == "succeeded":
            raise Interrupted
        return original(session, scope, mutation, result, **options)

    monkeypatch.setattr(plugin_settings, "mutation_audit", interrupt)


async def test_secret_audit_is_reconciled_once_after_mutation(configuration, monkeypatch):
    sessions, config = configuration
    crash_before_result(monkeypatch)
    with pytest.raises(Interrupted):
        await config.set_secret(PLUGIN, MANIFEST, SECRET, SecretWrite(TOKEN), actor_category=ACTOR)
    async with sessions() as session:
        assert [(row.action, row.result) for row in await session.scalars(select(PluginAudit))] == [
            ("secret_set", "attempt")
        ]
    assert await config.secrets(PLUGIN, MANIFEST).read(SECRET) == TOKEN
    reopened = PluginConfiguration(sessions, config.secret_root, config.cache_root)
    await reopened.reconcile_pending()
    await reopened.reconcile_pending()
    async with sessions() as session:
        audit = list(await session.scalars(select(PluginAudit)))
        assert [(row.action, row.result) for row in audit] == [
            ("secret_set", "attempt"),
            ("secret_set", "succeeded"),
        ]
        assert all(
            TOKEN not in repr(row.__dict__) and row.changed_keys == [SECRET] for row in audit
        )


async def test_purge_confirmation_binds_plugin_secret_and_cache_contents(configuration):
    sessions, config = configuration
    other = "example.other"
    await config.set_secret(PLUGIN, MANIFEST, SECRET, SecretWrite(TOKEN), actor_category=ACTOR)
    cache = config.cache_root / PLUGIN
    config.cache_root.mkdir(mode=0o700)
    cache.mkdir(mode=0o700)
    item = cache / "derived"
    item.write_text("one")
    async with sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).state = "removed"
        session.add(InstalledPlugin(id=other, registry_identity=ORIGIN, state="removed"))
    confirmed = await config.preview_purge(PLUGIN)
    with pytest.raises(PluginSettingsError, match="purge_confirmation_changed"):
        await config.purge(other, confirmed=confirmed, actor_category=ACTOR)
    await config.set_secret(
        PLUGIN, MANIFEST, SECRET, SecretWrite(TOKEN + "-rotated", True), actor_category=ACTOR
    )
    with pytest.raises(PluginSettingsError, match="purge_confirmation_changed"):
        await config.purge(PLUGIN, confirmed=confirmed, actor_category=ACTOR)
    confirmed = await config.preview_purge(PLUGIN)
    item.write_text("two")
    assert (await config.preview_purge(PLUGIN)).cache_entries == confirmed.cache_entries
    with pytest.raises(PluginSettingsError, match="purge_confirmation_changed"):
        await config.purge(PLUGIN, confirmed=confirmed, actor_category=ACTOR)
    assert item.read_text() == "two"
    assert await config.secrets(PLUGIN, MANIFEST).read(SECRET) == TOKEN + "-rotated"


async def test_partial_purge_resumes_from_durable_intent(configuration, monkeypatch):
    sessions, config = configuration
    await config.write(PLUGIN, MANIFEST, {"receiver_enabled": True}, actor_category=ACTOR)
    await config.set_secret(PLUGIN, MANIFEST, SECRET, SecretWrite(TOKEN), actor_category=ACTOR)
    config.cache_root.mkdir(mode=0o700)
    cache = config.cache_root / PLUGIN
    cache.mkdir(mode=0o700)
    (cache / "derived").touch()
    async with sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).state = "removed"
    preview = await config.preview_purge(PLUGIN)
    original = plugin_settings.PrivateSecrets.remove_retained

    def interrupt(secrets, name):
        original(secrets, name)
        raise Interrupted

    with monkeypatch.context() as crash:
        crash.setattr(plugin_settings.PrivateSecrets, "remove_retained", interrupt)
        with pytest.raises(Interrupted):
            await config.purge(PLUGIN, confirmed=preview, actor_category=ACTOR)
    assert not cache.exists()
    async with sessions() as session:
        assert await session.get(PluginSettings, PLUGIN) is not None
        assert (
            await session.scalars(select(PluginAudit).filter_by(action="purge"))
        ).one().result == "attempt"
    reopened = PluginConfiguration(sessions, config.secret_root, config.cache_root)
    await reopened.write(PLUGIN, MANIFEST, {"receiver_enabled": False}, actor_category=ACTOR)
    await reopened.reconcile_pending()
    async with sessions() as session:
        row = await session.get(PluginSettings, PLUGIN)
        assert row is not None and row.generation == 1 and row.values["receiver_enabled"] is False
        audit = list(await session.scalars(select(PluginAudit).filter_by(action="purge")))
        assert sorted(row.result for row in audit) == ["attempt", "succeeded"]


async def test_purge_confirmation_invalidated_when_adopted_secret_rotates(configuration, tmp_path):
    sessions, config = configuration
    source = tmp_path.resolve() / "external-secret"
    source.write_text(TOKEN)
    source.chmod(0o600)
    await config.adopt_secret(PLUGIN, MANIFEST, SECRET, source, actor_category=ACTOR)
    async with sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).state = "removed"
    confirmed = await config.preview_purge(PLUGIN)
    successor = source.with_name("successor")
    successor.write_text(TOKEN + "-next")
    successor.chmod(0o600)
    os.replace(successor, source)
    with pytest.raises(PluginSettingsError, match="purge_confirmation_changed"):
        await config.purge(PLUGIN, confirmed=confirmed, actor_category=ACTOR)
    assert await config.secrets(PLUGIN, MANIFEST).read(SECRET) == TOKEN + "-next"


async def test_grant_commitment_binds_current_endpoint_and_requires_legacy_reauthorization(
    configuration, tmp_path
):
    sessions, _ = configuration
    await set_release(sessions, "1.0.0", DESCRIPTOR)
    root = tmp_path / "state"
    grants = ReceiverGrants(sessions, root)
    request = receiver_grant(PLUGIN, receiver_owner(ORIGIN, PUBLISHER), DESCRIPTOR, ENDPOINT)
    await grants.grant(request, actor_category=ACTOR)
    grant_file = root / GRANT_FILE
    inventory = json.loads(grant_file.read_text())
    evidence = inventory[plugin_settings.grant_key(request)]
    async with sessions() as session:
        row = await session.get(PluginAudit, evidence["audit_id"])
        assert row is not None and row.grant_sha256 == plugin_settings.grant_digest(
            request, evidence["epoch"]
        )
    # A second endpoint for the same descriptor requires its own operator decision.
    alternative = replace(request, endpoint="https://alternate.example" + PLUGIN_RECEIVER_PATH)
    evidence["grant"]["endpoint"] = alternative.endpoint
    grant_file.write_text(json.dumps(inventory))
    assert not await grants.allows(alternative, handler_enabled=True)

    # Recreate a pre-0044 audit+file pair. Its identity still agrees, but it lacks a digest.
    evidence["grant"]["endpoint"] = request.endpoint
    async with sessions.begin() as session:
        previous_id = evidence["audit_id"]
        audit_id = previous_id[:24] + f"{int(previous_id[24:], 16) + 1:012x}"
        session.add(
            PluginAudit(
                id=audit_id,
                plugin_id=PLUGIN,
                actor_category=ACTOR,
                action="receiver_grant",
                result="succeeded",
                changed_keys=[request.handler],
            )
        )
        evidence["audit_id"] = audit_id
    grant_file.write_text(json.dumps(inventory))
    assert not await grants.allows(request, handler_enabled=True)
    await grants.grant(request, actor_category=ACTOR)
    assert await grants.allows(request, handler_enabled=True)
