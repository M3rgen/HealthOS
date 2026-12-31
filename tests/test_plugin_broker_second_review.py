"""Regressions from the second SDK broker review."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.plugin_broker_peer import BOOTSTRAP, IDENTITY
from support.plugin_process_peer import call_payload
from test_plugin_archive import capacity as capacity
from test_plugin_broker_transactions import broker, invoke, make_call, running_worker, state
from test_plugin_sending import PLUGIN, URL, base_send, registry, seed, service

from app.core.plugin_http import OfflineTransport
from app.core.plugin_http_types import Response
from app.core.plugin_sdk import PayloadReceipt
from app.core.plugin_sdk_protocol import Op, SdkError
from app.core.plugin_wire import Kind
from app.db.base import Base
from app.models.plugin_archive import PluginPayload
from app.models.plugins import PluginSendDelivery, PluginSendGrant
from app.plugin_context import Database
from app.plugin_sdk_broker import OutcomeUnknown
from app.services.archive.plugin_payloads import archive_receipt_id
from app.services.archive.plugin_records import ArchiveContext, PluginArchiveBatch
from app.services.archive.plugin_streams import ArchiveCapacityError
from app.services.operations import plugin_process
from app.services.operations import plugin_transaction_handles as handles
from app.services.operations.plugin_sending import (
    DeliveryAttempt,
    DeliveryHttp,
    Intent,
    SendError,
    SendRequest,
    payload,
)
from app.services.providers.plugin_ingress import (
    DeliveryArchiveAccess,
    FileArchiveAccess,
    IngressArchive,
)


@pytest.fixture
def sqlite_database_path(tmp_path):
    return tmp_path / "second-review.db"


@pytest.mark.parametrize("via_batch", [False, True])
async def test_long_legacy_receipts_fit_both_replies(sessions, capacity, monkeypatch, via_batch):
    call = await make_call(sessions, capacity)
    identity = archive_receipt_id("legacy:" + "\x01" * 121)

    async def old_versions(session, versions):
        return dict.fromkeys(versions, identity)

    call.archive.legacy = SimpleNamespace(record_versions=old_versions)
    async with running_worker(monkeypatch) as worker:
        reply = await invoke(worker, call, "bulk-receipts", via_batch)
    assert reply.payload == {"value": [2000, 1]}
    assert await state(sessions) == (0, 0, 0)


@pytest.mark.parametrize("is_batch", [False, True])
@pytest.mark.parametrize("lose_commit_ack", [False, True])
async def test_wrapped_independent_write_is_tracked(
    sessions, capacity, monkeypatch, is_batch, lose_commit_ack
):
    call = await make_call(sessions, capacity)
    call.db = SimpleNamespace(transaction=call.db.transaction, sessions=sessions)
    if is_batch:
        call.archive = SimpleNamespace(batch=call.archive.batch, sessions=sessions)
    slot, args = independent_write(is_batch)
    instance = broker(call)
    async with running_worker(monkeypatch) as worker:
        payload = call_payload(slot, args=args)
        if lose_commit_ack:
            with pytest.raises(OutcomeUnknown, match="^outcome_unknown$"):
                await instance.invoke(
                    commit_timeout(worker, monkeypatch, sessions.kw["bind"]), payload
                )
        else:
            assert (await instance.invoke(worker.request, payload)).kind is Kind.OK
    assert await state(sessions) == ((0, 1, 0) if is_batch else (1, 0, 0))
    assert instance.may_have_committed


def independent_write(is_batch):
    if is_batch:
        return "batch-only", []
    return "sql", [[["INSERT INTO fixture_ledger VALUES ('imaginary')", {}]]]


def commit_timeout(worker, monkeypatch, engine):
    dialect = engine.sync_engine.dialect
    commit = dialect.do_commit

    def lose_ack(connection):
        commit(connection)
        raise TimeoutError

    async def request(kind, payload, *, deadline, handler):
        async def arm(scope):
            if scope.frame.payload.get("op") not in {
                Op.TX_END,
                Op.BATCH_END,
                Op.ARCHIVE_PAYLOAD,
                Op.HTTP_REQUEST,
            }:
                return await handler(scope)
            with monkeypatch.context() as patch:
                patch.setattr(dialect, "do_commit", lose_ack)
                return await handler(scope)

        return await worker.request(kind, payload, deadline=deadline, handler=arm)

    return request


@pytest.mark.parametrize("slot", ["sql", "archive-body"])
async def test_standard_write_timeout_after_commit_is_unknown(
    sessions, capacity, monkeypatch, slot
):
    call = await make_call(sessions, capacity)
    args = independent_write(False)[1] if slot == "sql" else []
    engine = sessions.kw["bind"]
    async with running_worker(monkeypatch) as worker:
        instance = broker(call)
        with pytest.raises(OutcomeUnknown, match="^outcome_unknown$"):
            await instance.invoke(
                commit_timeout(worker, monkeypatch, engine), call_payload(slot, args=args)
            )
    assert instance.commits.unknown
    if slot == "sql":
        assert await state(sessions) == (1, 0, 0)
    else:
        async with sessions() as session:
            [stored] = (await session.scalars(select(PluginPayload))).all()
            assert stored.body_size == 70001


@pytest.mark.checkout_limit
@pytest.mark.parametrize("is_batch", [False, True])
async def test_self_owned_port_checkout_uses_same_deadline(
    tmp_path, capacity, monkeypatch, is_batch
):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'single.db'}", pool_size=1, max_overflow=0
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        call = await make_call(sessions, capacity)

        @asynccontextmanager
        async def batch():
            async with sessions.begin() as session:
                await session.execute(text("SELECT 1"))
                yield PluginArchiveBatch(original_archive, session)

        original_archive = call.archive
        if is_batch:
            call.archive = SimpleNamespace(batch=batch, sessions=sessions)
        slot = "batch-only" if is_batch else "archive-body"
        async with running_worker(monkeypatch) as worker:
            async with engine.connect() as blocker:
                assert not blocker.closed
                async with asyncio.timeout(1):
                    reply = await invoke(worker, call, slot)
                assert reply.payload == {"code": "transaction_busy"}
                assert engine.pool.checkedout() == 1
            assert (await invoke(worker, call, slot)).kind is Kind.OK
    finally:
        await engine.dispose()


async def test_borrowed_session_only_idles(sessions, capacity, monkeypatch):
    monkeypatch.setattr(handles, "IDLE_SECONDS", 0.12)
    reached = asyncio.Event()

    async def pause(**kwargs):
        reached.set()
        await asyncio.Event().wait()

    call = await make_call(sessions, capacity, http=SimpleNamespace(request=pause))
    async with running_worker(monkeypatch) as worker, sessions.begin() as unit:
        await unit.execute(text("INSERT INTO fixture_ledger VALUES ('imaginary-owner')"))
        with pytest.raises(SdkError, match="^transaction_idle$"):
            async with asyncio.timeout(1):
                await invoke(worker, call, "pause-without-transaction", borrowed_session=unit)
        assert reached.is_set() and unit.in_transaction()
    assert await state(sessions) == (1, 0, 0)


async def test_child_close_keeps_physical_root_active(sessions, capacity, monkeypatch):
    monkeypatch.setattr(handles, "IDLE_SECONDS", 0.15)
    call = await make_call(sessions, capacity)
    original = call.archive.batch

    @asynccontextmanager
    async def slow_batch(**options):
        async with original(**options) as batch:
            yield batch
            await asyncio.sleep(0.35)

    call.archive.batch = slow_batch
    async with running_worker(monkeypatch) as worker:
        reply = await invoke(worker, call, "atomic", False)
    assert reply.kind is Kind.OK
    assert await state(sessions) == (1, 1, 1)


def ingress(call, access, reservation=None):
    archive = call.archive
    return IngressArchive(
        SimpleNamespace(sessions=archive.sessions, admission=archive.admission),
        archive.binding,
        context=ArchiveContext(reservation=reservation),
        channel="imaginary",
        access=access,
    )


async def test_direct_port_keeps_borrowed_physical_root_active(sessions, capacity, monkeypatch):
    monkeypatch.setattr(handles, "IDLE_SECONDS", 0.15)
    call = await make_call(sessions, capacity)
    body = b"z"
    receipt = PayloadReceipt("imaginary", sha256(body).hexdigest(), len(body))
    async with running_worker(monkeypatch) as worker, sessions.begin() as unit:
        call.archive = ingress(call, DeliveryArchiveAccess(unit, receipt))
        original = call.archive.append_payload

        async def slow_append(*args, **kwargs):
            await asyncio.sleep(0.35)
            return await original(*args, **kwargs)

        call.archive.append_payload = slow_append
        async with call.db.use(unit) as tx:
            reply = await invoke(worker, call, "copied-archive-body", 1, borrowed_transaction=tx)
    assert reply.payload == {"value": [receipt.id, len(body)]}


@pytest.mark.parametrize("mismatch", [False, True])
async def test_captured_copy_needs_no_second_archive_slot(
    sessions, capacity, monkeypatch, mismatch
):
    body = b"z" * 65537
    receipt = PayloadReceipt("imaginary", sha256(body).hexdigest(), len(body))
    call = await make_call(sessions, lambda: capacity(slots=1), body=body)
    admission = call.archive.admission
    async with running_worker(monkeypatch) as worker, sessions.begin() as unit:
        call.archive = ingress(call, DeliveryArchiveAccess(unit, receipt))
        with admission.reserve(len(body)) as lease:
            admission.begin_write(lease)
            admission.charge(lease, len(body))
            reply = await invoke(worker, call, "copied-archive-body", len(body), mismatch)
    if mismatch:
        assert reply.payload == {"code": "delivery_payload_mismatch"}
    else:
        assert reply.payload == {"value": [receipt.id, len(body)]}


@pytest.mark.parametrize("expired", [False, True])
async def test_existing_archive_reservation_checked_before_pull(
    sessions, capacity, monkeypatch, expired
):
    original_call = await make_call(sessions, capacity)
    admission = original_call.archive.admission
    pulls = []

    async def fence(session):
        return None

    access = FileArchiveAccess(fence, fence, lambda: None, 1.0)
    async with running_worker(monkeypatch) as worker:
        with admission.reserve(140002) as lease:
            call = SimpleNamespace(**vars(original_call))
            call.archive = ingress(original_call, access, lease)
            if not expired:
                assert (await invoke(worker, call, "copied-archive-body", 75000)).kind is Kind.OK
                reply = await watch_pulls(worker, call, pulls, "copied-archive-body", 70001)
        if expired:
            reply = await watch_pulls(worker, call, pulls, "copied-archive-body", 70001)
    expected = "archive_reservation_required" if expired else "archive_body_limit"
    assert reply.payload == {"code": expected}
    assert pulls == []


async def test_cancelled_attachment_returns_unspent_reservation(sessions, capacity, monkeypatch):
    call = await make_call(sessions, capacity)
    admission = call.archive.admission
    pulling = asyncio.Event()

    async def fence(session):
        return None

    async def stall():
        pulling.set()
        await asyncio.Event().wait()

    async with running_worker(monkeypatch) as worker:
        with admission.reserve(70001) as lease:
            call.archive = ingress(call, FileArchiveAccess(fence, fence, lambda: None, 1.0), lease)
            task = asyncio.create_task(
                watch_pulls(worker, call, [], "copied-archive-body", 70001, on_pull=stall)
            )
            try:
                await asyncio.wait_for(pulling.wait(), timeout=2)
                with pytest.raises(ArchiveCapacityError, match="^archive_reservation_required$"):
                    admission.begin_write(lease)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            reply = await invoke(worker, call, "copied-archive-body", 70001)
            assert reply.payload["value"][1] == 70001


async def watch_pulls(worker, call, pulls, slot, *args, on_pull=None):
    async def request(kind, body, *, deadline, handler):
        async def observe(scope):
            async def pull(kind, payload, **kwargs):
                pulls.append(kind)
                if on_pull is not None:
                    assert kind is Kind.NEXT
                    await on_pull()
                return await scope.request(kind, payload, **kwargs)

            return await handler(
                SimpleNamespace(frame=scope.frame, deadline=scope.deadline, request=pull)
            )

        return await worker.request(kind, body, handler=observe, deadline=deadline)

    return await broker(call).invoke(request, call_payload(slot, args=list(args)))


async def test_executor_rejection_releases_lease_inside_real_call(monkeypatch):
    bootstrap = BOOTSTRAP.replace(
        "entry(sys.argv)",
        "from app.plugin_sdk_remote import _WORKERS\n_WORKERS.shutdown()\nentry(sys.argv)",
    )
    monkeypatch.setattr(plugin_process, "_BOOTSTRAP", bootstrap)
    size, observed = 0, []

    @asynccontextmanager
    async def lease():
        nonlocal size
        size += 1
        try:
            yield
        finally:
            size -= 1

    async def phase(**kwargs):
        observed.append(size)
        return SimpleNamespace(status_code=200, headers={}, body=b"")

    call = SimpleNamespace(plugin_id="example.broker", http=SimpleNamespace(request=phase))
    worker = await plugin_process.PluginProcess.start(IDENTITY)
    try:
        reply = await invoke(worker, call, "rejected-work", work_lease=lease)
    finally:
        await worker.close()
    assert reply.payload == {"value": None}
    assert observed == [0]
    assert size == 0


async def test_delivery_error_name_does_not_prove_a_write(sessions, capacity, monkeypatch):
    call = await make_call(sessions, capacity)

    async def existing(method, url, options):
        async with sessions() as session:
            await session.scalar(text("SELECT 1"))
        raise SendError("delivery_unavailable")

    call.http = DeliveryHttp(existing)
    instance = broker(call)
    async with running_worker(monkeypatch) as worker:
        reply = await instance.invoke(worker.request, call_payload("delivery-error", args=[]))
    assert reply.payload == {"code": "delivery_unavailable"}
    assert not instance.commits.confirmed
    assert await state(sessions) == (0, 0, 0)


@pytest.mark.parametrize("case", ["existing", "fence", "commit-timeout"])
async def test_real_delivery_claim_reports_only_its_own_commit(sessions, monkeypatch, case):
    await check_real_delivery_claim(sessions, monkeypatch, case)


async def check_real_delivery_claim(sessions, monkeypatch, case):
    await seed(sessions)
    sending = service(sessions, registry(base_send), OfflineTransport(), resolver=lambda _: ())
    await sending.enable(PLUGIN, "summary", endpoint=URL)
    owner, descriptor, approval = sending.resolve(PLUGIN, "summary")
    async with sessions() as session:
        grant = await session.get(PluginSendGrant, (PLUGIN, "summary"))
    intent = Intent(
        owner,
        descriptor,
        approval,
        {},
        SendRequest("imaginary-delivery"),
        grant.epoch,
        lambda: True,
    )
    wire = []

    async def post(*args):
        wire.append(True)
        return Response(200, {}, b"imaginary")

    monkeypatch.setattr(sending, "post", post)
    if case == "existing":
        await sending.exchange(intent, payload({"json": {"phase": "delivery"}}))
    elif case == "fence":
        claim = sending.claim

        async def changed_fence(*args):
            receipt, _ = await claim(*args)
            return receipt, "imaginary-changed-fence"

        monkeypatch.setattr(sending, "claim", changed_fence)
    attempt = DeliveryAttempt(sending, intent)
    call = SimpleNamespace(
        plugin_id=PLUGIN, db=Database(sessions, PLUGIN), http=DeliveryHttp(attempt.issue)
    )
    instance = broker(call)
    async with running_worker(monkeypatch) as worker:
        request = call_payload("delivery-error", args=[URL])
        if case == "commit-timeout":
            with pytest.raises(OutcomeUnknown, match="^outcome_unknown$"):
                await instance.invoke(
                    commit_timeout(worker, monkeypatch, sessions.kw["bind"]), request
                )
            assert instance.commits.unknown
        else:
            reply = await instance.invoke(worker.request, request)
            code = "delivery_unavailable" if case == "existing" else "delivery_conflict"
            assert reply.payload == {"code": code}
            assert instance.commits.confirmed is (case == "fence")
    async with sessions() as session:
        [row] = (await session.scalars(select(PluginSendDelivery))).all()
        assert row.status == ("delivered" if case == "existing" else "issuing")
    assert len(wire) == int(case == "existing")


@pytest.mark.parametrize("phase", ["execute", "close"])
async def test_columnless_portal_cleanup_on_interruption(phase):
    from app.db.dialect import _execute_columnless

    reached, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def execute(*args):
        if phase == "execute":
            reached.set()
            await release.wait()
        return [], b"UPDATE 0", True

    async def close(driver_timeout):
        if phase == "close":
            reached.set()
            await release.wait()
        closed.set()

    async def open_portal(*args):
        return SimpleNamespace(
            _state=object(),
            _portal_name="imaginary",
            _close_portal=close,
            _connection=SimpleNamespace(_protocol=SimpleNamespace(execute=execute)),
        )

    adapted = SimpleNamespace(_transaction=object())
    prepared = SimpleNamespace(cursor=open_portal)
    task = asyncio.create_task(_execute_columnless(adapted, prepared, ()))
    try:
        await asyncio.wait_for(reached.wait(), timeout=1)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
    assert closed.is_set()
