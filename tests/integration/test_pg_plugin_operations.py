"""Durable activation exclusion and fencing on the migrated PostgreSQL schema."""

import asyncio
import json

import pytest
import test_pg_app_role as app_role_fixtures
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.plugin_types import PluginStateError
from app.models.plugins import (
    InstalledPlugin,
    PluginActivationSlot,
    PluginAudit,
    PluginOperation,
    PluginSettings,
)
from app.services.operations import plugin_settings, plugin_state
from app.services.operations.plugin_settings import PluginConfiguration, SecretWrite
from app.services.operations.plugin_state import (
    ActivationAdmission,
    ActivationPointers,
    ActivationRequest,
    DatabaseCatalogStore,
    PluginStateStore,
)

restricted_app_db = app_role_fixtures.provisioned
pytestmark = pytest.mark.integration


async def test_global_activation_fences_processes_replays_and_audit(pg_sessions, tmp_path):
    plugin_ids = ("example.daily", "example.weekly")
    async with pg_sessions.begin() as session:
        session.add_all(
            InstalledPlugin(id=plugin_id, registry_identity="off", state="active", enabled=True)
            for plugin_id in plugin_ids
        )

    pointers = ActivationPointers(tmp_path / "pointers")
    clients = (PluginStateStore(pg_sessions, pointers), PluginStateStore(pg_sessions, pointers))
    requests = tuple(
        ActivationRequest(plugin_id, "disable", "operator-handle", "operator", "request", "a" * 64)
        for plugin_id in plugin_ids
    )
    results = await asyncio.gather(
        *(
            store.admit(request, boot_generation=1)
            for store, request in zip(clients, requests, strict=True)
        ),
        return_exceptions=True,
    )
    (accepted,) = [result for result in results if isinstance(result, ActivationAdmission)]
    (rejected,) = [result for result in results if isinstance(result, PluginStateError)]
    assert str(rejected) == "activation_busy"
    original = accepted.lease
    assert original is not None
    request = next(request for request in requests if request.plugin_id == original.plugin_id)

    await clients[0].mark_pending_restart(original)
    await clients[0].publish_pointer(original)
    recovered = await clients[1].recover(boot_generation=2)
    assert recovered is not None and recovered.operation_id == original.operation_id
    with pytest.raises(PluginStateError, match="stale_activation_owner"):
        await clients[0].begin_start(original)
    await clients[1].publish_pointer(recovered)
    mark = await clients[1].begin_start(recovered)
    await clients[1].finish_ready(recovered, mark)
    replay = await clients[0].admit(request, boot_generation=2)
    assert replay.lease is None and replay.operation["status"] == "succeeded"
    await clients[0].admit(next(item for item in requests if item != request), boot_generation=2)
    async with pg_sessions() as session:
        slot = await session.get(PluginActivationSlot, 1)
        assert slot is not None and slot.operation_id != original.operation_id
        audit = list(
            await session.scalars(select(PluginAudit).filter_by(operation_id=original.operation_id))
        )
        assert {row.result for row in audit} == {"attempt", "succeeded"} and len(audit) == 2
    async with asyncio.timeout(5), pg_sessions() as session:
        with pytest.raises(DBAPIError, match="plugin_audit keeps every record: UPDATE refused"):
            await session.execute(text("UPDATE plugin_audit SET result = 'failed'"))


async def test_configuration_intent_survives_postgresql_rollback(
    pg_sessions, tmp_path, monkeypatch
):
    plugin_id = "example.daily"
    manifest = {
        "secrets": [{"name": "receiver_token", "min_length": 32}],
        "settings_schema": {
            "properties": {"days": {"type": "integer"}},
        },
    }
    async with pg_sessions.begin() as session:
        session.add(InstalledPlugin(id=plugin_id, registry_identity="off", state="removed"))
    config = PluginConfiguration(pg_sessions, tmp_path / "secrets", tmp_path / "cache")
    await config.write(plugin_id, manifest, {"days": 2}, actor_category="operator")
    original = plugin_settings.mutation_audit

    def interrupt(session, scope, mutation, result, **options):
        if result == "succeeded":
            raise RuntimeError("interrupted")
        return original(session, scope, mutation, result, **options)

    with monkeypatch.context() as crash:
        crash.setattr(plugin_settings, "mutation_audit", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            await config.set_secret(
                plugin_id,
                manifest,
                "receiver_token",
                SecretWrite("s" * 32),
                actor_category="operator",
            )

    restarted = PluginConfiguration(pg_sessions, config.secret_root, config.cache_root)
    await restarted.reconcile_pending()
    assert (await restarted.read(plugin_id, manifest))["secrets_present"] == {
        "receiver_token": True
    }
    confirmed = await restarted.preview_purge(plugin_id)
    with monkeypatch.context() as crash:
        crash.setattr(plugin_settings, "mutation_audit", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            await restarted.purge(plugin_id, confirmed=confirmed, actor_category="operator")
    async with pg_sessions() as session:
        assert await session.get(PluginSettings, plugin_id) is not None
        assert (
            await session.scalars(select(PluginAudit).filter_by(action="purge"))
        ).one().result == "attempt"
    await restarted.reconcile_pending()
    await restarted.reconcile_pending()
    async with pg_sessions() as session:
        assert await session.get(PluginSettings, plugin_id) is None
        for action in ("secret_set", "purge"):
            audit = list(await session.scalars(select(PluginAudit).filter_by(action=action)))
            assert sorted(row.result for row in audit) == ["attempt", "succeeded"]


async def test_catalog_revocation_committed_between_consent_and_atomic_claim(
    pg_sessions, tmp_path, monkeypatch
):
    from test_plugin_state import ORIGIN, seed_catalog, snapshot_for

    request, release, _ = await seed_catalog(pg_sessions)
    writer = DatabaseCatalogStore(pg_sessions)
    previous = await writer.read(ORIGIN)
    assert previous is not None
    snapshot, raw = previous
    data = json.loads(raw)
    entry = data["plugins"][0]
    del entry["security_status"][0]["replacement_version"]
    entry["security_status"].append(
        {
            **entry["security_status"][0],
            "version": release["version"],
            "sha256": release["sha256"],
            "state": "revoked",
        }
    )
    data["generation"] += 1
    updated, next_raw = snapshot_for(data, snapshot.verified_at)
    validated, proceed = asyncio.Event(), asyncio.Event()
    verify_release = plugin_state.validated_catalog_release

    async def wait_after_read(*args, **kwargs):
        checked = await verify_release(*args, **kwargs)
        validated.set()
        await proceed.wait()
        return checked

    monkeypatch.setattr(plugin_state, "validated_catalog_release", wait_after_read)
    store = PluginStateStore(pg_sessions, ActivationPointers(tmp_path / "pointers"))
    async with asyncio.TaskGroup() as group:

        async def request_activation():
            with pytest.raises(PluginStateError, match="candidate_changed_refresh_consent"):
                await store.admit(request, boot_generation=1)

        group.create_task(request_activation())
        try:
            await asyncio.wait_for(validated.wait(), 10)
            await writer.accept(updated, next_raw, previous=snapshot)
        finally:
            proceed.set()
    async with pg_sessions() as session:
        assert await session.get(PluginActivationSlot, 1) is None
        assert await session.scalar(select(PluginOperation)) is None
        assert await session.scalar(select(PluginAudit)) is None


async def test_waiting_receiver_check_observes_revocation_with_repeatable_read_default(
    database_url, migrated, tmp_path
):
    from test_plugin_settings import (
        ACTOR,
        DESCRIPTOR,
        ENDPOINT,
        ORIGIN,
        PLUGIN,
        PUBLISHER,
        set_release,
    )

    engine = create_async_engine(
        database_url,
        connect_args={"server_settings": {"default_transaction_isolation": "repeatable read"}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    root = tmp_path / "grants"
    try:
        async with sessions.begin() as session:
            assert await session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            session.add(InstalledPlugin(id=PLUGIN, registry_identity=ORIGIN, state="disabled"))
        await set_release(sessions, "1.0.0", DESCRIPTOR)
        request = plugin_settings.receiver_grant(
            PLUGIN, plugin_settings.receiver_owner(ORIGIN, PUBLISHER), DESCRIPTOR, ENDPOINT
        )
        await plugin_settings.ReceiverGrants(sessions, root).grant(request, actor_category=ACTOR)
        async with engine.connect() as connection:
            reader_pid = await connection.scalar(text("SELECT pg_backend_pid()"))
            await connection.commit()
            reader = plugin_settings.ReceiverGrants(
                async_sessionmaker(connection, expire_on_commit=False), root
            )
            assert await reader.allows(request, handler_enabled=True)
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                async with plugin_state.state_transaction(
                    sessions, PLUGIN, plugin_settings.GRANT_LOCK
                ) as writer:
                    owner = await writer.scalar(text("SELECT pg_backend_pid()"))
                    await plugin_settings.record_grant_decision(
                        writer, PLUGIN, request.handler, ACTOR, "receiver_revoke"
                    )
                    await writer.flush()
                    checking = group.create_task(reader.allows(request, handler_enabled=True))
                    # Wait for the database to confirm that the reader actually reached the lock.
                    while True:
                        blocked = await writer.scalar(
                            text(
                                "SELECT :owner = ANY(pg_blocking_pids(:reader)) FROM pg_sleep(0.02)"
                            ),
                            {"owner": owner, "reader": reader_pid},
                        )
                        if blocked:
                            break
                # SQL revocation commits first; the private inventory still contains the old grant.
                assert not await checking
    finally:
        await engine.dispose()


async def test_ordinary_boot_has_one_owner_and_rechecks_revocations(restricted_app_db, tmp_path):
    from app.services.operations.plugin_state import ActivePointer
    from tests.test_plugin_state import ORIGIN, PLUGIN, activate_release, seed_catalog, snapshot_for

    pg_sessions, runtime_engine = restricted_app_db
    request, release, raw = await seed_catalog(pg_sessions)
    state = PluginStateStore(pg_sessions, ActivationPointers(tmp_path / "boot"))
    await activate_release(state, request, release, raw, boot=1)
    privileged = state
    state = PluginStateStore(
        async_sessionmaker(runtime_engine, expire_on_commit=False), state.pointers
    )
    owners = await asyncio.gather(
        state.begin_boot(PLUGIN, boot_generation=3),
        state.begin_boot(PLUGIN, boot_generation=3),
        return_exceptions=True,
    )
    (error,) = [item for item in owners if isinstance(item, PluginStateError)]
    assert str(error) == "activation_busy"
    (lease,) = [item for item in owners if not isinstance(item, Exception)]
    with pytest.raises(PluginStateError, match="privileged_runtime"):
        await privileged.boot_release(lease)
    assert (await state.boot_release(lease)).archive_sha256 == release["sha256"]
    ready = ActivePointer(lease.generation, release["sha256"])

    catalog = DatabaseCatalogStore(pg_sessions)
    previous, content = await catalog.read(ORIGIN)
    document = json.loads(content)
    entry = document["plugins"][0]
    notice = {
        **entry["security_status"][0],
        "version": release["version"],
        "sha256": release["sha256"],
        "state": "revoked",
    }
    notice.pop("replacement_version", None)
    for existing_notice in entry["security_status"]:
        existing_notice.pop("replacement_version", None)
    entry["security_status"].insert(0, notice)
    document["generation"] += 1
    updated, content = snapshot_for(document, previous.verified_at)
    await catalog.accept(updated, content, previous=previous)
    with pytest.raises(PluginStateError, match="candidate_invalidated"):
        await state.finish_ready(lease, ready)
    await state.finish_failure(lease, "candidate_invalidated")
    assert state.pointers.read(PLUGIN) == ActivePointer(lease.generation, None)
    assert await state.active_ids() == ()
