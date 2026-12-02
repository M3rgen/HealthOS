"""Leaf activation transactions, restart reconciliation and catalog high-water."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, get_ident

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.plugin_manifest import read_manifest
from app.core.plugin_types import (
    ActivationBusy,
    ActorId,
    AppliedRevision,
    ArchiveDigest,
    Candidate,
    CandidateHandle,
    CandidateIdentity,
    CatalogSnapshot,
    ManifestDigest,
    PluginId,
    PluginStateError,
    RegistryIdentity,
    SnapshotDigest,
)
from app.core.plugin_validation import PluginValidationError
from app.db.base import Base
from app.models.plugins import (
    InstalledPlugin,
    PluginAppliedRevision,
    PluginAudit,
    PluginCatalogSnapshot,
    PluginVersion,
)
from app.services.operations import plugin_state
from app.services.operations.plugin_settings import (
    CandidateSetup,
    PluginConfiguration,
    ReceiverGrants,
    SecretWrite,
    receiver_grant,
    receiver_owner,
)
from app.services.operations.plugin_state import (
    ActivationPointers,
    ActivationRequest,
    ActivePointer,
    DatabaseCatalogStore,
    PluginStateStore,
    canonical_json,
    digest,
    verify_applied_graph,
)

PLUGIN = "example.daily"
OTHER = "example.weekly"
ORIGIN = RegistryIdentity("https://registry.example/index.json")
ACTOR = "operator-handle"


@pytest.fixture
async def storage(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'state.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as session:
        session.add(InstalledPlugin(id=OTHER, registry_identity=ORIGIN, state="disabled"))
    try:
        yield sessions, ActivationPointers(tmp_path / "pointers")
    finally:
        await engine.dispose()


def catalog_document():
    data = json.loads(Path("docs/plugins/examples/registry-index.json").read_text())
    now = datetime.now(UTC).replace(microsecond=0)
    data["generated_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    data["plugins"][0]["security_status"][0]["changed_at"] = data["generated_at"]
    return data, now


def snapshot_for(data, now, origin=ORIGIN):
    raw = canonical_json(data)
    return CatalogSnapshot(origin, data["generation"], SnapshotDigest(digest(raw)), now, now), raw


async def seed_catalog(sessions, *, migrations=False, receiver_rate=30):
    data, now = catalog_document()
    release = data["plugins"][0]["releases"][0]
    if not migrations:
        release["migrations"] = []
    snapshot, raw = snapshot_for(data, now)
    await DatabaseCatalogStore(sessions).accept(snapshot, raw, previous=None)
    manifest = manifest_toml(release, receiver_rate=receiver_rate)
    identity = CandidateIdentity(
        ActorId(ACTOR),
        "session-fingerprint",
        snapshot.registry,
        snapshot.generation,
        snapshot.digest,
        PluginId(PLUGIN),
        release["version"],
        release["commit"],
        ArchiveDigest(release["sha256"]),
        ManifestDigest(digest(manifest)),
    )
    request = ActivationRequest(
        PLUGIN, "install", ACTOR, "operator", "retry-key", "a" * 64, identity
    )
    return request, release, manifest


def manifest_toml(release, *, receiver_rate=30):
    raw = f"""
manifest_version = 1
id = "{PLUGIN}"
version = "{release["version"]}"
repository = "{release["publisher"]["repository"]}"
license = "MIT"
authors = ["Example project"]
entrypoint = "daily_plugin:setup"
extensions = ["webhooks"]
name = {{tr = "Örnek", en = "Example"}}
description = {{tr = "Örnek", en = "Example"}}
compatibility = {{healthos_min = "0.3.0", healthos_max_exclusive = "0.4.0", plugin_api = 1}}
[permissions]
health_data = "read"
secrets = true
outbound_hosts = []
purposes = {{tr = "Örnek", en = "Example"}}
[settings_schema]
type = "object"
required = ["days"]
additionalProperties = false
[settings_schema.properties.days]
type = "integer"
minimum = 1
maximum = 31
x-labels = {{tr = "Gün", en = "Days"}}
[[secrets]]
name = "receiver_token"
title = {{tr = "Belirteç", en = "Token"}}
min_length = 32
required_for_activation = true
[[public_receivers]]
handler = "daily"
method = "POST"
path = "/webhooks/example-daily"
secret = "receiver_token"
max_body_bytes = 33554432
requests_per_minute = {receiver_rate}
"""
    if release["migrations"]:
        raw += '[migrations]\ndirectory = "migrations/versions"\nhead = "p001"\n'
    return raw.encode()


def disable(plugin_id=OTHER, key="disable"):
    return ActivationRequest(plugin_id, "disable", ACTOR, "cli", key, "b" * 64)


async def test_exact_replay_and_global_exclusion_across_restart(storage):
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    request, _, _ = await seed_catalog(sessions)
    candidates = await asyncio.gather(
        store.admit(request, boot_generation=7),
        PluginStateStore(sessions, pointers).admit(disable(), boot_generation=7),
        return_exceptions=True,
    )
    (rejected,) = [item for item in candidates if isinstance(item, PluginStateError)]
    assert isinstance(rejected, ActivationBusy) and str(rejected) == "activation_busy"
    (winner,) = [item for item in candidates if not isinstance(item, BaseException)]
    assert winner.lease is not None
    winning_request = request if winner.lease.plugin_id == PLUGIN else disable()
    restarted = PluginStateStore(sessions, pointers)
    unresolved = replace(winning_request, candidate=None)
    assert await restarted.replay(unresolved) == winner.operation
    with pytest.raises(PluginStateError, match="idempotency_conflict"):
        await restarted.replay(replace(unresolved, request_digest="c" * 64))
    assert (await restarted.admit(winning_request, boot_generation=8)).operation == winner.operation
    assert (await restarted.admit(winning_request, boot_generation=8)).lease is None
    with pytest.raises(PluginStateError, match="idempotency_conflict"):
        await restarted.admit(replace(winning_request, request_digest="c" * 64), boot_generation=8)
    with pytest.raises(PluginStateError, match="activation_busy"):
        await restarted.recover(boot_generation=7)
    reclaimed = await restarted.recover(boot_generation=8)
    assert reclaimed is not None and reclaimed.fencing_token > winner.lease.fencing_token
    with pytest.raises(PluginStateError, match="stale_activation_owner"):
        await store.finish_failure(winner.lease, "cancelled")
    await restarted.finish_failure(reclaimed, "cancelled")
    replay = await restarted.admit(winning_request, boot_generation=8)
    assert replay.operation["status"] == "cancelled"
    async with sessions() as session:
        audit = list(await session.scalars(select(PluginAudit)))
        assert {row.result for row in audit} == {"attempt", "cancelled"} and len(audit) == 2
        assert all(
            row.changed_keys == [] and row.actor_category in {"operator", "cli"} for row in audit
        )
        assert all(
            "retry-key" not in repr(row.__dict__) and ACTOR not in repr(row.__dict__)
            for row in audit
        )


@pytest.mark.parametrize("pointer_was_written", [False, True])
async def test_pending_restart_reconciles_both_sides_of_pointer_rename(
    storage, pointer_was_written
):
    sessions, pointers = storage
    request, release, manifest = await seed_catalog(sessions)
    first = PluginStateStore(sessions, pointers)
    admission = await first.admit(request, boot_generation=10)
    assert admission.lease is not None
    lease = admission.lease
    await first.mark_migrating(lease)
    await first.record_release(lease, release, manifest, checker_version="1")
    await first.mark_pending_restart(lease)
    if pointer_was_written:
        await first.publish_pointer(lease)
        with pytest.raises(PluginStateError, match="activation_restart_required"):
            await first.begin_start(lease)
    restarted = PluginStateStore(sessions, pointers)
    recovered = await restarted.recover(boot_generation=11)
    assert recovered is not None
    await restarted.publish_pointer(recovered)
    assert await restarted.status(lease.operation_id, actor="unrelated") is None
    pending = await restarted.status(lease.operation_id)
    assert pending is not None and pending["stage"] == "pending_restart"
    ready = await restarted.begin_start(recovered)
    with pytest.raises(PluginStateError, match="activation_not_ready"):
        await restarted.finish_ready(recovered, ActivePointer(ready.generation, "a" * 64))
    await restarted.finish_ready(recovered, ready)
    status = await restarted.status(lease.operation_id)
    assert status is not None and status["status"] == "succeeded"
    assert await restarted.recover(boot_generation=12) is None
    async with sessions() as session:
        plugin = await session.get(InstalledPlugin, PLUGIN)
        assert plugin.state == "active" and plugin.current_version == release["version"]
        assert plugin.registry_identity == ORIGIN
        assert len(list(await session.scalars(select(PluginAudit)))) == 2


async def test_interrupted_start_quarantines_without_claiming_readiness(storage):
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    request, release, manifest = await seed_catalog(sessions)
    admission = await store.admit(request, boot_generation=1)
    lease = admission.lease
    assert lease is not None
    await store.record_release(lease, release, manifest, checker_version="1")
    await store.mark_pending_restart(lease)
    await store.publish_pointer(lease)
    recovered = await store.recover(boot_generation=2)
    assert recovered is not None
    ready = await store.begin_start(recovered)
    assert await store.recover(boot_generation=3) is None
    assert await store.recover(boot_generation=3) is None
    assert pointers.read(PLUGIN) == ActivePointer(ready.generation, None)
    status = await store.status(lease.operation_id)
    assert status is not None and status["status"] == "failed"
    assert status["error_code"] == "interrupted_start"
    with pytest.raises(PluginStateError, match="stale_activation_owner"):
        await store.finish_ready(recovered, ready)


async def test_applied_revision_comparison_rejects_moved_missing_and_rewritten_history(storage):
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    request, release, manifest = await seed_catalog(sessions, migrations=True)
    admission = await store.admit(request, boot_generation=1)
    lease = admission.lease
    assert lease is not None
    await store.mark_migrating(lease)
    await store.record_release(lease, release, manifest, checker_version="1")
    with pytest.raises(PluginStateError, match="applied_graph_incomplete"):
        await store.mark_pending_restart(lease)
    pinned = release["migrations"][0]
    revision: AppliedRevision = {
        "path": pinned["path"],
        "sha256": pinned["sha256"],
        "revision": "p001",
        "parents": [],
    }
    with pytest.raises(PluginStateError, match="applied_graph_incomplete"):
        await store.mark_pending_restart(lease, resolved_graph=(revision,))
    async with sessions.begin() as session:
        assert await verify_applied_graph(
            session, PLUGIN, (revision,), files=release["migrations"], head="p001", complete=False
        ) == (revision,)
        session.add(
            PluginAppliedRevision(plugin_id=PLUGIN, operation_id=lease.operation_id, **revision)
        )
    await store.mark_pending_restart(lease, resolved_graph=(revision,))
    async with sessions() as session:
        rejected: tuple[list[AppliedRevision], ...] = (
            [],
            [{**revision, "path": "migrations/moved.py"}],
            [{**revision, "sha256": "0" * 64}],
        )
        for inventory in rejected:
            files = [{"path": item["path"], "sha256": item["sha256"]} for item in inventory]
            with pytest.raises(PluginStateError, match="applied_graph_changed"):
                await verify_applied_graph(
                    session, PLUGIN, inventory, files=files, head="p001" if inventory else None
                )
        with pytest.raises(PluginStateError, match="migration_inventory_mismatch"):
            await verify_applied_graph(
                session, PLUGIN, rejected[2], files=release["migrations"], head="p001"
            )


async def test_origin_cas_and_retained_revocation(storage):
    sessions, _ = storage
    store = DatabaseCatalogStore(sessions)
    data, now = catalog_document()
    snapshot, raw = snapshot_for(data, now)
    await store.accept(snapshot, raw, previous=None)
    with pytest.raises(PluginStateError, match="catalog_changed"):
        await store.accept(snapshot, raw, previous=None)
    data["generation"] -= 1
    older, older_raw = snapshot_for(data, now)
    with pytest.raises(PluginStateError, match="catalog_rollback"):
        await store.accept(older, older_raw, previous=snapshot)
    data["generation"] += 1
    data["plugins"][0]["listed"] = False
    changed, changed_raw = snapshot_for(data, now)
    with pytest.raises(PluginStateError, match="catalog_rollback"):
        await store.accept(changed, changed_raw, previous=snapshot)
    data["generation"] += 1
    data["plugins"][0]["security_status"].clear()
    changed, changed_raw = snapshot_for(data, now)
    with pytest.raises(PluginValidationError, match="lost_security_history"):
        await store.accept(changed, changed_raw, previous=snapshot)
    separate_origin = RegistryIdentity("https://other.example/index.json")
    changed, changed_raw = snapshot_for(data, now, separate_origin)
    await store.accept(changed, changed_raw, previous=None)
    checked = replace(snapshot, verified_at=now + timedelta(minutes=1))
    await store.accept(checked, raw, previous=snapshot)
    assert await store.read(ORIGIN) == (checked, raw)
    notice = await store.release_notice(ORIGIN, PLUGIN, "0.0.9", "5" * 64)
    assert notice is not None and notice["state"] == "revoked"
    assert await store.release_notice(separate_origin, PLUGIN, "0.0.9", "5" * 64) is None
    async with sessions() as session:
        row = await session.get(PluginCatalogSnapshot, ORIGIN)
        assert row.security_notices[0]["state"] == "revoked"


async def test_revocation_and_changed_origin_block_unconsented_admission(storage):
    sessions, pointers = storage
    request, release, manifest = await seed_catalog(sessions)
    candidate = request.candidate
    assert candidate is not None
    async with sessions.begin() as session:
        session.add(InstalledPlugin(id=PLUGIN, registry_identity="off", state="removed"))
    store = PluginStateStore(sessions, pointers)
    with pytest.raises(PluginStateError, match="origin_reenrollment_required"):
        await store.admit(request, boot_generation=1)
    revoked = replace(
        candidate, version="0.0.9", commit="4" * 40, archive_digest=ArchiveDigest("5" * 64)
    )
    with pytest.raises(PluginStateError, match="candidate_unavailable"):
        await store.admit(replace(request, candidate=revoked, reenroll=True), boot_generation=1)
    enrolled = await store.admit(replace(request, reenroll=True), boot_generation=1)
    assert enrolled.lease is not None
    await store.record_release(enrolled.lease, release, manifest, checker_version="1")


async def test_reenrolled_receiver_owner_matches_ready_release(storage):
    sessions, pointers = storage
    request, release, manifest = await seed_catalog(sessions)
    old_origin = RegistryIdentity("https://old-registry.example/index.json")
    async with sessions.begin() as session:
        session.add(InstalledPlugin(id=PLUGIN, registry_identity=old_origin, state="removed"))

    store = PluginStateStore(sessions, pointers)
    lease = (await store.admit(replace(request, reenroll=True), boot_generation=1)).lease
    assert lease is not None
    await store.record_release(lease, release, manifest, checker_version="1")
    await store.mark_pending_restart(lease)
    await store.publish_pointer(lease)
    recovered = await store.recover(boot_generation=2)
    assert recovered is not None
    pointer = await store.begin_start(recovered)

    record = await store.boot_release(recovered)
    await store.finish_ready(recovered, pointer)
    ready = await store.ready_release(PLUGIN)
    assert ready is not None
    assert ready.receiver_owner == receiver_owner(ORIGIN, release["publisher"])
    assert ready.receiver_owner != receiver_owner(old_origin, release["publisher"])
    assert record == ready


async def test_release_manifest_is_derived_from_the_consented_toml(storage):
    sessions, pointers = storage
    request, release, raw = await seed_catalog(sessions)
    store = PluginStateStore(sessions, pointers)
    lease = (await store.admit(request, boot_generation=1)).lease
    assert lease is not None
    tampered = raw.replace(b"requests_per_minute = 30", b"requests_per_minute = 31")
    with pytest.raises(PluginStateError, match="release_identity_mismatch"):
        await store.record_release(lease, release, tampered, checker_version="1")
    assert await store.status(lease.operation_id) is not None
    async with sessions() as session:
        assert await session.get(PluginVersion, (PLUGIN, release["version"])) is None
    await store.record_release(lease, release, raw, checker_version="1")
    async with sessions() as session:
        saved = await session.get(PluginVersion, (PLUGIN, release["version"]))
        assert saved is not None and saved.manifest_sha256 == digest(raw)
        assert saved.manifest == read_manifest(raw, release=release)


@pytest.mark.parametrize(
    ("state", "version", "error"),
    [
        ("active", "0.2.0", "update_requires_newer_release"),
        ("active", "0.1.0+other", "update_requires_newer_release"),
        ("removed", None, "plugin_not_installed"),
    ],
)
async def test_stale_update_cannot_downgrade_or_restore_removed_plugin(
    storage, state, version, error
):
    sessions, pointers = storage
    request, _, _ = await seed_catalog(sessions)
    async with sessions.begin() as session:
        session.add(
            InstalledPlugin(
                id=PLUGIN,
                registry_identity=ORIGIN,
                current_version=version,
                state=state,
                enabled=state == "active",
            )
        )
    store = PluginStateStore(sessions, pointers)
    with pytest.raises(PluginStateError, match=error):
        await store.admit(replace(request, action="update"), boot_generation=1)
    async with sessions() as session:
        row = await session.get(InstalledPlugin, PLUGIN)
        assert row is not None and (row.state, row.current_version, row.generation) == (
            state,
            version,
            0,
        )


@pytest.mark.parametrize("crash_after_pointer", [False, True])
async def test_cancel_before_migration_keeps_active_release_across_restart(
    storage, monkeypatch, crash_after_pointer
):
    sessions, pointers = storage
    request, release, raw = await seed_catalog(sessions)
    store = PluginStateStore(sessions, pointers)
    await activate_release(store, request, release, raw, boot=1)
    lease = (await store.admit(disable(PLUGIN), boot_generation=2)).lease
    assert lease is not None
    restarted = PluginStateStore(sessions, pointers)
    recovery = await restarted.recover(boot_generation=3)
    assert recovery is not None
    if crash_after_pointer:

        def interrupted(*args, **kwargs):
            raise RuntimeError("interrupted")

        with monkeypatch.context() as crash:
            crash.setattr(plugin_state, "finalize", interrupted)
            with pytest.raises(RuntimeError, match="interrupted"):
                await restarted.finish_failure(recovery, "cancelled")
        assert await restarted.recover(boot_generation=4) is None
    else:
        await restarted.finish_failure(recovery, "cancelled")
    status = await restarted.status(lease.operation_id)
    assert status is not None and status["status"] == "cancelled"
    assert pointers.read(PLUGIN) == ActivePointer(recovery.generation, release["sha256"])
    async with sessions() as session:
        row = await session.get(InstalledPlugin, PLUGIN)
        assert row is not None and row.enabled and row.state == "active"
        assert row.current_version == row.desired_version == release["version"]
        assert row.error_code is None


async def activate_release(store, request, release, raw, *, boot):
    lease = (await store.admit(request, boot_generation=boot)).lease
    assert lease is not None
    await store.record_release(lease, release, raw, checker_version="1")
    await store.mark_pending_restart(lease)
    await store.publish_pointer(lease)
    recovered = await store.recover(boot_generation=boot + 1)
    assert recovered is not None
    await store.finish_ready(recovered, await store.begin_start(recovered))


@pytest.mark.parametrize("changed", [True, False], ids=["new-generation", "identical-refetch"])
@pytest.mark.parametrize("operation", ["accept", "admit", "record"])
async def test_catalog_validation_runs_off_loop_and_rechecks_pin(
    storage, monkeypatch, operation, changed
):
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    request, release, manifest = await seed_catalog(sessions)
    lease = (await store.admit(request, boot_generation=1)).lease if operation == "record" else None
    catalog = DatabaseCatalogStore(sessions)
    document = await catalog.read(ORIGIN)
    assert document is not None
    snapshot, raw = document
    refreshed = replace(snapshot, verified_at=snapshot.verified_at + timedelta(seconds=1))
    updated, new_bytes = refreshed, raw
    if changed:
        data = json.loads(raw)
        data["generation"] += 1
        updated, new_bytes = snapshot_for(data, snapshot.verified_at)
    target = "checked_snapshot" if operation == "accept" else "release_from_catalog"
    original = getattr(plugin_state, target)
    entered, resume = Event(), Event()
    event_loop_thread = get_ident()

    def validate_once(*args):
        assert get_ident() != event_loop_thread
        if not entered.is_set():
            entered.set()
            assert resume.wait(5)
        return original(*args)

    monkeypatch.setattr(plugin_state, target, validate_once)
    if operation == "accept":
        work = catalog.accept(refreshed, raw, previous=snapshot)
    elif operation == "admit":
        work = store.admit(request, boot_generation=1)
    else:
        assert lease is not None
        work = store.record_release(lease, release, manifest, checker_version="1")
    running = asyncio.create_task(work)
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        await asyncio.wait_for(catalog.accept(updated, new_bytes, previous=snapshot), timeout=2)
    finally:
        resume.set()
    if changed or operation == "accept":
        with pytest.raises(
            PluginStateError, match="catalog_changed|candidate_changed_refresh_consent"
        ):
            await running
    else:
        await running


async def test_prepare_required_configuration_before_install_is_audited_and_candidate_bound(
    storage,
):
    sessions, pointers = storage
    request, _, raw = await seed_catalog(sessions)
    identity = request.candidate
    assert identity is not None
    candidate = Candidate(
        CandidateHandle("synthetic-handle"), identity, datetime.now(UTC) + timedelta(minutes=1)
    )
    setup = CandidateSetup(candidate, raw)
    config = PluginConfiguration(
        sessions, pointers.root.parent / "secrets", pointers.root.parent / "cache"
    )
    blank = await config.read(setup)
    assert blank["values"] == {} and blank["secrets_present"] == {"receiver_token": False}
    missing = await config.requirements(setup, None, {})
    assert missing.missing_settings == ("days",) and missing.missing_secrets == ("receiver_token",)
    await config.write(setup, None, {"days": 3}, actor_category="operator")
    await config.set_secret(
        setup, None, "receiver_token", SecretWrite("s" * 32), actor_category="operator"
    )
    reopened = PluginConfiguration(sessions, config.secret_root, config.cache_root)
    response = await reopened.read(setup)
    assert response["values"] == {"days": 3}
    assert (await reopened.requirements(setup, None, response["values"])).ready
    other_session = replace(candidate, identity=replace(identity, session_hash="another-session"))
    assert await reopened.read(CandidateSetup(other_session, raw)) == blank
    with pytest.raises(PluginStateError, match="release_identity_mismatch"):
        await reopened.read(CandidateSetup(candidate, raw + b"\n"))
    async with sessions() as session:
        assert await session.get(InstalledPlugin, PLUGIN) is None
        audits = list(await session.scalars(select(PluginAudit)))
        assert {(row.action, row.result) for row in audits} == {
            ("settings", "attempt"),
            ("settings", "succeeded"),
            ("secret_set", "attempt"),
            ("secret_set", "succeeded"),
        }
        assert all(
            row.plugin_id is None and row.archive_sha256 == identity.archive_digest
            for row in audits
        )
        assert all("s" * 32 not in repr(row.__dict__) for row in audits)


async def next_release(sessions, request, version, rate, sequence):
    catalog = DatabaseCatalogStore(sessions)
    document = await catalog.read(ORIGIN)
    assert document is not None
    previous, raw = document
    data = json.loads(raw)
    data["generation"] += 1
    original = data["plugins"][0]["releases"][0]
    commit = sequence * 40
    release = {
        **original,
        "version": version,
        "tag": f"v{version}",
        "commit": commit,
        "sha256": sequence * 64,
    }
    data["plugins"][0]["releases"].insert(0, release)
    snapshot, raw = snapshot_for(data, previous.verified_at)
    await catalog.accept(snapshot, raw, previous=previous)
    manifest = manifest_toml(release, receiver_rate=rate)
    identity = replace(
        request.candidate,
        snapshot_generation=snapshot.generation,
        snapshot_digest=snapshot.digest,
        version=version,
        commit=commit,
        archive_digest=ArchiveDigest(release["sha256"]),
        manifest_digest=ManifestDigest(digest(manifest)),
    )
    return replace(request, action="update", key=version, candidate=identity), release, manifest


async def test_receiver_check_uses_indexed_decision_and_descriptor_epoch(storage):
    sessions, pointers = storage
    request, release, raw = await seed_catalog(sessions)
    store = PluginStateStore(sessions, pointers)
    await activate_release(store, request, release, raw, boot=1)
    grants = ReceiverGrants(sessions, pointers.root.parent / "grants")
    receivers = read_manifest(raw).get("public_receivers")
    assert receivers
    descriptor = receivers[0]
    grant = receiver_grant(
        PLUGIN,
        receiver_owner(ORIGIN, release["publisher"]),
        descriptor,
        "https://receiver.example" + descriptor["path"],
    )
    await grants.grant(grant, actor_category="operator")
    same = await next_release(sessions, request, "0.1.1", 30, "6")
    await activate_release(store, *same, boot=2)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.casefold())

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert await grants.allows(grant, handler_enabled=True)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert any("plugin_audit.id between" in item and "limit" in item for item in statements)
    assert all(
        "where plugin_operations.id =" in item
        for item in statements
        if "from plugin_operations" in item
    )
    changed = await next_release(sessions, request, "0.1.2", 9, "7")
    await activate_release(store, *changed, boot=3)
    reverted = await next_release(sessions, request, "0.1.3", 30, "8")
    await activate_release(store, *reverted, boot=4)
    assert not await grants.allows(grant, handler_enabled=True)
    await grants.grant(grant, actor_category="operator")
    assert await grants.allows(grant, handler_enabled=True)


@pytest.mark.parametrize(
    ("parents", "head", "code"),
    [
        ([[], ["first", "first"]], "second", "invalid_resolved_revision"),
        ([[], ["missing"]], "second", "migration_graph_mismatch"),
        ([[], []], "second", "migration_graph_mismatch"),
        ([[], ["first"]], "first", "migration_graph_mismatch"),
        ([["first"], []], "second", "migration_cycle"),
    ],
)
def test_helper_graph_requires_one_matching_head_and_consistent_parents(parents, head, code):
    graph: list[AppliedRevision] = [
        {"revision": name, "parents": previous, "path": f"versions/{name}.py", "sha256": "a" * 64}
        for name, previous in zip(("first", "second"), parents, strict=True)
    ]
    pins = [{"path": item["path"], "sha256": item["sha256"]} for item in graph]
    with pytest.raises(PluginStateError, match=code):
        plugin_state.resolved_revisions(graph, pins, head)
