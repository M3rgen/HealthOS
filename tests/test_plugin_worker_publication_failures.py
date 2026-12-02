"""Worker failures fail only the exact ready publication they were recorded for."""

from dataclasses import replace

import pytest
from sqlalchemy import select
from test_plugin_state import PLUGIN, activate_release, seed_catalog
from test_plugin_state import storage as storage

from app.core.plugin_types import ActivationLease, PluginStateError
from app.models.plugins import InstalledPlugin, PluginAudit
from app.services.operations.plugin_activation_records import (
    WorkerPublication,
    borrowed_worker_lease,
    fail_corrupt_worker_marker,
    fail_worker_publication,
)
from app.services.operations.plugin_loader import RecordedPlugin
from app.services.operations.plugin_state import PluginStateStore


async def ready(storage):
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    request, release, manifest = await seed_catalog(sessions)
    await activate_release(store, request, release, manifest, boot=1)
    async with sessions() as session:
        plugin = await session.get(InstalledPlugin, PLUGIN)
        borrowed = await borrowed_worker_lease(session, plugin)
    assert borrowed is not None and borrowed.fencing_token == 0
    lease = replace(borrowed, fencing_token=1)
    publication = WorkerPublication(
        lease, release["version"], release["sha256"], request.candidate.manifest_digest
    )
    return sessions, publication


async def plugin_row(sessions):
    async with sessions() as session:
        return await session.get(InstalledPlugin, PLUGIN)


async def test_exact_ready_publication_is_failed_and_audited(storage):
    sessions, publication = await ready(storage)
    async with sessions.begin() as session:
        await fail_worker_publication(session, publication, "worker_timeout")
    row = await plugin_row(sessions)
    assert (row.state, row.enabled, row.error_code) == ("failed", False, "worker_timeout")
    async with sessions() as session:
        audit = await session.scalar(select(PluginAudit).where(PluginAudit.action == "worker"))
    assert audit is not None and audit.error_code == "worker_timeout"


@pytest.mark.parametrize(
    "change",
    [
        {"fencing_token": 0},
        {"generation": 99},
        {"boot_generation": 99},
        {"operation_id": "00000000-0000-4000-8000-000000000009"},
        {"version": "9.9.9"},
        {"archive_digest": "0" * 64},
    ],
    ids=["borrowed", "generation", "boot", "operation", "version", "archive"],
)
async def test_other_publications_leave_active_plugin_untouched(storage, change):
    sessions, publication = await ready(storage)
    lease_fields = {"fencing_token", "generation", "boot_generation", "operation_id"}
    lease_change = {k: v for k, v in change.items() if k in lease_fields}
    other = replace(
        publication,
        lease=replace(publication.lease, **lease_change),
        **{k: v for k, v in change.items() if k not in lease_fields},
    )
    async with sessions.begin() as session:
        await fail_worker_publication(session, other, "worker_crashed")
    row = await plugin_row(sessions)
    assert (row.state, row.enabled, row.error_code) == ("active", True, None)


async def test_corrupt_marker_fails_only_matching_active_operation(storage):
    sessions, publication = await ready(storage)
    async with sessions.begin() as session:
        await fail_corrupt_worker_marker(session, PLUGIN, "00000000-0000-4000-8000-000000000009")
        await fail_corrupt_worker_marker(session, "example.absent", publication.lease.operation_id)
    assert (await plugin_row(sessions)).state == "active"
    async with sessions.begin() as session:
        await fail_corrupt_worker_marker(session, PLUGIN, publication.lease.operation_id)
    row = await plugin_row(sessions)
    assert (row.state, row.error_code) == ("failed", "worker_crashed")


async def test_plugin_without_operation_has_no_borrowed_lease(storage):
    sessions, _ = storage
    async with sessions() as session:
        plugin = await session.get(InstalledPlugin, "example.weekly")
        assert await borrowed_worker_lease(session, plugin) is None


def test_publication_record_must_match_lease_owner_and_generation():
    lease = ActivationLease("op", PLUGIN, 3, 1, 1)
    record = RecordedPlugin(PLUGIN, "0.1.0", "a" * 64, "b" * 64, {}, 4)
    with pytest.raises(PluginStateError, match="^stale_activation_owner$"):
        WorkerPublication.from_record(lease, record)
    assert WorkerPublication.from_record(lease, replace(record, generation=3)).version == "0.1.0"
