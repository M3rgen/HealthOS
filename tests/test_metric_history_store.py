"""Run the store against file-backed SQLite with independent writer connections."""

import asyncio
import json
import struct
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text
from sqlalchemy.event import registry
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool
from support.metric_history import METRIC, OWNER, digest, prepared

from app.db.base import Base
from app.db.metric_history import (
    HISTORY_LOCK_NAMESPACE,
    LOCK_TIMEOUT_MS,
    history_lock_key,
    open_history_write,
)
from app.db.migration_lock import MIGRATION_LOCK_KEY
from app.db.postgres import LOCK_NAMESPACES
from app.services.operations import metric_history_store as history
from app.services.operations.metric_history_store import (
    HistoryOwner,
    MetricHistoryError,
    MetricHistoryStore,
)


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'history.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine)
    finally:
        await engine.dispose()


async def page(
    store, *, owner=OWNER, metric=METRIC, window=None, cursor=None, detail="full", limit=64
):
    return await store.page(owner, metric, window, cursor, detail, limit)


def encode(row):
    return json.dumps(
        asdict(row), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


async def test_same_input_reuses_the_original_record_and_conflict_never_writes(sessions):
    store = MetricHistoryStore(sessions)
    first = await store.append(prepared())
    second = await store.append(prepared(2, value=8.75))
    assert await store.append(replace(prepared(), cutoff_us=12345)) == first
    for changed in (
        replace(prepared(), result_digest=digest("different output")),
        replace(prepared(), window_stop_us=150),
        replace(prepared(3), timezone="Etc/UTC"),
    ):
        with pytest.raises(MetricHistoryError, match="^result_conflict$"):
            await store.append(changed)
    assert (first.result_version, second.result_version) == (1, 2)
    assert [row.value for row in (await page(store)).items] == [8.75, 4.125]
    reopened = MetricHistoryStore(sessions)
    assert (await page(reopened)).items == (second, first)


async def test_keyset_is_global_by_id_with_a_scoped_window_and_owner(sessions):
    store = MetricHistoryStore(sessions)
    a = await store.append(prepared())
    b = await store.append(prepared(window=2))
    c = await store.append(prepared(2))
    other = HistoryOwner(OWNER.plugin_id, digest("separate fixture owner"))
    d = await store.append(prepared(owner=other))
    e = await store.append(prepared(metric="alternate_counter"))
    first = await page(store, limit=1)
    assert first.items == (c,) and first.next_cursor == str(c.id)
    fresh = await store.append(prepared(3, window=2))
    assert (await page(store, limit=1)).items == (fresh,)
    assert (await page(store, cursor=first.next_cursor)).items == (b, a)
    window_page = await page(store, window=a.window_key, limit=1)
    assert window_page.items == (c,) and window_page.next_cursor == str(c.id)
    tail = await page(store, window=a.window_key, cursor=window_page.next_cursor)
    assert tail.items == (a,) and tail.next_cursor is None
    assert (await page(store, owner=other)).items == (d,)
    assert not (await page(store, owner=other, cursor=first.next_cursor)).items
    assert (await page(store, metric=e.local_id)).items == (e,)
    stranger = HistoryOwner("fixture.stranger", OWNER.owner_key)
    assert not (await page(store, owner=stranger)).items


@pytest.mark.parametrize(
    "cursor", ["", "0", "-1", "+1", " 1", "١", "1.5", "1" * 21, str(2**63), True]
)
async def test_invalid_cursor_fails_before_opening_a_session(cursor):
    with pytest.raises(MetricHistoryError, match="^invalid_cursor$"):
        await page(MetricHistoryStore(None), cursor=cursor)


@pytest.mark.parametrize("limit", [False, 0, 65, 1.5])
async def test_page_limits_fail_before_opening_a_session(limit):
    with pytest.raises(MetricHistoryError, match="^metric_output_budget$"):
        await page(MetricHistoryStore(None), limit=limit)


async def test_double_precision_zero_missing_and_integer_boundary_round_trip(sessions):
    store = MetricHistoryStore(sessions)
    numbers = (2**53, -(2**53), -0.0, 0, float.fromhex("0x0.0000000000001p-1022"), None)
    for number, value in enumerate(numbers, 1):
        await store.append(prepared(number, value=value))
    items = (await page(store)).items
    assert [item.result_version for item in items] == list(range(len(numbers), 0, -1))
    for row, expected in zip(reversed(items), numbers, strict=True):
        if expected is None:
            assert row.value is None and row.missing_reason == "unavailable"
        else:
            assert type(row.value) is float
            assert struct.pack("!d", row.value) == struct.pack("!d", expected or 0.0)
    for invalid in (2**53 + 1, -(2**53 + 1), True, float("nan"), float("inf")):
        with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
            await store.append(prepared(9, value=invalid))
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        await store.append(replace(prepared(9), evidence={"count": 0}))
    assert (await page(store)).items == items


def large_members(number, *, unit_length=0):
    item = prepared(number)
    members = [{"fixture": "ç" * 15_000, "index": index} for index in range(6)]
    inputs = item.inputs | {"members": members, "count": 6}
    return replace(item, inputs=inputs, method_version="m" * unit_length or item.method_version)


async def test_entry_shrinks_members_and_full_page_resumes_at_its_byte_boundary(sessions):
    store = MetricHistoryStore(sessions)
    items = [await store.append(large_members(number)) for number in range(1, 5)]
    for index, item in enumerate(items, 1):
        assert item.inputs["members"] == large_members(index).inputs["members"][:4]
        assert item.inputs["complete"] is False and item.inputs["count"] == 6
        assert item.inputs["digest"] == prepared(index).inputs["digest"]
    first = await page(store)
    assert first.items == tuple(reversed(items[2:]))
    assert first.next_cursor == str(items[2].id)
    second = await page(store, cursor=first.next_cursor)
    assert second.items == tuple(reversed(items[:2])) and second.next_cursor is None
    assert all(len(encode(part)) <= history.FULL_PAGE_BYTES for part in (first, second))
    summary = await page(store, detail="summary")
    assert len(encode(summary)) <= history.SUMMARY_PAGE_BYTES and summary.next_cursor is None
    for full, short in zip(reversed(items), summary.items, strict=True):
        assert short.inputs == full.inputs | {"members": [], "complete": False}
        assert short.selection == full.selection and short.evidence == full.evidence


async def test_oversize_entry_or_summary_fails_without_truncating_required_fields(sessions):
    store = MetricHistoryStore(sessions)
    with pytest.raises(MetricHistoryError, match="^metric_output_budget$"):
        await store.append(large_members(1, unit_length=history.ENTRY_BYTES))
    assert not (await page(store)).items
    item = await store.append(large_members(1, unit_length=history.SUMMARY_PAGE_BYTES))
    with pytest.raises(MetricHistoryError, match="^metric_output_budget$"):
        await page(store, detail="summary")
    assert (await page(store)).items == (item,)


async def test_summary_byte_budget_shortens_pages(sessions):
    store = MetricHistoryStore(sessions)
    first = await store.append(large_members(1, unit_length=33_000))
    second = await store.append(large_members(2, unit_length=33_000))
    result = await page(store, detail="summary")
    assert [row.id for row in result.items] == [second.id]
    assert result.next_cursor == str(second.id)
    tail = await page(store, detail="summary", cursor=result.next_cursor)
    assert [row.id for row in tail.items] == [first.id] and tail.next_cursor is None
    assert len(encode(result)) <= history.SUMMARY_PAGE_BYTES


@pytest.mark.parametrize("budget", ["OWNER_ROWS", "METRIC_ROWS", "OWNER_BYTES", "METRIC_BYTES"])
async def test_exact_quota_allows_replay_and_preserves_earlier_rows(sessions, monkeypatch, budget):
    store = MetricHistoryStore(sessions)
    first = await store.append(prepared())
    async with sessions() as session:
        size = await session.scalar(text("SELECT entry_bytes FROM plugin_metric_results"))
    monkeypatch.setattr(history, budget, 1 if budget.endswith("ROWS") else size)
    assert await store.append(prepared()) == first
    metric = "alternate_counter" if budget.startswith("OWNER") else METRIC
    with pytest.raises(MetricHistoryError, match="^history_quota$"):
        await store.append(prepared(2, metric=metric))
    assert (await page(store)).items == (first,)
    if budget.startswith("METRIC"):
        alternate = await store.append(prepared(metric="alt_counter"))
        assert alternate.result_version == 1
    other = HistoryOwner(OWNER.plugin_id, digest("another owner"))
    assert (await store.append(prepared(owner=other))).result_version == 1


@pytest.mark.parametrize("mode", ["same", "different", "conflict", "owner-quota"])
async def test_two_sqlite_connections_serialize_dedup_version_and_quota(
    sessions, monkeypatch, mode
):
    holding, competing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    checked_out = []
    real_open = history.open_history_write

    async def coordinated_open(session, *owner):
        raw = await (await session.connection()).get_raw_connection()
        checked_out.append(raw.driver_connection)
        if len(checked_out) == 1:
            await real_open(session, *owner)
            holding.set()
            await release.wait()
        else:
            competing.set()
            await real_open(session, *owner)

    monkeypatch.setattr(history, "open_history_write", coordinated_open)
    if mode == "owner-quota":
        monkeypatch.setattr(history, "OWNER_ROWS", 1)
    second = {
        "same": prepared(),
        "different": prepared(2),
        "conflict": replace(prepared(), result_digest=digest("contradiction")),
        "owner-quota": prepared(2, metric="alternate_counter"),
    }[mode]
    store = MetricHistoryStore(sessions)
    async with asyncio.timeout(4), asyncio.TaskGroup() as tasks:
        first_task = tasks.create_task(store.append(prepared()))
        await holding.wait()

        async def compete():
            if mode in ("conflict", "owner-quota"):
                code = "result_conflict" if mode == "conflict" else "history_quota"
                with pytest.raises(MetricHistoryError, match=f"^{code}$"):
                    await store.append(second)
                return None
            return await store.append(second)

        second_task = tasks.create_task(compete())
        await competing.wait()
        release.set()
    assert len(checked_out) == 2 and checked_out[0] is not checked_out[1]
    first = first_task.result()
    other = second_task.result()
    if mode == "different":
        assert other.result_version == 2
        assert (await page(store)).items == (other, first)
    else:
        assert other == (first if mode == "same" else None)
        assert (await page(store)).items == (first,)


async def test_sqlite_busy_retries_whole_transaction_three_times(sessions, monkeypatch):
    waits, attempts = [], []
    engine = sessions.kw["bind"]

    def observe(*args):
        if args[2] == "BEGIN IMMEDIATE":
            attempts.append(args[0])

    async def wait(delay):
        waits.append(delay)

    monkeypatch.setattr(history, "asyncio", SimpleNamespace(sleep=wait))
    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        async with sessions.begin() as blocker:
            await blocker.execute(text("BEGIN IMMEDIATE"))
            store = MetricHistoryStore(sessions)
            with pytest.raises(MetricHistoryError, match="^history_busy$"):
                await store.append(prepared())
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
    assert len(attempts) == 4 and all(attempt is not attempts[0] for attempt in attempts[1:])
    assert waits == [0.025, 0.075]
    assert not (await page(store)).items
    assert (await store.append(prepared())).result_version == 1


async def test_commit_error_cannot_return_success_or_leak_driver_details(
    sessions, monkeypatch, caplog
):
    marker = "fixture-private-commit-details"
    attempts = 0

    async def fail_commit(self):
        nonlocal attempts
        attempts += 1
        raise DBAPIError("INSERT", {"marker": marker}, ValueError(marker))

    store = MetricHistoryStore(sessions)
    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", fail_commit)
        with pytest.raises(
            RuntimeError, match="^metric history database operation failed$"
        ) as caught:
            await store.append(prepared())
    assert attempts == 1 and caught.value.__suppress_context__
    assert marker not in str(caught.value) and marker not in caplog.text
    assert not (await page(store)).items
    assert (await store.append(prepared())).result_version == 1


def test_history_lock_is_reserved_separately_from_the_migration_session_lock(monkeypatch):
    assert HISTORY_LOCK_NAMESPACE == LOCK_NAMESPACES["metric_history"]
    assert list(LOCK_NAMESPACES.values()).count(HISTORY_LOCK_NAMESPACE) == 1
    assert HISTORY_LOCK_NAMESPACE != MIGRATION_LOCK_KEY >> 32
    assert history_lock_key(OWNER.plugin_id, OWNER.owner_key) != 0
    monkeypatch.setattr("app.db.metric_history.advisory_key", lambda _: 0)
    assert history_lock_key(OWNER.plugin_id, OWNER.owner_key) == 1


async def test_filtered_history_uses_the_same_id_key_for_order_and_cursor(sessions):
    store = MetricHistoryStore(sessions)
    older = await store.append(prepared())
    await store.append(prepared(window=2))
    newer = await store.append(prepared(2))
    statements = []

    def capture(_conn, _cursor, sql, _params, _ctx, _many):
        statements.append(sql)

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        first = await page(store, window=newer.window_key, limit=1)
        second = await page(store, window=newer.window_key, cursor=first.next_cursor)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert newer.id > older.id and newer.result_version == older.result_version + 1
    assert first.items == (newer,) and first.next_cursor == str(newer.id)
    assert second.items == (older,) and second.next_cursor is None
    reads = [sql for sql in statements if sql.startswith("SELECT")]
    assert len(reads) == 2 and all("ORDER BY plugin_metric_results.id DESC" in sql for sql in reads)
    assert "plugin_metric_results.id <" in reads[1]


@pytest.fixture
async def reuse_pool_id(request, sessions, monkeypatch):
    if not request.param:
        yield
        return

    old = create_async_engine("sqlite+aiosqlite://", poolclass=AsyncAdaptedQueuePool)
    pool_id = id(old.pool)
    try:
        async with async_sessionmaker(old)() as session:
            await open_history_write(session, "fixture.metric", "fixture-owner")
    finally:
        await old.dispose()

    # dispose() copies listeners to the replacement pool. Reuse the old address
    # in the event registry without depending on the allocator's timing.
    target = sessions.kw["bind"].pool
    monkeypatch.setattr(
        registry, "id", lambda obj: pool_id if obj is target else id(obj), raising=False
    )
    # Keep the replacement pool and its copied listener alive through the write.
    yield


@pytest.mark.parametrize(
    ("finish", "reuse_pool_id"),
    [
        pytest.param("success", False, id="success"),
        pytest.param("error", False, id="error"),
        pytest.param("cancel", False, id="cancel"),
        pytest.param("success", True, id="success-reused-pool-id"),
    ],
    indirect=["reuse_pool_id"],
)
@pytest.mark.usefixtures("reuse_pool_id")
async def test_history_writer_restores_sqlite_timeout_on_pool_return(sessions, monkeypatch, finish):
    async with sessions() as session:
        connection = await session.connection()
        physical = (await connection.get_raw_connection()).driver_connection
        await connection.exec_driver_sql("PRAGMA busy_timeout = 941")
    store = MetricHistoryStore(sessions)
    if finish == "success":
        await store.append(prepared())
    else:
        entered = asyncio.Event()

        async def fail_commit(session):
            connection = await session.connection()
            timeout = await connection.exec_driver_sql("PRAGMA busy_timeout")
            assert timeout.scalar_one() == LOCK_TIMEOUT_MS
            entered.set()
            if finish == "cancel":
                await asyncio.Future()
            raise DBAPIError("INSERT", {}, ValueError("fixture write failure"))

        monkeypatch.setattr(AsyncSession, "commit", fail_commit)
        write = asyncio.create_task(store.append(prepared()))
        await asyncio.wait_for(entered.wait(), 5)
        if finish == "cancel":
            write.cancel()
            with pytest.raises(asyncio.CancelledError):
                await write
        else:
            with pytest.raises(RuntimeError, match="^metric history database operation failed$"):
                await write
    async with sessions() as session:
        connection = await session.connection()
        assert (await connection.get_raw_connection()).driver_connection is physical
        timeout = await connection.exec_driver_sql("PRAGMA busy_timeout")
        assert timeout.scalar_one() == 941
    assert len((await page(store)).items) == (finish == "success")
