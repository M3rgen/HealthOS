"""Settings scopes, draft cleanup, purge confirmation and receiver grant refusals."""

import json
import os
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_plugin_settings import (
    ACTOR,
    DESCRIPTOR,
    ENDPOINT,
    MANIFEST,
    ORIGIN,
    PLUGIN,
    PUBLISHER,
    configuration,  # noqa: F401  (shared fixture)
    set_release,
)

from app.core.plugin_types import Candidate, CandidateIdentity, PluginStateError
from app.models.plugins import InstalledPlugin, PluginAudit, PluginSettings
from app.services.operations import plugin_settings
from app.services.operations.plugin_activation_records import AuditDetails, append_audit
from app.services.operations.plugin_configuration_files import (
    PROFILE_KEY,
    CandidateConfiguration,
    CandidateSetup,
    ConfigurationScope,
    Mutation,
    draft_name,
    release_key,
)
from app.services.operations.plugin_settings import (
    PluginSettingsError,
    ReceiverGrant,
    ReceiverGrants,
    grant_decision_prefix,
    matches_release,
    receiver_grant,
    receiver_owner,
    validate_mutation_attempt,
)
from app.services.operations.plugin_state_storage import atomic_file, private_directory

VERSIONED = {**MANIFEST, "id": PLUGIN, "version": "1.0.0"}
OWNER = receiver_owner(ORIGIN, PUBLISHER)


def setup_for(expires_at, plugin_id=PLUGIN):
    identity = CandidateIdentity(
        "operator",
        "session",
        ORIGIN,
        1,
        "d" * 64,
        plugin_id,
        "1.0.0",
        "c" * 40,
        "a" * 64,
        "b" * 64,
    )
    return CandidateSetup(Candidate("handle", identity, expires_at), b"")


def empty_configuration():
    return CandidateConfiguration({}, (), {}, {}, 0, None, None, 0, "stamp")


async def test_settings_for_unknown_plugin_are_refused(configuration):  # noqa: F811
    _, config = configuration
    with pytest.raises(PluginSettingsError, match="^plugin_not_installed$"):
        await config.write("example.absent", MANIFEST, {}, actor_category=ACTOR)


async def test_installed_scope_requires_a_manifest(configuration):  # noqa: F811
    _, config = configuration
    with pytest.raises(PluginSettingsError, match="^configuration_manifest_required$"):
        await config.read(PLUGIN)


async def test_expired_or_manifest_bound_candidate_scope_is_refused(configuration):  # noqa: F811
    _, config = configuration
    expired = setup_for(datetime.now(UTC) - timedelta(seconds=1))
    with pytest.raises(PluginSettingsError, match="^invalid_configuration_candidate$"):
        await config.read(expired)
    current = setup_for(datetime.now(UTC) + timedelta(minutes=5))
    with pytest.raises(PluginSettingsError, match="^invalid_configuration_candidate$"):
        await config.scope(current, MANIFEST)


async def test_candidate_scope_refuses_plugin_from_another_registry(configuration):  # noqa: F811
    sessions, config = configuration
    async with sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).registry_identity = "other-registry"
    with pytest.raises(PluginSettingsError, match="^configuration_origin_changed$"):
        await config.scope(setup_for(datetime.now(UTC) + timedelta(minutes=5)), None)


async def test_candidate_only_operations_refuse_installed_scopes(configuration, tmp_path):  # noqa: F811
    _, config = configuration
    installed = ConfigurationScope(PLUGIN, VERSIONED, tmp_path / "secrets")
    with pytest.raises(PluginSettingsError, match="^invalid_configuration_candidate$"):
        await config.candidate_configuration(installed)
    lease = SimpleNamespace(plugin_id=PLUGIN)
    with pytest.raises(PluginSettingsError, match="^invalid_configuration_candidate$"):
        await config.promote_candidate(installed, empty_configuration(), lease)
    unversioned = ConfigurationScope(PLUGIN, MANIFEST, tmp_path / "secrets", candidate={})
    with pytest.raises(PluginSettingsError, match="^invalid_configuration_candidate$"):
        await config.promote_candidate(unversioned, empty_configuration(), lease)
    other = SimpleNamespace(plugin_id="example.other")
    with pytest.raises(PluginSettingsError, match="^invalid_configuration_candidate$"):
        await config.promote_candidate(
            ConfigurationScope(PLUGIN, VERSIONED, tmp_path, candidate={}),
            empty_configuration(),
            other,
        )


async def test_unchanged_settings_keep_generation_and_audit(configuration):  # noqa: F811
    sessions, config = configuration
    values = {"receiver_enabled": True}
    assert await config.write(PLUGIN, MANIFEST, values, actor_category=ACTOR) == 1
    assert await config.write(PLUGIN, MANIFEST, values, actor_category=ACTOR) == 1
    async with sessions() as session:
        audits = list(await session.scalars(select(PluginAudit)))
    assert [row.action for row in audits] == ["settings"]


async def test_settings_write_updates_selected_release_profile(configuration):  # noqa: F811
    sessions, config = configuration
    capsule = "a" * 32
    folder = config.secret_root / f".profile-{PLUGIN}-{capsule}"
    folder.mkdir(mode=0o700, parents=True)
    config.secret_root.chmod(0o700)
    key = release_key(VERSIONED)
    async with sessions.begin() as session:
        session.add(
            PluginSettings(
                plugin_id=PLUGIN,
                schema_version=1,
                generation=3,
                values={
                    "legacy": 1,
                    PROFILE_KEY: {key: {"values": {"receiver_enabled": False}, "capsule": capsule}},
                },
            )
        )
    generation = await config.write(
        PLUGIN, VERSIONED, {"receiver_enabled": True}, actor_category=ACTOR
    )
    assert generation == 4
    async with sessions() as session:
        row = await session.get(PluginSettings, PLUGIN)
    assert row.values["legacy"] == 1
    assert row.values[PROFILE_KEY][key]["capsule"] == capsule
    assert row.values[PROFILE_KEY][key]["values"]["receiver_enabled"] is True
    assert (await config.read(PLUGIN, VERSIONED))["values"]["receiver_enabled"] is True


async def test_settings_for_other_installed_version_are_refused(configuration):  # noqa: F811
    sessions, config = configuration
    async with sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).current_version = "2.0.0"
    with pytest.raises(PluginSettingsError, match="^configuration_inventory_changed$"):
        await config.write(PLUGIN, VERSIONED, {"receiver_enabled": True}, actor_category=ACTOR)
    async with sessions() as session:
        assert await session.get(PluginSettings, PLUGIN) is None


async def test_discarding_absent_draft_is_a_no_op(configuration):  # noqa: F811
    _, config = configuration
    await config.discard_candidate(setup_for(datetime.now(UTC)))
    assert not config.secret_root.exists()


def draft(config, name, *, expires=None, locks=()):
    folder = config.secret_root / name
    folder.mkdir(mode=0o700, parents=True)
    config.secret_root.chmod(0o700)
    with private_directory(folder) as directory:
        if expires is not None:
            atomic_file(directory, ".expiry", json.dumps([PLUGIN, expires]).encode())
    for owner in locks:
        lock = folder / f".{owner}.lock"
        lock.touch()
        lock.chmod(0o600)
    return folder


async def test_expired_drafts_are_discarded_and_current_ones_kept(configuration):  # noqa: F811
    _, config = configuration
    await config.cleanup_expired_candidates()
    assert not config.secret_root.exists()
    now = time.time()
    expired = draft(config, ".candidate-" + "1" * 64, expires=now - 60)
    current = draft(config, ".candidate-" + "2" * 64, expires=now + 600)
    legacy = draft(config, ".candidate-" + "3" * 64, locks=(PLUGIN,))
    os.utime(legacy, (now - 3600, now - 3600))
    ambiguous = draft(config, ".candidate-" + "4" * 64, locks=(PLUGIN, "example.other"))
    os.utime(ambiguous, (now - 3600, now - 3600))
    detached = draft(config, ".discard-" + "5" * 64)
    (detached / "leftover").write_bytes(b"x")
    unrelated = draft(config, ".candidate-short")
    await config.cleanup_expired_candidates()
    assert not expired.exists() and not legacy.exists() and not detached.exists()
    assert current.exists() and ambiguous.exists() and unrelated.exists()
    assert (
        sorted(p.name for p in config.secret_root.iterdir() if p.name.startswith(".discard")) == []
    )


async def test_draft_cleanup_resumes_scan_after_bounded_batch(configuration):  # noqa: F811
    _, config = configuration
    config.secret_root.mkdir(mode=0o700)
    for index in range(70):
        (config.secret_root / f"entry-{index:02}").touch()
    expired = draft(config, ".candidate-" + "6" * 64, expires=time.time() - 60)
    await config.cleanup_expired_candidates()
    assert config._draft_scan is not None
    await config.cleanup_expired_candidates()
    assert config._draft_scan is None
    assert not expired.exists()


async def test_purge_refuses_confirmation_for_another_plugin(configuration):  # noqa: F811
    sessions, config = configuration
    async with sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).state = "removed"
    preview = await config.preview_purge(PLUGIN)
    other = plugin_settings.PurgePreview(
        "example.other", *[getattr(preview, f) for f in preview.__dataclass_fields__][1:]
    )
    with pytest.raises(PluginSettingsError, match="^purge_confirmation_changed$"):
        await config.purge(PLUGIN, confirmed=other, actor_category=ACTOR)


async def test_purge_completion_requires_confirmed_unchanged_plugin(configuration):  # noqa: F811
    sessions, config = configuration
    async with sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).state = "removed"
    preview = await config.preview_purge(PLUGIN)
    scope = ConfigurationScope(PLUGIN, {}, config.secret_root)
    unconfirmed = Mutation("m", "purge", (), ACTOR, None)
    async with sessions.begin() as session:
        with pytest.raises(PluginSettingsError, match="^purge_confirmation_changed$"):
            await config.finish_purge(session, scope, unconfirmed)
    async with sessions.begin() as session:
        (await session.get(InstalledPlugin, PLUGIN)).generation += 1
    confirmed = Mutation("m", "purge", (), ACTOR, None, preview, {})
    async with sessions.begin() as session:
        with pytest.raises(PluginSettingsError, match="^purge_confirmation_changed$"):
            await config.finish_purge(session, scope, confirmed)


@pytest.mark.parametrize(
    "change",
    [
        {"result": "succeeded"},
        {"action": "secret_set"},
        {"actor_category": "plugin"},
        {"changed_keys": ["other"]},
        {"plugin_id": "example.other"},
    ],
)
def test_journal_attempt_must_match_its_recorded_mutation(tmp_path, change):
    scope = ConfigurationScope(PLUGIN, {}, tmp_path)
    mutation = Mutation("m", "settings", ("limit",), "operator", None)
    attempt = {
        "result": "attempt",
        "action": "settings",
        "actor_category": "operator",
        "changed_keys": ["limit"],
        "plugin_id": PLUGIN,
    }
    validate_mutation_attempt(scope, mutation, SimpleNamespace(**attempt), candidate=False)
    with pytest.raises(PluginSettingsError, match="^configuration_journal_unavailable$"):
        validate_mutation_attempt(
            scope, mutation, SimpleNamespace(**{**attempt, **change}), candidate=False
        )


@pytest.mark.parametrize(
    ("handler", "owner"),
    [("Bad-Handler", OWNER), ("ingest", "not-a-digest")],
)
def test_receiver_grant_identity_must_be_well_formed(handler, owner):
    with pytest.raises(PluginSettingsError, match="^invalid_receiver_identity$"):
        receiver_grant(PLUGIN, owner, {**DESCRIPTOR, "handler": handler}, ENDPOINT)


@pytest.mark.parametrize("content", [b"[]", b"{not json"])
async def test_damaged_grant_inventory_is_unavailable_and_never_allows(
    configuration,  # noqa: F811
    tmp_path,
    content,
):
    sessions, _ = configuration
    root = tmp_path / "state"
    grants = ReceiverGrants(sessions, root)
    await grants.initialize()
    await set_release(sessions, "1.0.0", DESCRIPTOR)
    request = receiver_grant(PLUGIN, OWNER, DESCRIPTOR, ENDPOINT)
    await grants.grant(request, actor_category=ACTOR)
    assert await grants.allows(request, handler_enabled=True)
    with private_directory(root) as directory:
        atomic_file(directory, plugin_settings.GRANT_FILE, content)
        with pytest.raises(PluginSettingsError, match="^receiver_grants_unavailable$"):
            grants.inventory(directory)
    assert not await grants.allows(request, handler_enabled=True)


async def test_grant_refuses_stale_epoch_or_previous_decision(configuration, tmp_path):  # noqa: F811
    sessions, _ = configuration
    grants = ReceiverGrants(sessions, tmp_path / "state")
    await set_release(sessions, "1.0.0", DESCRIPTOR)
    request = receiver_grant(PLUGIN, OWNER, DESCRIPTOR, ENDPOINT)
    with pytest.raises(PluginSettingsError, match="^receiver_grant_target_changed$"):
        await grants.grant(request, actor_category=ACTOR, confirmed_epoch="stale")
    with pytest.raises(PluginSettingsError, match="^receiver_grant_target_changed$"):
        await grants.grant(request, actor_category=ACTOR, previous_decision="unknown")
    await grants.grant(request, actor_category=ACTOR, previous_decision="")
    async with sessions() as session:
        latest = await plugin_settings.latest_grant_decision(session, PLUGIN, "ingest")
    await grants.grant(request, actor_category=ACTOR, previous_decision=latest.id)
    assert await grants.allows(request, handler_enabled=True)


async def test_grant_for_inactive_plugin_has_no_target(configuration, tmp_path):  # noqa: F811
    sessions, _ = configuration
    grants = ReceiverGrants(sessions, tmp_path / "state")
    request = receiver_grant(PLUGIN, OWNER, DESCRIPTOR, ENDPOINT)
    with pytest.raises(PluginSettingsError, match="^receiver_grant_target_changed$"):
        await grants.grant(request, actor_category=ACTOR)


async def test_revoke_refuses_malformed_handler(configuration, tmp_path):  # noqa: F811
    sessions, _ = configuration
    with pytest.raises(PluginSettingsError, match="^invalid_receiver_identity$"):
        await ReceiverGrants(sessions, tmp_path / "state").revoke(
            PLUGIN, "Bad-Handler", actor_category=ACTOR
        )


async def add_decision(sessions, sequence, *, action="receiver_grant", keys=("ingest",)):
    async with sessions.begin() as session:
        append_audit(
            session,
            PLUGIN,
            ACTOR,
            action,
            "succeeded",
            AuditDetails(id=grant_decision_prefix(PLUGIN, "ingest") + sequence, changed_keys=keys),
        )


async def test_foreign_row_in_grant_decision_range_is_invalid_evidence(
    configuration,  # noqa: F811
    tmp_path,
):
    sessions, _ = configuration
    await add_decision(sessions, "0" * 11 + "1", action="settings")
    with pytest.raises(PluginSettingsError, match="^invalid_receiver_grant_evidence$"):
        await ReceiverGrants(sessions, tmp_path / "state").revoke(
            PLUGIN, "ingest", actor_category=ACTOR
        )


async def test_grant_decision_sequence_has_a_ceiling(configuration, tmp_path):  # noqa: F811
    sessions, _ = configuration
    await add_decision(sessions, "f" * 12)
    with pytest.raises(PluginSettingsError, match="^receiver_grant_limit$"):
        await ReceiverGrants(sessions, tmp_path / "state").revoke(
            PLUGIN, "ingest", actor_category=ACTOR
        )


def test_release_without_matching_descriptor_or_valid_endpoint_does_not_match():
    request = receiver_grant(PLUGIN, OWNER, DESCRIPTOR, ENDPOINT)
    version = SimpleNamespace(manifest={"public_receivers": [DESCRIPTOR]}, publisher=PUBLISHER)
    assert matches_release(request, ORIGIN, version)
    assert not matches_release(request, ORIGIN, SimpleNamespace(manifest={}, publisher=PUBLISHER))
    broken = ReceiverGrant(PLUGIN, "ingest", OWNER, request.descriptor_digest, "http://x")
    assert not matches_release(broken, ORIGIN, version)
    assert not matches_release(request, "other-registry", version)


def test_draft_names_bind_handle_and_identity():
    first = setup_for(datetime.now(UTC))
    second = setup_for(datetime.now(UTC), plugin_id="example.other")
    assert draft_name(first).startswith(".candidate-")
    assert draft_name(first) != draft_name(second)
    with pytest.raises(PluginStateError):
        plugin_settings.check_id("Not Valid")
