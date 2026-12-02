"""Verify production read and publication boundaries against a migrated PostgreSQL database."""

import asyncio
import struct

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from support.metric_runtime import (
    LATE,
    METRIC,
    OWNER,
    REFERENCE,
    WINDOW,
    compute,
    history,
    make_host,
    record,
    record_measurement,
    refresh,
    register,
)
from support.plugin_lifecycle_worker import with_test_dispatch

from app.models.plugin_metric_history import PluginMetricResult
from app.models.state import RawHealthData
from app.services.dashboard_views import host_health_read
from app.services.interpretation.metric_publication import civil_read_window

pytestmark = pytest.mark.integration


async def test_reader_origin_persists_and_deduplicates_in_postgres(pg_sessions):
    from support.metric_runtime import KEY
    from test_plugin_health_reader_evidence import VALUE, reader_day, reader_publication

    from app.services.interpretation.metric_publication import HistoryQuery, history_page
    from app.services.operations.metric_history_store import HistoryOwner, MetricHistoryStore

    store = MetricHistoryStore(pg_sessions)
    first, second = await asyncio.gather(
        store.append(reader_publication()),
        store.append(reader_publication(cutoff="2042-01-10T00:00:00.000000Z")),
    )
    assert first.id == second.id and first.input_digest == second.input_digest
    owner = HistoryOwner(OWNER, KEY)
    witness = reader_day()
    for detail in ("full", "summary"):
        [item] = (await history_page(store, owner, HistoryQuery(METRIC, detail=detail))).items
        assert item.provenance == "host_read" and item.evidence == witness.evidence
        for read in item.selection:
            assert read.groups[0].selected == witness.selected
        assert item.value == VALUE
    async with pg_sessions() as session:
        bits = await session.scalar(
            select(func.float8send(PluginMetricResult.value)).where(
                PluginMetricResult.id == first.id
            )
        )
        assert bits == struct.pack(">d", VALUE)


async def test_runtime_reads_use_independent_repeatable_read_transactions(
    pg_sessions, tmp_path, monkeypatch
):
    host = make_host(pg_sessions, tmp_path)
    await record_measurement(pg_sessions)
    load = host_health_read.read_host_health
    reads = []
    bindings = []
    pending = host.contexts.builder(record(["sources"], owner="example.fixture-reader"), {})

    async def unused(*_args):
        pytest.fail("newly registered daily reader ran in an existing callback")

    pending.context.readers.add(
        "day",
        source_code="example.fixture-reader",
        label={"en": "Sample", "tr": "Örnek"},
        daily=unused,
    )
    later = pending.seal()

    async def interleave(session, request, **options):
        assert await session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"
        await session.scalar(select(func.count()).select_from(RawHealthData))
        if not reads:
            await record_measurement(pg_sessions, LATE)
        result = await load(session, request, **options)
        bindings.append((options["selection"], options["policy"]))
        reads.append((result["rows"][0]["value"], result["cutoff_at"]))
        return result

    monkeypatch.setattr(host_health_read, "read_host_health", interleave)

    async def metric(call, _window):
        first = await call.health.daily("resting_bpm", window=WINDOW)
        host.registry.publish(with_test_dispatch(later))
        host.settings.source_precedence_health = "GARMIN,FITBIT"
        second = await call.health.daily("resting_bpm", window=WINDOW)
        return call.metrics.result(
            value=second.rows[0].value, inputs=(first.ref, second.ref), parameters={}
        )

    register(host, metric)
    await refresh(host)
    assert [value for value, _ in reads] == [REFERENCE, LATE]
    assert bindings[0][0] is bindings[1][0] and bindings[0][1] is bindings[1][1]
    assert reads[0][1] < reads[1][1]
    [row] = (await history(host, window=WINDOW)).items
    assert row.value == LATE and row.evidence.count == 2
    assert {read.cutoff_at for read in row.selection} == {stamp for _, stamp in reads}
    assert row.cutoff_us == int((await cutoff_at_database(pg_sessions, reads[1][1])) * 1_000_000)


async def cutoff_at_database(sessions, cutoff):
    async with sessions() as session:
        return await session.scalar(
            text("SELECT extract(epoch FROM CAST(:cutoff AS text)::timestamptz)"),
            {"cutoff": cutoff},
        )


async def test_parallel_refresh_commits_once_and_persists_binary64_history(pg_sessions, tmp_path):
    host = make_host(pg_sessions, tmp_path)
    register(host, compute)
    await record_measurement(pg_sessions)
    await asyncio.gather(refresh(host), refresh(host))
    [original] = (await history(host, window=WINDOW)).items
    await record_measurement(pg_sessions, LATE)
    await refresh(host)
    await host.shutdown()

    restarted = make_host(pg_sessions, tmp_path / "new-process")
    register(restarted, compute)
    latest, prior = (await history(restarted, window=WINDOW)).items
    assert latest.value == LATE and latest.result_version == 2 and prior == original

    async with pg_sessions() as session:
        result = await session.execute(
            select(PluginMetricResult.result_version, func.float8send(PluginMetricResult.value))
            .where(PluginMetricResult.plugin_id == OWNER)
            .order_by(PluginMetricResult.result_version)
        )
        assert [(version, bits.hex()) for version, bits in result] == [
            (1, struct.pack(">d", REFERENCE).hex()),
            (2, struct.pack(">d", LATE).hex()),
        ]


@pytest.mark.parametrize("finish", ["commit", "rollback"])
async def test_drain_waits_for_admitted_database_publication(
    pg_sessions, tmp_path, monkeypatch, finish
):
    host = make_host(pg_sessions, tmp_path)
    register(host, compute)
    await record_measurement(pg_sessions)
    entered = asyncio.Event()
    continue_write = asyncio.Event()
    original = AsyncSession.commit

    async def guarded_commit(session):
        assert await session.scalar(text("SHOW transaction_read_only")) == "off"
        entered.set()
        await continue_write.wait()
        if finish == "rollback":
            await session.rollback()
            raise RuntimeError("fixture rollback")
        await original(session)

    monkeypatch.setattr(AsyncSession, "commit", guarded_commit)
    publication = asyncio.create_task(
        host.contexts.metrics.refresh(OWNER, METRIC, civil_read_window(WINDOW))
    )
    await asyncio.wait_for(entered.wait(), 5)
    host.registry.withdraw(OWNER)
    drain = asyncio.create_task(host.runtime.drain(OWNER))
    await asyncio.sleep(0)
    assert not drain.done() and not publication.done()
    async with pg_sessions() as session:
        assert not await session.scalar(select(PluginMetricResult.id))
    continue_write.set()
    if finish == "rollback":
        with pytest.raises(RuntimeError, match="^fixture rollback$"):
            await publication
    else:
        await publication
    await asyncio.wait_for(drain, 5)
    async with pg_sessions() as session:
        rows = list(await session.scalars(select(PluginMetricResult)))
    assert len(rows) == int(finish == "commit")
    if rows:
        assert rows[0].value == REFERENCE and rows[0].result_version == 1


@pytest.mark.parametrize("end", ["cancel", "timeout"])
async def test_job_cleanup_cannot_start_a_postgres_publication(pg_sessions, tmp_path, end):
    from dataclasses import replace

    from support.metric_runtime import legacy

    from app.services.synchronization.plugin_runtime import PluginRuntimeError

    host = make_host(pg_sessions, tmp_path)
    entered = asyncio.Event()

    async def job(call):
        try:
            entered.set()
            await asyncio.Future()
        finally:
            await call.metrics.refresh(METRIC, window=WINDOW)

    async def metric(_call, _window):
        return legacy(35)

    configured = register(
        host,
        metric,
        extensions=("jobs",),
        configure=lambda ctx: ctx.jobs.add("refresh", job, interval_seconds=120),
    )
    if end == "timeout":
        host.runtime.budgets = replace(host.runtime.budgets, job_seconds=0.1)
    worker = asyncio.create_task(host.jobs.run(OWNER, "refresh", configured))
    await asyncio.wait_for(entered.wait(), 5)
    if end == "cancel":
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 5)
    else:
        with pytest.raises(PluginRuntimeError, match="^callback_timeout$"):
            await asyncio.wait_for(worker, 5)
    assert not (await history(host)).items


async def test_restricted_refresh_preserves_legacy_postgres_publication(pg_sessions, tmp_path):
    from support.metric_runtime import legacy

    from app.core.plugin_health_contract import HealthReadError
    from app.core.plugin_metric_contract import MetricHistoryError

    host = make_host(pg_sessions, tmp_path)

    async def metric(call, _window):
        with pytest.raises(HealthReadError, match="^read_context_unavailable$"):
            await call.health.daily("resting_bpm", window=WINDOW)
        with pytest.raises(MetricHistoryError, match="^read_context_unavailable$"):
            await call.metrics.history(METRIC)
        return legacy(31)

    register(host, metric)
    async with host.runtime.admit(OWNER):
        await host.events.context(OWNER).metrics.refresh(METRIC)

    [saved] = (await history(host)).items
    assert saved.provenance == "declared" and saved.value == 31


@pytest.mark.parametrize(
    "metric,field,value",
    [
        ("steps", "totalSteps", 12.375),
        ("spo2", "averageSpO2", 17.625),
    ],
)
async def test_new_daily_publications_keep_exact_witness_and_binary64(
    pg_sessions, tmp_path, metric, field, value
):
    from datetime import date

    from test_host_health_steps_spo2 import published

    from app.core.plugin_evidence_codec import evidence_for

    host = make_host(pg_sessions, tmp_path)
    async with pg_sessions.begin() as session:
        raw_id = await published(
            session, metric, field, value, day=date.fromisoformat(WINDOW.first)
        )

    async def measure(call, _window):
        page = await call.health.daily(metric, window=WINDOW)
        coverage = await call.health.coverage(metric, window=WINDOW)
        assert page.rows[0].evidence == coverage.evidence
        return call.metrics.result(value=page.rows[0].value, inputs=(page.ref,), parameters={})

    register(host, measure)
    await refresh(host)
    await host.shutdown()

    restarted = make_host(pg_sessions, tmp_path / "reader")
    register(restarted, measure)
    [saved] = (await history(restarted, window=WINDOW)).items
    assert saved.value == value and saved.evidence == evidence_for((raw_id,))
    [member] = saved.inputs.members
    assert member.metric == metric and member.validation_branch == f"{metric}.{field}"
    async with pg_sessions() as session:
        input_digest, bits = (
            await session.execute(
                select(
                    PluginMetricResult.input_digest, func.float8send(PluginMetricResult.value)
                ).where(PluginMetricResult.plugin_id == OWNER)
            )
        ).one()
        assert input_digest == saved.input_digest and bits == struct.pack(">d", value)
    await restarted.shutdown()
