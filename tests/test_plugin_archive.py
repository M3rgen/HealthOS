from __future__ import annotations

from asyncio import CancelledError, Event, create_task, wait_for
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from subprocess import Popen
from sys import executable
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.plugin_sdk import Archive, resolve_source_binding
from app.core.plugin_types import OperationId, ProjectionValues, RawRecord
from app.models.plugin_archive import (
    PluginObservation,
    PluginPayload,
    PluginPayloadChunk,
    PluginRecord,
)
from app.models.plugins import InstalledPlugin
from app.services.archive.plugin_payloads import Observation, PluginArchiveError, append_observation
from app.services.archive.plugin_records import ArchiveContext, PluginArchive
from app.services.archive.plugin_streams import (
    CHUNK_BYTES,
    ArchiveAdmission,
    ArchiveCapacityError,
    StreamIdentity,
    recover_stream,
    storage_bytes,
)

PLUGIN = "example.archive"
BINDING = resolve_source_binding(PLUGIN)
START = "2026-01-01T02:00:00+02:00"


@pytest.fixture
async def archive_sessions(tmp_path, monkeypatch):
    path = tmp_path / "plugin.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    get_settings.cache_clear()
    command.upgrade(Config("alembic.ini"), "head")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await seed_plugins(sessions, PLUGIN, "example.other")
    try:
        yield sessions
    finally:
        await engine.dispose()
        get_settings.cache_clear()


async def seed_plugins(sessions, *plugin_ids):
    async with sessions.begin() as session:
        session.add_all(
            InstalledPlugin(id=key, state="active", enabled=True, registry_identity="off")
            for key in plugin_ids
        )


@pytest.fixture
def capacity(tmp_path):
    def create(*, slots=2, limit=16 * CHUNK_BYTES, available=None):
        return ArchiveAdmission(
            tmp_path / "archive-admission",
            lambda: limit if available is None else available,
            slots=slots,
            byte_quota=limit,
        )

    return create


@dataclass
class StreamOperation:
    id: OperationId = field(default_factory=lambda: OperationId(str(uuid4())))
    cancelled: bool = False
    transfers: list[int] = field(default_factory=list)

    def check_cancelled(self):
        if self.cancelled:
            raise CancelledError

    async def progress(self, *, stage: str, completed: int, total: int | None = None) -> None:
        assert stage == "transfer"
        assert total is None
        self.transfers.append(completed)


def raw_record(key="a", body=None) -> RawRecord:
    return {"key": key, "body": body, "kind": "quantity", "start_time": START}


async def test_preserves_malformed_bytes_and_allowlisted_headers(archive_sessions, capacity):
    archive: Archive = PluginArchive(archive_sessions, BINDING, capacity())
    malformed = b'{"broken":\xff'

    async def store():
        return await archive.append_payload(
            malformed,
            media_type="application/json",
            headers={"User-Agent": "x" * 256, "Authorization": "dropped", "Cookie": "dropped"},
        )

    receipt = await store()
    assert await store() == receipt
    assert receipt.complete and receipt.sha256 == sha256(malformed).hexdigest()
    async with archive_sessions.begin() as session:
        await append_observation(
            session,
            PLUGIN,
            "rejection",
            Observation(payload_id=receipt.id, reason_code="invalid_json"),
        )
        payload = (await session.scalars(select(PluginPayload))).one()
        assert payload.body == malformed
        assert payload.headers == {"user-agent": "x" * 255}
        observation = (await session.scalars(select(PluginObservation))).one()
        assert observation.event == "rejection" and observation.payload_id == receipt.id


async def test_records_require_channel_and_observations_require_owner_for_native_receipts(
    archive_sessions, capacity
):
    archive = PluginArchive(archive_sessions, BINDING, capacity())
    other = PluginArchive(archive_sessions, resolve_source_binding("example.other"), capacity())
    payload = await archive.append_payload(b"original", media_type="text/plain", channel="first")
    foreign = await other.append_payload(b"foreign", media_type="text/plain", channel="second")
    second = raw_record()
    second["channel"] = "second"
    for receipt in (payload, foreign):
        with pytest.raises(PluginArchiveError, match="^archive_reference$"):
            await archive.append_records([{**second, "payload_id": receipt.id}])
    [record] = await archive.append_records([second])
    async with archive_sessions.begin() as session:
        # Observations carry no channel; their references must belong to the same installation.
        await append_observation(
            session, PLUGIN, "delivery", Observation(record_id=record.id, payload_id=payload.id)
        )
        with pytest.raises(PluginArchiveError, match="^archive_reference$"):
            await append_observation(
                session, PLUGIN, "delivery", Observation(record_id=record.id, payload_id=foreign.id)
            )
        assert await session.scalar(select(func.count()).select_from(PluginObservation)) == 1
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 1


async def test_versions_are_stable_and_source_deletion_is_a_separate_observation(
    archive_sessions, capacity
):
    archive = PluginArchive(archive_sessions, BINDING, capacity())
    first = raw_record(body={"b": True, "a": 1})
    reordered = raw_record(body={"a": 1, "b": True})
    changed = raw_record(body={"a": 2, "b": True})
    saved, duplicate, new = await archive.append_records([first, reordered, changed])
    assert saved.id == duplicate.id and saved.content_hash == duplicate.content_hash
    assert duplicate.duplicate and not saved.duplicate and not new.duplicate
    (null_record,) = await archive.append_records([raw_record("null", None)])
    stamped = datetime(2026, 1, 2, tzinfo=UTC)
    async with archive_sessions.begin() as session:

        async def delete():
            return await append_observation(
                session,
                PLUGIN,
                "source_deleted",
                Observation(record_id=saved.id, source_deleted_at=stamped, key="delete-a"),
            )

        deletion_id = await delete()
        assert await delete() == deletion_id
        await append_observation(
            session, PLUGIN, "source_returned", Observation(record_id=saved.id)
        )
    async with archive_sessions() as session:
        assert (await session.get(PluginRecord, saved.id)).body == first["body"]
        assert (await session.get(PluginRecord, null_record.id)).body is None
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 3
        obs = (await session.scalars(select(PluginObservation))).all()
        assert {row.event for row in obs} == {"source_deleted", "source_returned"}
        (deletion,) = [row for row in obs if row.event == "source_deleted"]
        assert deletion.source_deleted_at.replace(tzinfo=UTC) == stamped


@pytest.mark.parametrize("body", [float("nan"), {"nested": "\x00"}, {"n": 1 << 257}])
async def test_unbounded_or_unsupported_json_cannot_enter_archive(archive_sessions, capacity, body):
    archive = PluginArchive(archive_sessions, BINDING, capacity())
    with pytest.raises(ValueError):
        await archive.append_records([raw_record("good"), raw_record("bad", body)])
    async with archive_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 0


async def test_projection_uses_batch_transaction_and_checks_record_owner(
    archive_sessions, capacity
):
    observations = []

    async def project(session, binding, output):
        await append_observation(
            session, binding.plugin_id, "delivery", Observation(record_id=output.record_id)
        )
        observations.append((binding, output))

    archive = PluginArchive(
        archive_sessions, BINDING, capacity(), context=ArchiveContext(projection_writer=project)
    )
    other = PluginArchive(archive_sessions, resolve_source_binding("example.other"), capacity())
    (foreign,) = await other.append_records([raw_record()])
    values: ProjectionValues = {"start_time": datetime(2026, 1, 1, tzinfo=UTC)}
    local = None
    with pytest.raises(PluginArchiveError, match="archive_record_unknown"):
        async with archive.batch() as batch:
            (local,) = await batch.append_records([raw_record()])
            await batch.project("steps", values, record_id=local.id, key="local")
            await batch.project("steps", values, record_id=foreign.id, key="foreign")
    assert local is not None
    async with archive_sessions() as session:
        assert await session.get(PluginRecord, local.id) is None
        assert await session.scalar(select(func.count()).select_from(PluginObservation)) == 0

    async with archive.batch() as batch:
        (local,) = await batch.append_records([raw_record()])
        await batch.project("steps", values, record_id=local.id, key="saved")
    async with archive_sessions() as session:
        [delivery] = (await session.scalars(select(PluginObservation))).all()
        assert delivery.record_id == local.id
        assert observations[-1][0] == BINDING


async def test_capacity_refuses_before_starting_stream(archive_sessions, capacity):
    gates = capacity(slots=1, limit=storage_bytes(8))
    counter = 0

    async def incoming():
        nonlocal counter
        counter += 1
        yield b"sample"

    operation = StreamOperation()
    unbound = PluginArchive(archive_sessions, BINDING, gates)
    with pytest.raises(ArchiveCapacityError, match="archive_reservation_required"):
        await unbound.append_stream(incoming(), operation=operation)
    with gates.reserve(8) as reservation:
        with pytest.raises(ArchiveCapacityError):
            with gates.reserve(0):
                pytest.fail("admitted with no queue slot")
        bound = PluginArchive(
            archive_sessions, BINDING, gates, context=ArchiveContext(reservation=reservation)
        )
        assert counter == 0
        payload = await bound.append_stream(incoming(), operation=operation)
        assert payload.complete and payload.size_bytes == 6
        with pytest.raises(ArchiveCapacityError, match="archive_reservation_required"):
            await bound.append_stream(incoming(), operation=StreamOperation())
        assert counter == 1
    with pytest.raises(ArchiveCapacityError):
        with gates.reserve(9):
            pytest.fail("admitted without disk quota")
    async with archive_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PluginPayload)) == 1


@pytest.mark.parametrize("failure", ["overflow", "disconnect", "cancel"])
async def test_partial_stream_is_recoverable_without_overwriting_receipt(
    archive_sessions, capacity, failure
):
    data = b"a" * (CHUNK_BYTES + 1)
    operation = StreamOperation()
    admission = capacity()
    expected = {
        "overflow": PluginArchiveError,
        "disconnect": ConnectionError,
        "cancel": CancelledError,
    }[failure]

    async def incoming():
        yield data
        if failure == "disconnect":
            raise ConnectionError
        if failure == "cancel":
            operation.cancelled = True
            return
        yield b"extra bytes"

    with admission.reserve(len(data)) as reservation:
        archive = PluginArchive(
            archive_sessions, BINDING, admission, context=ArchiveContext(reservation=reservation)
        )
        with pytest.raises(expected):
            await archive.append_stream(incoming(), operation=operation)
        with pytest.raises(PluginArchiveError, match="already_used"):
            await archive.append_stream(incoming(), operation=operation)
    identity = StreamIdentity(
        operation.id, PLUGIN, "default", BINDING.source_code, "application/octet-stream"
    )
    receipt = await recover_stream(archive_sessions, identity, admission)
    async with archive_sessions() as session:
        chunks = (
            await session.scalars(select(PluginPayloadChunk).order_by(PluginPayloadChunk.ordinal))
        ).all()
        assert [chunk.size_bytes for chunk in chunks] == [CHUNK_BYTES, 1]
        assert b"".join(chunk.body for chunk in chunks) == data
        assert not receipt.complete and receipt.size_bytes == len(data)
        assert receipt.sha256 == sha256(data).hexdigest()
        assert operation.transfers == [CHUNK_BYTES]


def test_admission_reserves_overhead_across_processes_and_releases_crashed_slot(capacity):
    limit = storage_bytes(8)
    local = capacity(slots=2, limit=2 * limit, available=limit)
    script = """
from pathlib import Path
from sys import argv
from time import sleep
from app.services.archive.plugin_streams import ArchiveAdmission

limit = int(argv[2])
gate = ArchiveAdmission(Path(argv[1]), lambda: limit, slots=2, byte_quota=2 * limit)
with gate.reserve(8):
    print("reserved", flush=True)
    sleep(20)
"""
    with Popen(
        [executable, "-c", script, str(local.root), str(limit)], stdout=-1, text=True
    ) as process:
        assert process.stdout is not None
        try:
            assert process.stdout.readline().strip() == "reserved"
            with pytest.raises(ArchiveCapacityError, match="archive_capacity"):
                with local.reserve(0):
                    pytest.fail("another process already reserved all free disk")
        finally:
            process.kill()
    with local.reserve(8):
        pass
    with pytest.raises(ArchiveCapacityError, match="archive_capacity"):
        with capacity(limit=limit, available=limit - 1).reserve(8):
            pytest.fail("body fit without its storage overhead")


async def test_fragment_coalescing_and_stream_claim_fence_writers_and_recovery(
    archive_sessions, capacity, monkeypatch
):
    import app.services.archive.plugin_streams as streams

    monkeypatch.setattr(streams, "CHUNK_BYTES", 8)
    operation = StreamOperation()
    identity = StreamIdentity(
        operation.id, PLUGIN, "default", BINDING.source_code, "application/octet-stream"
    )
    with pytest.raises(PluginArchiveError, match="archive_stream_unknown"):
        await recover_stream(archive_sessions, identity, capacity())
    started, release = Event(), Event()
    first, second = capacity(), capacity()

    async def fragments():
        for value in b"abcdefghijklmnopq":
            yield bytes([value])
        started.set()
        await release.wait()

    with first.reserve(32) as reservation, second.reserve(32) as competing:
        writer = PluginArchive(
            archive_sessions, BINDING, first, context=ArchiveContext(reservation=reservation)
        )
        contender = PluginArchive(
            archive_sessions, BINDING, second, context=ArchiveContext(reservation=competing)
        )
        active = create_task(writer.append_stream(fragments(), operation=operation))
        try:
            await wait_for(started.wait(), timeout=5)
            with pytest.raises(PluginArchiveError, match="archive_stream_busy"):
                await contender.append_stream(fragments(), operation=operation)
            with pytest.raises(PluginArchiveError, match="archive_stream_busy"):
                await recover_stream(archive_sessions, identity, second)
        finally:
            release.set()
            receipt = await active
    assert await recover_stream(archive_sessions, identity, second) == receipt
    assert receipt.complete and receipt.sha256 == sha256(b"abcdefghijklmnopq").hexdigest()
    assert operation.transfers == [8, 16, 17]
    async with archive_sessions() as session:
        chunks = await session.scalars(
            select(PluginPayloadChunk).order_by(PluginPayloadChunk.ordinal)
        )
        assert [chunk.body for chunk in chunks] == [b"abcdefgh", b"ijklmnop", b"q"]
