"""Install/update configuration is selected by durable release, independently of worker lifetime."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from test_plugin_state import PLUGIN, activate_release, next_release, seed_catalog
from test_plugin_state import storage as storage

from app.core.plugin_manifest import read_manifest
from app.core.plugin_types import Candidate, CandidateHandle, ManifestDigest
from app.models.plugins import InstalledPlugin, PluginAudit, PluginSettings
from app.services.operations.plugin_settings import (
    CandidateSetup,
    PluginConfiguration,
    PluginSettingsError,
    SecretWrite,
)
from app.services.operations.plugin_state import PluginStateStore
from app.services.operations.plugin_state_storage import digest


async def versioned(storage, tmp_path, *, adopted=False):
    sessions, pointers = storage
    state = PluginStateStore(sessions, pointers)
    config = PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache")
    req, release, raw = await seed_catalog(sessions)
    await activate_release(state, req, release, raw, boot=1)
    old = read_manifest(raw)
    await config.write(PLUGIN, old, {"days": 19}, actor_category="operator")
    if adopted:
        token = tmp_path.resolve() / "operator-source"
        token.write_text("old" * 11)
        token.chmod(0o600)
        await config.adopt_secret(PLUGIN, old, "receiver_token", token, actor_category="operator")
    else:
        await config.set_secret(
            PLUGIN, old, "receiver_token", SecretWrite("old" * 11), actor_category="operator"
        )
    req, release, raw = await next_release(sessions, req, "0.2.0", 30, "7")
    raw = raw.replace(b"maximum = 31", b"maximum = 10\ndefault = 5")
    req = replace(
        req, candidate=replace(req.candidate, manifest_digest=ManifestDigest(digest(raw)))
    )
    candidate = Candidate(
        CandidateHandle("first"), req.candidate, datetime.now(UTC) + timedelta(minutes=5)
    )
    return sessions, state, config, old, CandidateSetup(candidate, raw), req, release


async def admit(state, req, release, raw):
    lease = (await state.admit(req, boot_generation=3)).lease
    assert lease is not None
    await state.record_release(lease, release, raw, checker_version="1")
    return lease


async def test_failed_start_selects_predecessor_configuration_across_process_restart(
    storage, tmp_path
):
    sessions, state, config, old, proposal, req, release = await versioned(storage, tmp_path)
    current = read_manifest(proposal.manifest_bytes)
    assert (await config.read(proposal))["values"] == {"days": 5}
    await config.write(proposal, None, {"days": 8}, actor_category="operator")
    await config.set_secret(
        proposal,
        None,
        "receiver_token",
        SecretWrite("new" * 11, rotate=True),
        actor_category="operator",
    )
    other = replace(proposal, candidate=replace(proposal.candidate, handle=CandidateHandle("next")))
    assert (await config.read(other))["values"] == {"days": 5}
    assert (await config.read(PLUGIN, old))["values"] == {"days": 19}
    scope = await config.scope(proposal, None)
    prepared = await config.candidate_configuration(scope)
    lease = await admit(state, req, release, proposal.manifest_bytes)
    await config.promote_candidate(scope, prepared, lease)
    await state.mark_pending_restart(lease)
    await state.publish_pointer(lease)
    start = await state.recover(boot_generation=4)
    await state.begin_start(start)
    assert await state.restore_previous(start, "startup_failed")
    recovered = PluginConfiguration(sessions, config.secret_root, config.cache_root)
    assert (await recovered.read(PLUGIN, old))["values"] == {"days": 19}
    assert await recovered.secrets(PLUGIN, old).read("receiver_token") == "old" * 11
    assert (await recovered.read(PLUGIN, current))["values"] == {"days": 8}
    assert await recovered.secrets(PLUGIN, current).read("receiver_token") == "new" * 11
    async with sessions() as db:
        data = await db.get(PluginSettings, PLUGIN)
        assert "new" * 11 not in repr(data.values)
        assert "old" * 11 not in repr(list(await db.scalars(select(PluginAudit))))


async def test_late_live_edit_refuses_stale_candidate_without_replacing_inputs(storage, tmp_path):
    _, state, config, old, proposal, req, release = await versioned(storage, tmp_path)
    scope = await config.scope(proposal, None)
    before = await config.candidate_configuration(scope)
    await config.write(PLUGIN, old, {"days": 4}, actor_category="operator")
    lease = await admit(state, req, release, proposal.manifest_bytes)
    with pytest.raises(PluginSettingsError, match="configuration_inventory_changed"):
        await config.promote_candidate(scope, before, lease)
    assert (await config.read(PLUGIN, old))["values"] == {"days": 4}
    assert not list(config.secret_root.glob(".profile-*"))


async def test_readonly_adoption_remains_a_reference_and_purge_erases_only_managed_files(
    storage, tmp_path
):
    sessions, state, config, old, proposal, req, release = await versioned(
        storage, tmp_path, adopted=True
    )
    current = read_manifest(proposal.manifest_bytes)
    scope = await config.scope(proposal, None)
    prepared = await config.candidate_configuration(scope)
    lease = await admit(state, req, release, proposal.manifest_bytes)
    await config.promote_candidate(scope, prepared, lease)
    folder = (await config.scope(PLUGIN, current)).root
    source = tmp_path.resolve() / "operator-source"
    ref = folder / (PLUGIN + ".receiver_token.source")
    assert Path(ref.read_text()) == source and not (folder / (PLUGIN + ".receiver_token")).exists()
    source.write_text("rotated" * 5)
    assert await config.secrets(PLUGIN, current).read("receiver_token") == source.read_text()
    assert (await config.read(PLUGIN, current))["values"] == {"days": 5}
    async with sessions.begin() as db:
        plugin = await db.get(InstalledPlugin, PLUGIN)
        plugin.enabled, plugin.state = False, "removed"
    preview = await config.preview_purge(PLUGIN)
    assert preview.secret_keys == ("receiver_token",) and preview.setting_keys == ("days",)
    await config.purge(PLUGIN, confirmed=preview, actor_category="operator")
    assert not ref.exists() and source.read_text() == "rotated" * 5
    assert not (config.secret_root / (PLUGIN + ".receiver_token.source")).exists()


async def test_reinstall_inherits_its_profile_only_for_same_registry_and_reconciles_secret_audit(
    storage, tmp_path, monkeypatch
):
    from test_plugin_settings import Interrupted, crash_before_result

    sessions, state, config, _, proposal, req, release = await versioned(storage, tmp_path)
    current = read_manifest(proposal.manifest_bytes)
    await config.write(proposal, None, {"days": 4}, actor_category="operator")
    await config.set_secret(
        proposal,
        None,
        "receiver_token",
        SecretWrite("new" * 11, rotate=True),
        actor_category="operator",
    )
    scope = await config.scope(proposal, None)
    prepared = await config.candidate_configuration(scope)
    lease = await admit(state, req, release, proposal.manifest_bytes)
    await config.promote_candidate(scope, prepared, lease)
    await state.mark_pending_restart(lease)
    await state.publish_pointer(lease)
    start = await state.recover(boot_generation=4)
    await state.finish_ready(start, await state.begin_start(start))
    with monkeypatch.context() as patch:
        crash_before_result(patch)
        with pytest.raises(Interrupted):
            await config.set_secret(
                PLUGIN,
                current,
                "receiver_token",
                SecretWrite("rotated" * 5, rotate=True),
                actor_category="operator",
            )
    recovered = PluginConfiguration(sessions, config.secret_root, config.cache_root)
    await recovered.reconcile_pending()
    assert not list(config.secret_root.glob(".profile-*/*.intent"))
    assert await recovered.secrets(PLUGIN, current).read("receiver_token") == "rotated" * 5
    remove = await state.admit(
        replace(req, key="remove", action="remove", candidate=None), boot_generation=4
    )
    await state.mark_pending_restart(remove.lease)
    await state.publish_pointer(remove.lease)
    finish = await state.recover(boot_generation=5)
    await state.finish_ready(finish, await state.begin_start(finish))
    new = replace(proposal, candidate=replace(proposal.candidate, handle=CandidateHandle("again")))
    effective = await recovered.candidate_configuration(await recovered.scope(new, None))
    assert effective.predecessor is None and effective.values == {"days": 4}
    assert effective.presence == ("receiver_token",)
    foreign = replace(
        new,
        candidate=replace(
            new.candidate,
            identity=replace(new.candidate.identity, registry="https://other.example/index.json"),
        ),
    )
    with pytest.raises(PluginSettingsError, match="configuration_origin_changed"):
        await recovered.read(foreign)


async def test_failed_profile_commit_selects_no_orphan_capsule_and_explicit_purge_erases_it(
    storage, tmp_path, monkeypatch
):
    from app.services.operations import plugin_settings

    sessions, state, config, old, proposal, req, release = await versioned(storage, tmp_path)
    await config.set_secret(
        proposal,
        None,
        "receiver_token",
        SecretWrite("private" * 5, rotate=True),
        actor_category="operator",
    )
    scope = await config.scope(proposal, None)
    prepared = await config.candidate_configuration(scope)
    lease = await admit(state, req, release, proposal.manifest_bytes)

    def interrupted(*args, **kwargs):
        raise RuntimeError("synthetic commit interruption")

    with monkeypatch.context() as patch:
        patch.setattr(plugin_settings, "append_audit", interrupted)
        with pytest.raises(RuntimeError, match="synthetic commit interruption"):
            await config.promote_candidate(scope, prepared, lease)
    reopened = PluginConfiguration(sessions, config.secret_root, config.cache_root)
    assert await reopened.secrets(PLUGIN, old).read("receiver_token") == "old" * 11
    assert (
        await reopened.scope(PLUGIN, read_manifest(proposal.manifest_bytes))
    ).root == config.secret_root
    async with sessions.begin() as db:
        installed = await db.get(InstalledPlugin, PLUGIN)
        installed.enabled, installed.state = False, "removed"
    assert list(config.secret_root.glob(".profile-*/*.receiver_token"))
    await reopened.purge(
        PLUGIN, confirmed=await reopened.preview_purge(PLUGIN), actor_category="operator"
    )
    assert not list(config.secret_root.rglob("*.receiver_token"))


async def test_never_installed_candidate_cancel_and_expiry_release_only_their_draft_files(
    storage, tmp_path
):
    import json

    sessions, _ = storage
    req, _, raw = await seed_catalog(sessions)
    config = PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache")
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    scopes = []
    for handle in ("cancel", "expire", "keep"):
        setup = CandidateSetup(Candidate(CandidateHandle(handle), req.candidate, deadline), raw)
        await config.set_secret(
            setup, None, "receiver_token", SecretWrite("draft" * 7), actor_category="operator"
        )
        scope = await config.scope(setup, None)
        scopes.append((setup, scope))
    await config.discard_candidate(scopes[0][0])
    assert not scopes[0][1].root.exists()
    expiry = scopes[1][1].root / ".expiry"
    assert "draft" not in expiry.read_text()
    expiry.write_text(json.dumps([PLUGIN, 1]))
    fresh = PluginConfiguration(sessions, config.secret_root, config.cache_root)
    await fresh.reconcile_pending()
    assert not scopes[1][1].root.exists()
    assert (await fresh.read(scopes[2][0]))["secrets_present"] == {"receiver_token": True}
    async with sessions() as db:
        assert await db.get(InstalledPlugin, PLUGIN) is None


async def test_candidate_secret_override_observes_inherited_presence_and_owner_binding(
    storage, tmp_path
):
    _, _, config, old, proposal, _, _ = await versioned(storage, tmp_path, adopted=True)
    name = "receiver_token"
    with pytest.raises(PluginSettingsError, match="secret_already_set"):
        await config.generate_secret(proposal, None, name, actor_category="operator")
    with pytest.raises(PluginSettingsError, match="rotate_at_source"):
        await config.generate_secret(proposal, None, name, rotate=True, actor_category="operator")
    await config.remove_secret(PLUGIN, old, name, actor_category="operator")
    await config.set_secret(PLUGIN, old, name, SecretWrite("native" * 7), actor_category="operator")
    changed = await config.generate_secret(
        proposal, None, name, rotate=True, actor_category="operator"
    )
    staged = await config.candidate_configuration(await config.scope(proposal, None))
    assert staged.staged_secrets == {name: changed}
    assert await config.secrets(PLUGIN, old).read(name) == "native" * 7
    await config.remove_secret(proposal, None, name, actor_category="operator")
    assert (await config.read(proposal))["secrets_present"] == {name: True}


async def test_secret_literally_named_settings_is_distinct_from_candidate_metadata(
    storage, tmp_path
):
    sessions, _ = storage
    req, _, raw = await seed_catalog(sessions)
    raw = raw.replace(b'"receiver_token"', b'"settings"')
    identity = replace(req.candidate, manifest_digest=ManifestDigest(digest(raw)))
    setup = CandidateSetup(
        Candidate(
            CandidateHandle("named-settings"), identity, datetime.now(UTC) + timedelta(minutes=1)
        ),
        raw,
    )
    config = PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache")
    token = '{"generation":1,"values":{"ordinary":"private-fixture-only"}}'
    await config.set_secret(setup, None, "settings", SecretWrite(token), actor_category="operator")
    assert (await config.read(setup))["values"] == {}
    await config.write(setup, None, {"days": 3}, actor_category="operator")
    scope = await config.scope(setup, None)
    settings = await config.candidate_configuration(scope)
    assert settings.values == {"days": 3}
    assert settings.staged_secrets == {"settings": token}
    assert (scope.root / (PLUGIN + ".settings")).read_text() == token
    await config.discard_candidate(setup)
