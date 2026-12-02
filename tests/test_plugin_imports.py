import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update
from test_plugin_archive import PLUGIN, seed_plugins
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_registry import EXAMPLES

from app.models.plugin_archive import PluginImportOperation, PluginPayload, PluginRecord
from app.services.archive import ArchiveContext
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.providers import plugin_ingress
from app.services.providers.plugin_imports import ImportLease, IngressError, PluginImports, basename
from app.services.providers.plugin_ingress import IngressHost
from app.services.synchronization.plugin_runtime import PluginRuntime

ZERO = dict(status="complete", records=0, new=0, rows=0, skipped=0, invalid=0)
MEDIA = "application/octet-stream"
HEADERS = [(b"content-type", MEDIA.encode())]


async def chunks(*items):
    for item in items:
        yield item


def host(sessions, admission, *, importer=None, receiver=None, upload=80, public=False):
    kinds = [name for name, cb in (("imports", importer), ("webhooks", receiver)) if cb is not None]
    manifest = json.loads((EXAMPLES / "manifest-receiver.json").read_text())
    manifest["id"], manifest["extensions"] = PLUGIN, kinds
    receiver_options = manifest.pop("public_receivers")
    descriptor = dict(
        receiver_options[0], handler="inbox", path="/webhooks/example", max_body_bytes=128
    )
    if public:
        manifest["public_receivers"] = [descriptor]
    private = RegistrationBuilder(manifest, settings={}, resources=object(), work=object())
    if importer:
        private.context.imports.add(
            "file",
            importer,
            media_types=[MEDIA],
            max_upload_bytes=upload,
            max_uncompressed_bytes=4096,
        )
    if receiver:
        private.context.webhooks.add(
            "inbox", receiver, secret="receiver_token", max_body_bytes=128, requests_per_minute=30
        )
    registry = PluginRegistry()
    registry.publish(private.seal())
    return IngressHost(
        sessions, admission, registry, PluginRuntime(registry.snapshot), lambda entry: entry
    )


async def test_stream_transfer_summary_cli_without_upload_ceiling_and_filename(
    archive_sessions, capacity, tmp_path
):
    seen = []

    async def callback(call, incoming, operation):
        proof = await call.archive.append_stream(incoming, operation=operation)
        seen.append((call.filename, operation.id, proof.size_bytes))
        return ZERO

    service = PluginImports(host(archive_sessions, capacity(), importer=callback, upload=4))
    assert (
        await service.upload(
            PLUGIN,
            "file",
            HEADERS + [(b"x-healthos-export-filename", b"day%20one.xml")],
            chunks(b"a", b"b"),
        )
        == ZERO
    )
    local = tmp_path / "daily.xml"
    local.write_bytes(b"12345")
    assert await service.file(PLUGIN, "file", local, media_type=MEDIA) == ZERO
    assert [r[0] for r in seen] == ["day one.xml", "daily.xml"]
    assert [r[2] for r in seen] == [2, 5]
    assert (await service.status(PLUGIN, seen[1][1])).summary == ZERO
    assert await service.status("unknown", seen[0][1]) is None
    async with archive_sessions() as s:
        assert await s.scalar(select(func.count()).select_from(PluginPayload)) == 2


async def test_rejected_admission_partial_batches_and_superseded_lease(archive_sessions, capacity):
    summaries = []

    async def callback(call, incoming, op):
        async for _item in incoming:
            await call.archive.append_records(
                [{"kind": "quantity", "key": "item", "body": {"count": 1}}]
            )
            summaries.append(op.id)
            raise ValueError("private parser detail")

    service = PluginImports(host(archive_sessions, capacity(), importer=callback))

    async def unread():
        raise AssertionError("body was accessed")
        yield b""

    for headers, status in (
        ([], 415),
        (HEADERS + [(b"content-length", b"81")], 413),
        (HEADERS + [(b"content-length", b"-1")], 400),
    ):
        with pytest.raises(IngressError) as caught:
            await service.upload(PLUGIN, "file", headers, unread())
        assert caught.value.status_code == status
    with pytest.raises(IngressError, match="^import_failed$"):
        await service.upload(PLUGIN, "file", HEADERS, chunks(b"first", b"second"))
    assert (await service.status(PLUGIN, summaries[0])).stage == "failed"
    async with archive_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PluginRecord)) == 1
    old = await service.acquire(PLUGIN, "file", 80, 4096)
    async with archive_sessions.begin() as session:
        await session.execute(
            update(PluginImportOperation)
            .where(PluginImportOperation.id == old.id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    new = await service.acquire(PLUGIN, "file", 80, 4096)
    with pytest.raises(IngressError, match="lease_lost"):
        await old.progress(stage="processing", completed=1)
    assert (await service.status(PLUGIN, old.id)).stage == "failed"
    await new.finish(result=ZERO)


async def test_cancellation_does_not_lose_partial_stream_and_capacity_precedes_read(
    archive_sessions, capacity
):
    awaited, entered = asyncio.Event(), asyncio.Event()
    seen = []

    async def callback(call, incoming, op):
        seen.append(op.id)
        await call.archive.append_stream(incoming, operation=op)
        return ZERO

    h = host(archive_sessions, capacity(slots=1), importer=callback)
    service = PluginImports(h)

    async def slow():
        yield b"prefix"
        entered.set()
        await awaited.wait()

    work = asyncio.create_task(service.upload(PLUGIN, "file", HEADERS, slow()))
    await asyncio.wait_for(entered.wait(), 5)

    async def refused():
        raise AssertionError("body was accessed")
        yield b""

    with pytest.raises(IngressError, match="archive_capacity"):
        await service.upload(PLUGIN, "file", HEADERS, refused())
    work.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    assert (await service.status(PLUGIN, seen[0])).stage == "cancelled"
    async with archive_sessions() as session:
        proof = await session.get(PluginPayload, seen[0])
        assert not proof.complete and proof.body_size == 6


@pytest.mark.parametrize("name", [b"%", b"%ff", b"folder%2Fday", b"..", b"day%0A", b"day%5cdata"])
def test_filename_requires_a_utf8_basename(name):
    with pytest.raises(IngressError, match="invalid_filename"):
        basename(name)


async def test_registered_file_parser_runs_off_loop_with_real_work_and_host_progress(
    archive_sessions, capacity, tmp_path
):
    import gzip
    import threading

    loop_thread = threading.get_ident()
    worker_threads = []
    operations = []

    def parser(blocks):
        worker_threads.append(threading.get_ident())
        for block in blocks:
            yield {"kind": "sample", "key": "a", "body": {"size": len(block)}}

    async def importer(call, incoming, operation):
        operations.append(operation.id)
        count = await operation.parse(
            incoming, parser, call.archive.append_records, encoding="gzip"
        )
        return ZERO | {"records": count}

    service = PluginImports(host(archive_sessions, capacity(), importer=importer))
    file = tmp_path / "one.gz"
    file.write_bytes(gzip.compress(b"one record"))
    assert await service.file(PLUGIN, "file", file, media_type=MEDIA) == ZERO | {"records": 1}
    assert worker_threads and loop_thread not in worker_threads
    assert (await service.status(PLUGIN, operations[0])).summary["records"] == 1


async def test_file_batch_reports_writes_and_renews_the_lease_in_its_transaction(
    sessions, capacity, monkeypatch
):
    await seed_plugins(sessions, PLUGIN)
    tick = 0
    writes, fences, projections = [], [], []
    fence, worked = ImportLease.fence, ImportLease.worked
    monkeypatch.setattr(plugin_ingress, "time", SimpleNamespace(monotonic=lambda: tick))

    def observe_work(lease):
        worked(lease)
        writes.append(tick)

    async def observe_fence(lease, session):
        await fence(lease, session)
        fences.append((tick, session))

    async def project(session, binding, output):
        projections.append((session, output.record_id))

    monkeypatch.setattr(ImportLease, "worked", observe_work)
    monkeypatch.setattr(ImportLease, "fence", observe_fence)

    async def importer(call, incoming, operation):
        nonlocal tick
        async for _ in incoming:
            pass
        async with call.archive.batch() as batch:
            tick = 3
            assert await batch.append_records([]) == []
            tick = 5
            (receipt,) = await batch.append_records(
                [{"kind": "fixture", "key": "cube", "body": {"edges": 12}}]
            )
            tick = 20
            await batch.project("scalar_metrics", {"value": 12}, record_id=receipt.id, key="cube")
            tick = 21
            await batch.project("scalar_metrics", {"value": 12}, record_id=receipt.id, key="cube")
        assert projections == [(fences[0][1], receipt.id)] * 2
        return ZERO | {"records": 1}

    registered = host(sessions, capacity(), importer=importer)
    service = PluginImports(
        replace(registered, archive_context=lambda _: ArchiveContext(projection_writer=project))
    )
    assert await service.upload(PLUGIN, "file", HEADERS, chunks(b"cube")) == ZERO | {"records": 1}
    assert writes == [5, 20, 21]
    assert fences == [(0, projections[0][0]), (20, projections[0][0])]


async def test_stalled_callback_reports_terminal_failure_and_releases_file_lease(
    archive_sessions, capacity
):
    seen = []

    async def stall(call, incoming, operation):
        seen.append(operation.id)
        await asyncio.Event().wait()

    h = replace(host(archive_sessions, capacity(), importer=stall), idle_seconds=0.08)
    service = PluginImports(h)
    with pytest.raises(IngressError, match="import_stalled"):
        await asyncio.wait_for(service.upload(PLUGIN, "file", HEADERS, chunks(b"x")), 3)
    assert (await service.status(PLUGIN, seen[0])).stage == "failed"
    lease = await service.acquire(PLUGIN, "file", 10, 400)
    await lease.finish(result=ZERO)


async def test_import_that_returns_during_a_lease_renewal_lets_the_renewal_commit(
    archive_sessions, capacity, monkeypatch
):
    """A renewal cancelled inside its transaction can keep SQLite's write lock past `finish`."""
    renewing, interrupted, seen = asyncio.Event(), [], []
    fence = ImportLease.fence

    async def held_fence(self, session):
        await fence(self, session)
        await session.flush()
        renewing.set()
        try:
            # The renewal holds the write lock here while the import returns.
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            interrupted.append(self.id)
            raise

    async def returns_during_renewal(call, incoming, operation):
        seen.append(operation.id)
        assert [chunk async for chunk in incoming] == [b"x"]
        await renewing.wait()
        return ZERO

    monkeypatch.setattr(ImportLease, "fence", held_fence)
    registered = host(archive_sessions, capacity(), importer=returns_during_renewal)
    service = PluginImports(replace(registered, idle_seconds=1.5))
    assert await asyncio.wait_for(service.upload(PLUGIN, "file", HEADERS, chunks(b"x")), 10) == ZERO
    assert interrupted == []
    assert (await service.status(PLUGIN, seen[0])).stage == "complete"


async def test_closed_batch_and_call_preserve_only_authorized_payload(archive_sessions, capacity):
    saved = []

    async def cb(call, incoming, operation):
        assert not operation.cancelled
        data = b"".join([chunk async for chunk in incoming])
        for fragment in [data[:1], data[1:]]:
            await call.archive.append_payload(fragment, media_type=MEDIA)
        async with call.archive.batch() as batch:
            saved.append(batch)
        with pytest.raises(IngressError, match="import_transaction"):
            await saved[0].append_records([])
        return ZERO

    svc = PluginImports(host(archive_sessions, capacity(slots=1), importer=cb))
    assert await svc.upload(PLUGIN, "file", HEADERS, chunks(b"ab")) == ZERO
    with pytest.raises(IngressError, match="import_closed"):
        await saved[0].project("points", {}, record_id="old", key="old")
    async with archive_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PluginPayload)) == 2


async def test_idle_empty_chunks_invalid_input_and_bounded_summary_are_safe():
    from app.services.providers.plugin_ingress import BodyStream, private_headers, summary

    async def empty_forever():
        while True:
            yield b""

    for source, declared, reason in (
        (empty_forever(), None, "stream_timeout"),
        (chunks("bad"), None, "invalid_chunk"),
        (chunks(b"long"), 2, "invalid_length"),
    ):
        with pytest.raises(IngressError, match=reason):
            _ = [part async for part in BodyStream(source, 20, declared, 0.01).read()]
    for invalid in (ZERO | {"new": True}, ZERO | {"status": "private diagnostic"}, {}, None):
        with pytest.raises(IngressError, match="invalid_import_summary"):
            summary(invalid)
    with pytest.raises(IngressError, match="invalid_metadata"):
        private_headers([(b"automation-id", b"\x00")])


async def test_stream_must_finish_before_the_caller_receives_success(archive_sessions, capacity):
    async def cb(call, incoming, operation):
        await anext(incoming)
        return ZERO

    svc = PluginImports(host(archive_sessions, capacity(), importer=cb))
    with pytest.raises(IngressError, match="incomplete_import"):
        await svc.upload(PLUGIN, "file", HEADERS, chunks(b"one", b"two"))
    with pytest.raises(IngressError, match="handler_unavailable"):
        await svc.upload(PLUGIN, "missing", HEADERS, chunks(b"one"))
    with pytest.raises(IngressError, match="invalid_filename"):
        await svc.upload(
            PLUGIN, "file", HEADERS + 2 * [(b"x-healthos-export-filename", b"a")], chunks()
        )


async def test_importer_enforces_ratio_and_uncompressed_ceiling(archive_sessions, capacity):
    import gzip

    async def importer(call, incoming, operation):
        def size(blocks):
            yield {"key": "sample", "kind": "size", "body": {"size": sum(map(len, blocks))}}

        count = await operation.parse(incoming, size, call.archive.append_records, encoding="gzip")
        return ZERO | {"records": count}

    svc = PluginImports(host(archive_sessions, capacity(), importer=importer, upload=1024))
    repetitive = gzip.compress(b"a" * 4080)
    assert len(repetitive) * 100 < 4080 <= 4096
    with pytest.raises(IngressError, match="import_failed"):
        await svc.upload(PLUGIN, "file", HEADERS, chunks(repetitive))

    sample = bytes(range(256)) * 16
    data = gzip.compress(sample)
    assert len(data) <= 1024 and len(sample) == 4096 < len(data) * 100
    assert await svc.upload(PLUGIN, "file", HEADERS, chunks(data)) == ZERO | {"records": 1}
    oversized = gzip.compress(sample + b"a")
    assert len(oversized) <= 1024 and 4097 < len(oversized) * 100
    with pytest.raises(IngressError, match="import_failed"):
        await svc.upload(PLUGIN, "file", HEADERS, chunks(oversized))
