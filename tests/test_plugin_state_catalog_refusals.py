"""Catalog pins, release identity and boot admission refusals of the activation store."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_plugin_state import (
    ORIGIN,
    OTHER,
    PLUGIN,
    activate_release,
    catalog_document,
    seed_catalog,
    snapshot_for,
    storage,  # noqa: F401  (shared fixture)
)

from app.core.plugin_types import ActivationBusy, PluginStateError
from app.services.operations import plugin_state
from app.services.operations.plugin_activation_records import candidate_evidence
from app.services.operations.plugin_state import (
    DatabaseCatalogStore,
    PluginStateStore,
    canonical_json,
    check_catalog_candidate,
    checked_snapshot,
    digest,
    release_from_catalog,
    validated_catalog_release,
    verified_manifest,
    verify_catalog_pin,
)


def candidate_for(request):
    return candidate_evidence(request)


async def test_release_notice_matches_only_the_exact_revoked_archive(storage):  # noqa: F811
    sessions, _ = storage
    store = DatabaseCatalogStore(sessions)
    assert await store.release_notice(ORIGIN, PLUGIN, "0.0.9", "5" * 64) is None
    await seed_catalog(sessions)
    notice = await store.release_notice(ORIGIN, PLUGIN, "0.0.9", "5" * 64)
    assert notice is not None and notice["state"] == "revoked"
    assert "plugin_id" not in notice
    assert await store.release_notice(ORIGIN, PLUGIN, "0.0.9", "6" * 64) is None
    assert await store.release_notice(ORIGIN, OTHER, "0.0.9", "5" * 64) is None


@pytest.mark.parametrize(
    "change",
    ["digest", "generation", "generated_at", "clock_skew"],
)
def test_snapshot_metadata_must_match_its_index_bytes(change):
    data, now = catalog_document()
    snapshot, raw = snapshot_for(data, now)
    if change == "digest":
        snapshot = replace(snapshot, digest="0" * 64)
    elif change == "generation":
        snapshot = replace(snapshot, generation=snapshot.generation + 1)
    elif change == "generated_at":
        snapshot = replace(snapshot, generated_at=now - timedelta(seconds=1))
    else:
        snapshot = replace(snapshot, verified_at=now - timedelta(hours=1))
    with pytest.raises(PluginStateError, match="^invalid_catalog_snapshot$"):
        checked_snapshot(snapshot, raw, None)
    assert checked_snapshot(*snapshot_for(data, now), None)[0]["plugin_id"] == PLUGIN


@pytest.mark.parametrize("change", ["older", "same-generation-other-bytes", "earlier-verification"])
def test_snapshot_cannot_roll_back_accepted_catalog(change):
    data, now = catalog_document()
    baseline = snapshot_for(data, now)
    newer = {**data, "generation": data["generation"] + 1}
    if change == "older":
        snapshot, raw = snapshot_for({**data, "generation": 1}, now)
    elif change == "same-generation-other-bytes":
        snapshot, raw = snapshot_for({**data, "plugins": []}, now)
    else:
        snapshot, raw = snapshot_for(newer, now)
        snapshot = replace(snapshot, verified_at=now - timedelta(seconds=1))
    with pytest.raises(PluginStateError, match="^catalog_rollback$"):
        checked_snapshot(snapshot, raw, baseline)


def test_candidate_pin_requires_matching_fresh_snapshot():
    data, now = catalog_document()
    snapshot, _ = snapshot_for(data, now)
    candidate = {"snapshot_generation": snapshot.generation, "snapshot_digest": snapshot.digest}
    check_catalog_candidate(snapshot, candidate)
    with pytest.raises(PluginStateError, match="^candidate_changed_refresh_consent$"):
        check_catalog_candidate(None, candidate)
    with pytest.raises(PluginStateError, match="^candidate_changed_refresh_consent$"):
        check_catalog_candidate(snapshot, {**candidate, "snapshot_generation": 99})
    stale = replace(snapshot, generated_at=datetime.now(UTC) - timedelta(days=2))
    with pytest.raises(PluginStateError, match="^catalog_not_fresh$"):
        check_catalog_candidate(stale, candidate)
    future = replace(snapshot, generated_at=datetime.now(UTC) + timedelta(hours=1))
    with pytest.raises(PluginStateError, match="^catalog_not_fresh$"):
        check_catalog_candidate(future, candidate)


def index_candidate(data, release, **changes):
    raw = canonical_json(data)
    candidate = {
        "snapshot_digest": digest(raw),
        "version": release["version"],
        "commit": release["commit"],
        "archive_digest": release["sha256"],
        "manifest_digest": "b" * 64,
        **changes,
    }
    return raw, candidate


def test_catalog_release_is_selected_by_exact_identity():
    data, _ = catalog_document()
    release = data["plugins"][0]["releases"][0]
    raw, candidate = index_candidate(data, release)
    assert release_from_catalog(raw, PLUGIN, "install", candidate)["sha256"] == release["sha256"]
    with pytest.raises(PluginStateError, match="^invalid_catalog_snapshot$"):
        release_from_catalog(raw, PLUGIN, "install", {**candidate, "snapshot_digest": "0" * 64})
    with pytest.raises(PluginStateError, match="^candidate_unavailable$"):
        release_from_catalog(raw, OTHER, "install", candidate)
    for change in ({"version": "9.9.9"}, {"commit": "0" * 40}, {"manifest_digest": "short"}):
        with pytest.raises(PluginStateError, match="^candidate_identity_mismatch$"):
            release_from_catalog(raw, PLUGIN, "install", {**candidate, **change})


def test_unlisted_plugin_can_update_but_not_install():
    data, _ = catalog_document()
    data["plugins"][0]["listed"] = False
    release = data["plugins"][0]["releases"][0]
    raw, candidate = index_candidate(data, release)
    with pytest.raises(PluginStateError, match="^candidate_unavailable$"):
        release_from_catalog(raw, PLUGIN, "install", candidate)
    assert release_from_catalog(raw, PLUGIN, "update", candidate)["version"] == release["version"]


def test_security_notice_blocks_all_but_enable_of_withdrawn_release():
    data, _ = catalog_document()
    plugin = data["plugins"][0]
    revoked = plugin["releases"][1]
    raw, candidate = index_candidate(data, revoked)
    for action in ("install", "update", "enable"):
        with pytest.raises(PluginStateError, match="^candidate_unavailable$"):
            release_from_catalog(raw, PLUGIN, action, candidate)
    plugin["security_status"][0]["state"] = "withdrawn"
    raw, candidate = index_candidate(data, revoked)
    assert release_from_catalog(raw, PLUGIN, "enable", candidate)["version"] == "0.0.9"
    with pytest.raises(PluginStateError, match="^candidate_unavailable$"):
        release_from_catalog(raw, PLUGIN, "update", candidate)


async def test_catalog_release_requires_verified_candidate_and_stored_catalog(storage):  # noqa: F811
    sessions, _ = storage
    with pytest.raises(PluginStateError, match="^verified_candidate_required$"):
        await validated_catalog_release(sessions, PLUGIN, "install", {})
    request, release, _ = await seed_catalog(sessions)
    candidate = candidate_for(request)
    document, selected = await validated_catalog_release(sessions, PLUGIN, "install", candidate)
    assert selected["sha256"] == release["sha256"] and document[0].registry == ORIGIN
    with pytest.raises(PluginStateError, match="^candidate_changed_refresh_consent$"):
        await validated_catalog_release(
            sessions, PLUGIN, "install", {**candidate, "registry": "https://other.example/i.json"}
        )


async def test_catalog_pin_rejects_changed_bytes_after_validation(storage):  # noqa: F811
    sessions, _ = storage
    request, _, _ = await seed_catalog(sessions)
    candidate = candidate_for(request)
    document = await DatabaseCatalogStore(sessions).read(ORIGIN)
    assert document is not None
    async with sessions.begin() as session:
        await verify_catalog_pin(session, {})
        await verify_catalog_pin(session, candidate, validated=document)
        with pytest.raises(PluginStateError, match="^candidate_changed_refresh_consent$"):
            await verify_catalog_pin(session, candidate, validated=(document[0], b"{}"))


async def test_release_manifest_must_be_the_consented_bytes(storage):  # noqa: F811
    sessions, _ = storage
    request, release, manifest = await seed_catalog(sessions)
    candidate = candidate_for(request)
    assert verified_manifest(manifest, PLUGIN, candidate, release)["id"] == PLUGIN
    for raw in (bytearray(manifest), manifest + b"\n"):
        with pytest.raises(PluginStateError, match="^release_identity_mismatch$"):
            verified_manifest(raw, PLUGIN, candidate, release)
    broken = b"manifest_version = ["
    with pytest.raises(PluginStateError, match="^release_identity_mismatch$") as failure:
        verified_manifest(broken, PLUGIN, {**candidate, "manifest_digest": digest(broken)}, release)
    assert failure.value.__suppress_context__


async def test_boot_release_requires_recorded_version_and_catalog(storage):  # noqa: F811
    sessions, _ = storage
    async with sessions() as session:
        with pytest.raises(PluginStateError, match="^release_evidence_missing$"):
            await plugin_state.checked_boot_version(session, PLUGIN, "0.1.0", ORIGIN)


async def test_boot_refuses_inactive_stale_or_busy_plugins(storage):  # noqa: F811
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    with pytest.raises(PluginStateError, match="^plugin_not_active$"):
        await store.begin_boot(OTHER, boot_generation=1)
    with pytest.raises(PluginStateError, match="invalid_plugin_id"):
        await store.begin_boot("Not Valid", boot_generation=1)
    request, release, manifest = await seed_catalog(sessions)
    await activate_release(store, request, release, manifest, boot=1)
    assert await store.active_ids() == (PLUGIN,)
    with pytest.raises(PluginStateError, match="^stale_boot_generation$"):
        await store.begin_boot(PLUGIN, boot_generation=2)
    lease = await store.begin_boot(PLUGIN, boot_generation=3)
    assert lease.plugin_id == PLUGIN
    with pytest.raises(ActivationBusy, match="^activation_busy$"):
        await store.begin_boot(PLUGIN, boot_generation=4)


async def test_operator_release_is_absent_for_disabled_plugin(storage):  # noqa: F811
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    assert await store.operator_release(OTHER) is None
    assert await store.ready_release("example.absent") is None


async def test_warning_and_restore_accept_only_declared_failure_codes(storage):  # noqa: F811
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    lease = object()
    with pytest.raises(PluginStateError, match="^invalid_failure_code$"):
        await store.record_warning(lease, "worker_crashed")  # type: ignore[arg-type]
    with pytest.raises(PluginStateError, match="^invalid_failure_code$"):
        await store.restore_previous(lease, "not_a_failure")  # type: ignore[arg-type]
