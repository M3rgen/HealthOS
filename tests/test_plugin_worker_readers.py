"""Verify worker-reader values, policy fences and nested health publication."""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock

import pytest
import time_machine
from derived_records import steps, store, summary
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from support.loop_clock import advance_loop_clock, stopped_loop_clock
from support.metric_runtime import (
    METRIC,
    REFERENCE,
    WINDOW,
    history,
    make_host,
    record_measurement,
    register,
)
from support.plugin_dispatch_project import project
from support.plugin_lifecycle_worker import WorkerSignal
from test_active_reader_integration import unhurried_read_budget as unhurried_read_budget
from test_plugin_dispatch_process import callback, context, dispatcher, in_process
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture
from typer.testing import CliRunner

from app.cli import main, plugin_host
from app.core import plugin_sdk as sdk
from app.core.plugin_evidence_codec import wire_data
from app.core.plugin_health_contract import ReaderOrigin, reader_witness
from app.core.plugin_metric_contract import decode_history
from app.core.plugin_wire import Kind, WorkerCode
from app.plugin_health_context import BoundHealth
from app.services.interpretation.metric_publication import civil_read_window
from app.services.operations.plugin_process_watch import CANCEL_GRACE
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker

OWNER = "fixture.worker"
PROVIDER = "PLUGIN:fixture.worker"
READERS = """
from app.core.plugin_sdk import (
    ArchiveBounds, CandidateKey, DailyRead, DailyValue, DeviceCandidate, DeviceMerge,
    HeartRead, SourceAvailability, SourceSelection,
)
SOURCE = "fixture.worker"
PROVIDER = "PLUGIN:fixture.worker"

async def daily(call, window):
    source = call.settings.get("source", SOURCE)
    days = {window.start.date(): {"steps": DailyValue(19, source, PROVIDER)}}
    return [DailyRead(days, [None, 2])]

async def heart_rate(call, window):
    return HeartRead([(window.start, 17, SOURCE)], SOURCE, True,
                     [(window.start, window.stop)], SOURCE)

async def workouts(call, window):
    return [dict(id="invented", exercise_type=None, start_time=window.start, end_time=window.stop,
                 duration_seconds=2, calories_kcal=None, distance_meters=0,
                 provider=PROVIDER, source_code=SOURCE, has_track=False)]

async def bounds(call, window):
    return ArchiveBounds(None, window.start.date())

async def devices(call, window):
    return [DeviceCandidate(CandidateKey(SOURCE, PROVIDER, "invented-device"), "Synthetic",
                            ("Former",), None, "other", None, window.stop, window.start,
                            ("invented",), {"sample": 4})]

async def availability(call, window):
    return SourceAvailability(SOURCE, PROVIDER, False, await bounds(call, window), "empty")

def select(items):
    keys = tuple(CandidateKey(item.source, item.provider, item.identity) for item in items)
    if not keys:
        return SourceSelection((CandidateKey("unrelated", PROVIDER, "invented"),))
    return SourceSelection(keys)

def merge(items):
    return [DeviceMerge(item.identity, (item.identity,), (item.identity.provider,), item.last_data)
            for item in items]

def setup(ctx):
    ctx.readers.add("synthetic-reader", source_code=SOURCE, label={"tr": "Test", "en": "Test"},
                    daily=daily, heart_rate=heart_rate, workouts=workouts, archive_bounds=bounds,
                    devices=devices, availability=availability, duplicate_policy=select,
                    source_match=select, merge_devices=merge)
"""


async def test_readers_and_sync_policies_round_trip(tmp_path, worker):
    await worker.load(project(tmp_path, READERS, extensions=("sources", "frontend")))
    dispatch = dispatcher(worker)
    local, registered = in_process(worker, READERS), worker.loaded.registrations
    window = sdk.ReadWindow(
        datetime(2090, 8, 18, tzinfo=UTC),
        datetime(2090, 8, 19, tzinfo=UTC),
        "UTC",
        ("steps",),
        (OWNER,),
    )
    results = {}
    for slot in ("daily", "heart_rate", "workouts", "archive_bounds", "devices", "availability"):
        result = await dispatch.read(
            callback(registered, "readers", slot=slot),
            slot,
            context(),
            window,
            deadline=deadline(),
        )
        results[slot] = result
        assert result == await callback(local, "readers", slot=slot)(context(), window)
    candidates = [sdk.SourceCandidate("invented", PROVIDER, OWNER, MappingProxyType({"value": 7}))]
    for slot in ("duplicate_policy", "source_match"):
        policy = callback(registered, "readers", slot=slot)
        assert await dispatch.workout_policy(
            policy,
            slot,
            candidates,
            deadline=deadline(),
        ) == callback(local, "readers", slot=slot)(candidates)
        with pytest.raises(ValueError, match="^invalid_source_selection$"):
            await dispatch.workout_policy(policy, slot, [], deadline=deadline())
    devices = results["devices"]
    assert await dispatch.device_policy(
        callback(registered, "readers", slot="merge_devices"),
        devices,
        deadline=deadline(),
    ) == callback(local, "readers", slot="merge_devices")(devices)
    with pytest.raises(ValueError, match="^reader_identity_mismatch$"):
        await dispatch.read(
            callback(registered, "readers", slot="daily"),
            "daily",
            context(settings={"source": "unowned"}),
            window,
            deadline=deadline(),
        )


async def test_reader_result_over_one_frame(tmp_path, worker):
    code = READERS.replace(
        "return HeartRead([(window.start, 17, SOURCE)], SOURCE, True,",
        "return HeartRead([(window.start, 17, SOURCE)] * 4100, SOURCE, True,",
    )
    await worker.load(project(tmp_path, code, extensions=("sources", "frontend")))
    window = sdk.ReadWindow(datetime(2090, 1, 1, tzinfo=UTC), datetime(2090, 1, 2, tzinfo=UTC))
    result = await dispatcher(worker).read(
        callback(worker.loaded.registrations, "readers", slot="heart_rate"),
        "heart_rate",
        context(),
        window,
        deadline=deadline(),
    )
    assert len(result.samples) == 4100
    assert result.samples[0] == (window.start, 17, OWNER)


HEALTH = """
from app.core.plugin_sdk import CivilWindow
WINDOW = CivilWindow("2004-03-19", "2004-03-20", "UTC")
METRIC = "pulse-index"

async def compute(call, window):
    step = await call.health.daily("steps", window=WINDOW)
    oxygen = await call.health.daily("spo2", window=WINDOW)
    coverage = await call.health.coverage("spo2", window=WINDOW)
    assert coverage.coverage.closed_with_value == 1
    return call.metrics.result(value=step.rows[0].value + oxygen.rows[0].value,
                               inputs=(step.rows[0].ref, oxygen.rows[0].ref), parameters={})

async def refresh(call):
    await call.metrics.refresh(METRIC, window=WINDOW)
    history = await call.metrics.history(METRIC, window=WINDOW)
    assert len(history.items) == 1 and history.items[0].value == 131

def setup(ctx):
    ctx.metrics.add(METRIC, compute, unit="points", method_version="fixture/1")
    ctx.jobs.add("synthetic-job", refresh, interval_seconds=120)
"""


@time_machine.travel("2004-03-20T12:00:00Z", tick=False)
async def test_job_reenters_real_metric_read_publication_and_history(sessions, tmp_path, worker):
    await worker.load(project(tmp_path, HEALTH, extensions=("frontend", "jobs", "metrics")))
    dispatch = dispatcher(worker)
    host = make_host(sessions, tmp_path)
    at = datetime(2004, 3, 19, tzinfo=UTC)
    await store(sessions, "steps", steps("worker-invented-step", start=at, count=37))
    spo2 = "daily-oxygen-saturation"
    await store(
        sessions,
        spo2,
        summary(spo2, "worker-invented-oxygen", date(2004, 3, 19), averagePercentage=94),
    )
    remote_metric = callback(worker.loaded.registrations, "metrics")

    async def compute(call, window):
        return await dispatch.metric(remote_metric, call, window, deadline=deadline())

    register(host, compute, owner=OWNER)
    async with host.runtime.admit(OWNER):
        await dispatch.job(
            callback(worker.loaded.registrations, "jobs"),
            host.contexts.job(OWNER),
            deadline=deadline(),
        )
    [row] = (await history(host, owner=OWNER, window=WINDOW)).items
    assert row.value == 131 and row.provenance == "host_read"
    assert row.local_id == METRIC


async def test_health_evidence_over_one_frame_uses_checked_sdk_codec(tmp_path, worker):
    from datetime import timedelta
    from types import SimpleNamespace

    from app.core.plugin_evidence_codec import evidence_for
    from app.core.plugin_health_contract import (
        Coverage,
        Day,
        Page,
        Policy,
        Scope,
        Selection,
        encode_health,
    )
    from app.core.plugin_wire import MAX_FRAME

    code = """
from app.core.plugin_sdk import CivilWindow

async def observe(call):
    data = await call.health.daily("hrv_ms", window=CivilWindow("2092-04-01", "2092-05-01", "UTC"))
    return {"rows": len(data.rows), "evidence": sum(row.evidence.count for row in data.rows)}

def setup(ctx):
    ctx.routes.add("GET", "/status", observe)
"""
    await worker.load(project(tmp_path, code))
    window = sdk.CivilWindow("2092-04-01", "2092-05-01", "UTC")
    evidence = evidence_for(f"raw.apple.invented.{index:064x}" for index in range(64))
    rows = tuple(
        Day(
            (date(2092, 4, 1) + timedelta(days=index)).isoformat(),
            Selection("HEALTH_KIT", "APPLE"),
            17.5,
            "ms",
            "SDNN",
            "invented/1",
            None,
            evidence,
            f"{index:032x}",
        )
        for index in range(30)
    )
    page = Page(
        contract_version=1,
        metric="hrv_ms",
        window=window,
        cutoff_at="2092-05-02T00:00:00.000000Z",
        scope=Scope("dashboard_daily", ("apple",), ()),
        policy=Policy("source_precedence/1", "health", ("HEALTH_KIT",), "reader_order"),
        coverage=Coverage("selected_value_presence", 30, 30, 30, False, None, ()),
        ref="f" * 32,
        rows=rows,
    )
    assert len(encode_health(page)) > MAX_FRAME

    async def daily(metric, **kwargs):
        assert metric == "hrv_ms" and kwargs == {"window": window, "contract_version": 1}
        return page

    published = worker.loaded.registrations
    call = context(health=SimpleNamespace(daily=daily))
    async with dispatcher(worker).route(
        callback(published, "routes"), call, deadline=deadline()
    ) as value:
        assert value == {"rows": 30, "evidence": 30 * 64}


async def test_restricted_refresh_cannot_read_health_in_either_callback_path(
    sessions, tmp_path, worker
):
    from app.core.plugin_dispatch_port import dispatch_for

    source = """
from app.core.plugin_sdk import CivilWindow, HealthReadError, MetricResult

async def refresh(call):
    await call.metrics.refresh("pulse-index")
    return {"refreshed": True}

async def compute(call, window):
    try:
        await call.health.daily("steps", window=CivilWindow("2095-06-01", "2095-06-02", "UTC"))
    except HealthReadError as error:
        assert error.code == "read_context_unavailable"
    else:
        raise AssertionError("restricted refresh acquired health")
    return MetricResult(17, "points", "fixture/1", ("synthetic-evidence",))

def setup(ctx):
    ctx.metrics.add("pulse-index", compute, unit="points", method_version="fixture/1")
    ctx.routes.add("GET", "/refresh", refresh)
"""
    await worker.load(project(tmp_path, source, extensions=("routes", "frontend", "metrics")))
    host = make_host(sessions, tmp_path)
    host.runtime.capacity = 1
    for remote in (False, True):
        regs = worker.loaded.registrations if remote else in_process(worker, source)
        dispatch = dispatch_for(regs)
        metric = callback(regs, "metrics")

        async def calculate(call, window, dispatch=dispatch, metric=metric):
            return await dispatch.metric(metric, call, window, deadline=deadline())

        register(host, calculate, owner=OWNER)
        async with host.runtime.admit(OWNER):
            async with dispatch.route(
                callback(regs, "routes"), host.contexts.call(OWNER), deadline=deadline()
            ) as result:
                assert result == {"refreshed": True}
        assert host.runtime.in_use == 0


READER_CASES = (
    READERS.replace(
        "return HeartRead([(window.start, 17, SOURCE)], SOURCE, True,",
        'return HeartRead([(window.start, 17, call.settings.get("owner", SOURCE))], SOURCE, True,',
    )
    .replace(
        "provider=PROVIDER, source_code=SOURCE, has_track=False",
        'provider=PROVIDER, source_code=call.settings.get("owner", SOURCE)',
    )
    .replace(
        'CandidateKey(SOURCE, PROVIDER, "invented-device")',
        'CandidateKey(call.settings.get("owner", SOURCE), PROVIDER, "invented-device")',
    )
    .replace(
        'return SourceAvailability(SOURCE, PROVIDER, False, await bounds(call, window), "empty")',
        'return SourceAvailability(call.settings.get("owner", SOURCE), PROVIDER,\n'
        '                              call.settings.get("available", False),\n'
        '                              await bounds(call, window), "empty")',
    )
)


@pytest.mark.parametrize(
    ("slot", "settings", "reason"),
    [
        ("heart_rate", {"owner": "synthetic.foreign"}, "reader_identity_mismatch"),
        ("workouts", {"owner": "synthetic.foreign"}, "reader_identity_mismatch"),
        ("devices", {"owner": "synthetic.foreign"}, "reader_identity_mismatch"),
        ("availability", {"owner": "synthetic.foreign"}, "reader_identity_mismatch"),
        ("availability", {"available": True}, "invalid_reader_availability"),
    ],
)
async def test_reader_ownership_and_field_errors_match(tmp_path, worker, slot, settings, reason):
    from app.core.plugin_dispatch_port import dispatch_for
    from app.services.readers.plugin_reading import BoundReader, PluginReaders

    await worker.load(project(tmp_path, READER_CASES, extensions=("sources", "frontend")))
    window = sdk.ReadWindow(datetime(2090, 9, 1, tzinfo=UTC), datetime(2090, 9, 2, tzinfo=UTC))
    call = context(settings=settings)
    consumer = {"heart_rate": "heart", "availability": "status"}.get(slot, slot)

    for registrations in (in_process(worker, READER_CASES), worker.loaded.registrations):
        [entry] = registrations.descriptors
        dispatch = dispatch_for(registrations)

        async def read(call, window, dispatch=dispatch, entry=entry):
            return await dispatch.read(entry.options[slot], slot, call, window, deadline=deadline())

        archive = sdk.ArchiveReaders("synthetic")
        extra = {}
        if slot in ("devices", "availability"):
            extra[slot] = read
        else:
            archive = sdk.ArchiveReaders("synthetic", **{slot: read})
        readers = PluginReaders((BoundReader(entry.binding, call, archive, **extra),))
        with pytest.raises(ValueError, match=f"^{reason}$"):
            await getattr(readers, consumer)(window)

    results = {}
    for slot in ("heart_rate", "workouts", "archive_bounds"):
        remote = worker.loaded.registrations
        results[slot] = await dispatch_for(remote).read(
            callback(remote, "readers", slot=slot), slot, context(), window, deadline=deadline()
        )
    assert type(results["heart_rate"].samples[0][1]) is int
    assert type(results["workouts"][0]["duration_seconds"]) is int
    assert type(results["workouts"][0]["start_time"]) is datetime
    assert "has_track" not in results["workouts"][0]
    assert results["archive_bounds"].earliest is None
    assert type(results["archive_bounds"].latest) is date


async def test_workout_policies_keep_candidate_order_and_consumer_conflicts(tmp_path, worker):
    from app.core.plugin_dispatch_port import dispatch_for
    from app.services.identities import Policy
    from app.services.readers.plugin_reading import ordered_candidates, workout_choices

    code = (
        READERS.replace(
            "def merge(items):",
            """
def holder(items, index):
    assert type(items) is list
    assert [item.identity for item in items] == ["a-fixture", "b-fixture", "z-fixture"]
    keys = tuple(CandidateKey(item.source, item.provider, item.identity) for item in items)
    first, second, held = keys
    return SourceSelection((first, second), (held,), ((held, keys[index]),))

def first(items):
    return holder(items, 0)

def second(items):
    return holder(items, 1)

def merge(items):
""",
        )
        .replace("duplicate_policy=select", "duplicate_policy=first")
        .replace("source_match=select", "source_match=second")
    )
    await worker.load(project(tmp_path, code, extensions=("sources", "frontend")))
    local = in_process(worker, code)
    remote = worker.loaded.registrations
    start, stop = datetime(2095, 5, 4, tzinfo=UTC), datetime(2095, 5, 5, tzinfo=UTC)
    candidates = ordered_candidates(
        [
            sdk.SourceCandidate(name, PROVIDER, OWNER, {}, start, stop)
            for name in ("z-fixture", "b-fixture", "a-fixture")
        ]
    )
    rows = [
        dict(
            id=item.identity,
            exercise_type=None,
            start_time=start,
            end_time=stop,
            source_code=item.source,
            provider=item.provider,
        )
        for item in candidates
    ]
    slots = ("duplicate_policy", "source_match")
    for registrations in (local, remote):
        dispatch = dispatch_for(registrations)
        selections = [
            await dispatch.workout_policy(
                callback(registrations, "readers", slot=slot), slot, candidates, deadline=deadline()
            )
            for slot in slots
        ]
        assert [item.holders[0][1].record_id for item in selections] == ["a-fixture", "b-fixture"]
        with pytest.raises(ValueError, match="^multiple_workout_holders$"):
            workout_choices(
                rows, Policy(), [lambda _, result=result: result for result in selections]
            )


@time_machine.travel("2004-03-20T12:00:00Z", tick=False)
async def test_health_publication_and_paged_history_agree_in_both_paths(sessions, tmp_path, worker):
    from datetime import timedelta

    from app.core.plugin_dispatch_port import dispatch_for

    source = HEALTH.replace(
        "def setup(ctx):",
        """
async def observe(call):
    cursor = None
    values = []
    while True:
        page = await call.metrics.history(METRIC, window=WINDOW, limit=1, cursor=cursor)
        values.extend([item.value, item.provenance] for item in page.items)
        cursor = page.next_cursor
        if cursor is None:
            return values

def setup(ctx):
    ctx.routes.add("GET", "/history", observe)
""",
    )
    await worker.load(
        project(tmp_path, source, extensions=("routes", "frontend", "jobs", "metrics"))
    )
    remote, local = worker.loaded.registrations, in_process(worker, source)
    host = make_host(sessions, tmp_path)
    at = datetime(2004, 3, 19, tzinfo=UTC)
    await store(sessions, "steps", steps("synthetic-first-batch", start=at, count=37))
    spo2 = "daily-oxygen-saturation"
    await store(
        sessions, spo2, summary(spo2, "synthetic-oxygen-day", at.date(), averagePercentage=94)
    )

    for index, regs in enumerate((remote, local)):
        dispatch = dispatch_for(regs)
        metric = callback(regs, "metrics")

        async def calculate(call, window, dispatch=dispatch, metric=metric):
            return await dispatch.metric(metric, call, window, deadline=deadline())

        if index:
            await store(
                sessions,
                "steps",
                steps("synthetic-next-batch", start=at + timedelta(hours=2), count=11),
            )
        register(host, calculate, owner=OWNER)
        async with host.runtime.admit(OWNER):
            await host.contexts.job(OWNER).metrics.refresh(METRIC, window=WINDOW)

    for regs in (local, remote):
        async with host.runtime.admit(OWNER):
            async with dispatch_for(regs).route(
                callback(regs, "routes"), host.contexts.job(OWNER), deadline=deadline()
            ) as values:
                assert values == [[142, "host_read"], [131, "host_read"]]


OTHER_READER = "fixture.other-reader"
SCOPED_WORKER = """
from datetime import timedelta

from app.core.plugin_sdk import CivilWindow, DailyRead, DailyValue

OWNER = OWNER_LITERAL
READ_METRIC = READ_LITERAL
OFFERS = OFFER_LITERAL

async def compute(call, window):
    civil = CivilWindow(window.start.date().isoformat(), window.stop.date().isoformat(), "UTC")
    page = await call.health.daily(READ_METRIC, window=civil)
    return call.metrics.result(value=page.rows[0].value, inputs=(page.ref,), parameters={})

async def daily(call, window):
    assert not hasattr(call, "health")
    assert window.metrics == (OFFERS,)
    cell = DailyValue(0.03125, OWNER, "PLUGIN:" + OWNER)
    object.__setattr__(cell, "plugin_id", "fixture.forged")
    object.__setattr__(cell, "reader_id", "forged-reader")
    object.__setattr__(cell, "release_digest", "de" * 32)
    return [DailyRead({window.stop.date() - timedelta(days=1): {
        OFFERS: cell,
        "spo2": DailyValue(4, "fixture.out-of-scope", "PLUGIN:fixture.out-of-scope"),
    }})]

def setup(ctx):
    ctx.metrics.add("pulse-index", compute, unit="points", method_version="fixture/1")
    ctx.readers.add("fixture-daily", daily=daily, daily_metrics=(OFFERS,),
                    source_code=OWNER, label={"tr": "Örnek", "en": "Fixture"})
"""


async def publish_scoped_worker(
    host, fixture, folder, owner, *, reads, offers, source=SCOPED_WORKER
):
    folder.mkdir()
    source = (
        source.replace("OWNER_LITERAL", repr(owner))
        .replace("READ_LITERAL", repr(reads))
        .replace("OFFER_LITERAL", repr(offers))
    )
    await fixture.load(
        project(folder, source, extensions=("sources", "metrics", "frontend"), plugin_id=owner)
    )
    loaded = fixture.loaded
    host.contexts.builder(replace(loaded.record, receiver_owner="f3" * 32), {})
    host.registry.publish(loaded.registrations)
    host.runtime.ready = None
    return loaded


async def compute_scope(host, owner):
    window = civil_read_window(WINDOW, days=host.runtime.budgets.metric_days)
    return await host.contexts.metrics.refresh(owner, METRIC, window)


def published_reader_origin(release):
    return ReaderOrigin(
        "plugin_reader", OTHER_READER, "fixture-daily", release.record.archive_sha256
    )


async def expire_read(entry, dispatch):
    """Run out the entered read's deadline; the caller keeps the time reserved for its answer."""
    assert await entry.read() == b"call"
    [read] = dispatch.call_args_list
    # 10 ms past it: the sum of clock and jump can round to just below the deadline itself.
    advance_loop_clock(read.kwargs["deadline"] - asyncio.get_running_loop().time() + 0.01)


@pytest.mark.usefixtures("unhurried_read_budget")
@pytest.mark.parametrize("outcome", ["core", "plugin", "self", "timeout"])
async def test_two_real_workers_exchange_scoped_daily_observations(
    sessions, tmp_path, worker, monkeypatch, outcome
):
    host = make_host(sessions, tmp_path)
    # Only the timeout case needs a short budget. The others exchange calls between two real
    # worker processes, which a loaded host stalled past 0.8 s (callback_timeout and
    # read_context_unavailable in the v0.3.0 gates). The fixture opens the reader budget at
    # callback_seconds, so the timeout case keeps exactly its 0.8 s.
    budget = 0.8 if outcome == "timeout" else 5.0
    host.runtime.budgets = replace(host.runtime.budgets, callback_seconds=budget)
    second = PluginWorker(tmp_path / "second-worker")
    entry = WorkerSignal(tmp_path / "entry")
    try:
        first = await publish_scoped_worker(
            host,
            worker,
            tmp_path / "first-project",
            OWNER,
            reads="resting_bpm",
            offers="resting_bpm" if outcome == "self" else "steps",
        )
        source = SCOPED_WORKER
        if outcome == "timeout":
            source = source.replace("from datetime", "import asyncio, os\nfrom datetime").replace(
                "    return [DailyRead",
                f"    os.write(os.open({str(entry.path)!r}, os.O_WRONLY), b'call')\n"
                "    await asyncio.Event().wait()\n    return [DailyRead",
            )
        other = await publish_scoped_worker(
            host,
            second,
            tmp_path / "second-project",
            OTHER_READER,
            reads="steps",
            offers="resting_bpm",
            source=source,
        )
        if outcome == "core":
            await record_measurement(sessions)
        dispatches = [AsyncMock(wraps=item.process.request) for item in (first, other)]
        for item, dispatch in zip((first, other), dispatches, strict=True):
            monkeypatch.setattr(item.process, "request", dispatch)
        if outcome in ("core", "plugin"):
            await compute_scope(host, OWNER)
            [result] = (await history(host, owner=OWNER)).items
            assert result.value == (REFERENCE if outcome == "core" else 0.03125)
            assert result.evidence.count == 1
            if outcome == "plugin":
                assert result.evidence.ids[0].startswith("reader.")
                [member] = result.inputs.members
                assert member.selected.origin == published_reader_origin(other)
                assert result.evidence.ids == (
                    reader_witness(
                        member.selected.origin,
                        WINDOW.first,
                        "resting_bpm",
                        "bpm",
                        "resting_heart_rate",
                        result.value,
                    ),
                )
        else:
            code = {
                "self": "recursive_call",
                "timeout": "read_context_unavailable",
            }[outcome]
            timed_out = outcome == "timeout"
            with entry, stopped_loop_clock() if timed_out else nullcontext():
                expiry = (
                    asyncio.create_task(expire_read(entry, dispatches[1])) if timed_out else None
                )
                with pytest.raises(sdk.HealthReadError, match=f"^{code}$"):
                    await compute_scope(host, OWNER)
                if expiry is not None:
                    await expiry
            assert not (await history(host, owner=OWNER)).items
        [first_call] = dispatches[0].call_args_list
        assert first_call.args[0] is Kind.CALL and first_call.args[1]["interface"] == "metrics"
        if outcome == "self":
            dispatches[1].assert_not_awaited()
        else:
            [reader_call] = dispatches[1].call_args_list
            assert reader_call.args[0] is Kind.CALL and reader_call.args[1]["slot"] == "daily"
            address = callback(other.registrations, "readers", slot="daily").address
            assert reader_call.args[1]["callback"] == address.id
            assert reader_call.args[1]["args"][0]["metrics"] == ["resting_bpm"]
            reserved = first_call.kwargs["deadline"] - reader_call.kwargs["deadline"]
            assert 0 < reserved <= CANCEL_GRACE
        assert host.runtime.in_use == 0
        assert first.process.returncode is None
        if outcome == "timeout":
            assert await other.wait_closed() is WorkerCode.TIMEOUT
        else:
            assert other.process.returncode is None
        if outcome == "plugin":
            await check_independent_history(host, sessions, monkeypatch, result, other)
    finally:
        await second.close()


async def check_independent_history(host, sessions, monkeypatch, result, other):
    await compute_scope(host, OWNER)
    [duplicate] = (await history(host, owner=OWNER)).items
    assert (duplicate.id, duplicate.result_version, duplicate.input_digest) == (
        result.id,
        1,
        result.input_digest,
    )
    host.registry.clear()
    unavailable = Mock(side_effect=AssertionError("history must not load a plugin"))
    monkeypatch.setattr(plugin_host, "plugin_host", unavailable)
    bound = sessions.kw["bind"]
    cli_engine, cli_sessions = bound, sessions
    if bound.dialect.name == "postgresql":
        # Each CLI invocation has its own event loop. Asyncpg connections must stay on it.
        cli_engine = create_async_engine(bound.url, poolclass=NullPool, hide_parameters=True)
        cli_sessions = async_sessionmaker(cli_engine, expire_on_commit=False)
    monkeypatch.setattr(main, "SessionLocal", cli_sessions)
    monkeypatch.setattr(main, "get_settings", lambda: host.settings)
    try:
        await _export_history(result, other)
    finally:
        if cli_engine is not bound:
            await cli_engine.dispose()
    unavailable.assert_not_called()


async def _export_history(result, other):

    async def export(fmt, detail):
        exported = await asyncio.to_thread(
            CliRunner().invoke,
            main.app,
            ["plugin", "metric-history", OWNER, METRIC, "--format", fmt, "--detail", detail],
        )
        assert exported.exit_code == 0 and not exported.stderr, exported.output
        return exported.stdout

    for detail in ("full", "summary"):
        [published] = decode_history(await export("json", detail), detail=detail).items
        assert published.provenance == "host_read"
        assert published.input_digest == result.input_digest
        assert published.evidence == result.evidence
        [selection] = published.selection
        [group] = selection.groups
        assert group.selected.origin == published_reader_origin(other)
        if detail == "full":
            [member] = published.inputs.members
            assert member.selected == group.selected and member.evidence == result.evidence
        else:
            assert not published.inputs.members and not published.inputs.complete
        [line] = (await export("ndjson", detail)).splitlines()
        assert json.loads(line) == wire_data(published)


async def test_two_real_workers_with_concurrent_roots_release_capacity(
    sessions, tmp_path, worker, monkeypatch
):
    host = make_host(sessions, tmp_path)
    host.runtime.capacity = 2
    host.runtime.budgets = replace(host.runtime.budgets, callback_seconds=3)
    second = PluginWorker(tmp_path / "second-worker")
    try:
        first = await publish_scoped_worker(
            host, worker, tmp_path / "first-project", OWNER, reads="resting_bpm", offers="steps"
        )
        other = await publish_scoped_worker(
            host,
            second,
            tmp_path / "second-project",
            OTHER_READER,
            reads="steps",
            offers="resting_bpm",
        )
        roots = asyncio.Barrier(2)
        original = BoundHealth.daily

        async def synchronized(port, *args, **kwargs):
            await roots.wait()
            try:
                return await original(port, *args, **kwargs)
            finally:
                assert not port.ledger._refs
                await roots.wait()

        monkeypatch.setattr(BoundHealth, "daily", synchronized)
        dispatches = [AsyncMock(wraps=item.process.request) for item in (first, other)]
        for item, dispatch in zip((first, other), dispatches, strict=True):
            monkeypatch.setattr(item.process, "request", dispatch)

        async def attempt(owner):
            with pytest.raises(sdk.HealthReadError, match="^read_context_unavailable$"):
                await compute_scope(host, owner)

        clock = asyncio.get_running_loop().time
        start = clock()
        async with asyncio.timeout(2):
            await asyncio.gather(attempt(OWNER), attempt(OTHER_READER))
        assert clock() - start < 2 and host.runtime.in_use == 0

        for dispatch in dispatches:
            [root] = dispatch.call_args_list
            assert root.args[1]["interface"] == "metrics"
        civil = civil_read_window(WINDOW, days=host.runtime.budgets.metric_days)
        for metric in ("steps", "resting_bpm"):
            window = replace(civil, metrics=(metric,))
            [observed] = await host.readers.snapshot().plugins.daily(window)
            assert observed.days[window.start.date()][metric].value == 0.03125
        assert all(item.process.returncode is None for item in (first, other))
        assert host.runtime.in_use == 0
    finally:
        await second.close()
