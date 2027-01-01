"""Exercise published reader callbacks and policies through host read consumers."""

import ast
import asyncio
import os
import signal
from collections import Counter
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from struct import pack
from types import SimpleNamespace

import pytest
from derived_records import sleep, steps, store
from sqlalchemy import func, select
from support.loop_clock import advance_loop_clock, stopped_loop_clock
from support.plugin_dispatch_project import project
from support.plugin_lifecycle_worker import WorkerSignal
from test_active_reader_integration import DAY, START
from test_active_reader_integration import reads as reads
from test_active_reader_integration import unhurried_read_budget as unhurried_read_budget
from test_plugin_dispatch_process import in_process
from test_plugin_registry import LABEL, builder
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core import plugin_sdk as sdk
from app.core.plugin_dispatch_port import dispatch_for
from app.core.plugin_health_contract import Invocation, ReaderSelection, ReceiptLedger
from app.core.plugin_http_types import Response
from app.core.plugin_types import PluginId
from app.core.plugin_wire import ROOT_CALL_LIMIT, WorkerCode
from app.models.manual import ManualWorkout
from app.models.plugin_metric_history import PluginMetricResult
from app.plugin_dispatch_adapters import WorkerDispatcher
from app.plugin_health_context import BoundHealth, HostHealthReads, ReadAccess
from app.services.dashboard_views.host_health_read import HealthTrace
from app.services.operations.plugin_worker_outcome import OutcomeUnknown
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker

OWNER = "fixture.worker"
HEALTHY = "fixture.healthy"
WINDOW = sdk.ReadWindow(START, START + timedelta(days=1))
EXTENSIONS = ("sources", "frontend")
DASHBOARD = f"/api/dashboard?end_date={DAY}&days=1"
WORKOUTS = f"/api/dashboard/workouts?month={DAY}"
HISTORY = "/api/dashboard/history?metric=steps"
DEVICES = "/api/devices"
TARGETS = {
    "daily": DASHBOARD,
    "heart_rate": DASHBOARD,
    "workouts": WORKOUTS,
    "archive_bounds": HISTORY,
    "devices": DEVICES,
    "availability": None,
    "duplicate_policy": WORKOUTS,
    "source_match": WORKOUTS,
    "merge_devices": DEVICES,
}
POLICIES = {
    "duplicate_policy": "first",
    "source_match": "second",
    "merge_devices": "merge",
}
READER_NAMES = {"heart_rate": "heart", "archive_bounds": "bounds"}

SOURCE = """
import asyncio
import os
import threading
from datetime import date, timedelta

from app.core.plugin_sdk import (
    ArchiveBounds, CandidateKey, DailyRead, DailyValue, DeviceCandidate, DeviceMerge,
    HeartRead, SourceAvailability, SourceSelection,
)

OWNER = "fixture.worker"
PROVIDER = "PLUGIN:" + OWNER
ARCHIVE_DAY = date(2003, 2, 3)

async def daily(call, window):
    return [DailyRead({window.stop.date() - timedelta(days=1): {
        "steps": DailyValue(314159, OWNER, PROVIDER),
    }})]

async def heart(call, window):
    return HeartRead([(window.start, 42, OWNER)], OWNER)

async def workouts(call, window):
    return [
        dict(id=f"{OWNER}:{name}", exercise_type="Fixture",
             start_time=window.start + timedelta(minutes=12),
             end_time=window.start + timedelta(minutes=13),
             duration_seconds=60, calories_kcal=None, distance_meters=None,
             provider=PROVIDER, source_code=OWNER)
        for name in ("z", "a")
    ]

async def bounds(call, window):
    return ArchiveBounds(ARCHIVE_DAY, ARCHIVE_DAY)

async def devices(call, window):
    return [DeviceCandidate(CandidateKey(OWNER, PROVIDER, f"{OWNER}:{name}"), "Fixture")
            for name in ("z", "a")]

async def availability(call, window):
    return SourceAvailability(OWNER, PROVIDER, True, await bounds(call, window))

async def hold(call, window):
    await call.http.request("GET", "https://fixture.invalid/hold")
    return SourceAvailability(OWNER, PROVIDER, True, ArchiveBounds(None, None))

def first(items):
    assert type(items) is list
    assert items == sorted(items, key=lambda item: (
        item.start_time, item.identity, item.source, item.provider,
    ))
    keys = tuple(CandidateKey(item.source, item.provider, item.identity) for item in items)
    mine = tuple(key for key in keys if key.source == OWNER)
    holders = ((mine[1], mine[0]),) if len(mine) == 2 else ()
    return SourceSelection(tuple(key for key in keys if key not in dict(holders)),
                           tuple(dict(holders)), holders)

def second(items):
    return first(items)

def merge(items):
    assert type(items) is tuple
    assert [item.identity for item in items] == sorted(item.identity for item in items)
    mine = tuple(item.identity for item in items if item.identity.source == OWNER)
    return [DeviceMerge(mine[0], mine, (PROVIDER,), None)] if mine else []

def setup(ctx):
    ctx.readers.add("synthetic-reader", source_code=OWNER, label={"tr": "Test", "en": "Test"},
                    daily=daily, heart_rate=heart, workouts=workouts, archive_bounds=bounds,
                    devices=devices, availability=availability,
                    duplicate_policy=first, source_match=second, merge_devices=merge)
"""


def call(owner, **ports):
    return SimpleNamespace(plugin_id=PluginId(owner), settings={}, **ports)


def install_host_context(app, make_call=call):
    app.state.plugin_readers.context = make_call


async def load(worker, folder, code, owner=OWNER):
    folder.mkdir()
    return await worker.load(project(folder, code, extensions=EXTENSIONS, plugin_id=owner))


async def get(client, endpoint):
    response = await client.get(endpoint)
    assert response.status_code == 200, response.text
    return response.json()


async def seed_core_workout(sessions):
    async with sessions.begin() as session:
        session.add(
            ManualWorkout(
                exercise_type="Fixture core",
                start_time=START.replace(day=1) + timedelta(minutes=12),
                end_time=START.replace(day=1) + timedelta(minutes=13),
            )
        )


async def consumer_values(client, host):
    with stopped_loop_clock():
        return (
            await get(client, DASHBOARD),
            await get(client, HISTORY),
            await get(client, WORKOUTS),
            (await get(client, DEVICES))["devices"],
            await host.snapshot().plugins.status(WINDOW),
        )


async def test_real_reader_and_policy_results_match_in_process(reads, worker, tmp_path, sessions):
    registry, client, app = reads
    host = app.state.plugin_readers
    install_host_context(app)
    await seed_core_workout(sessions)
    await load(worker, tmp_path / "fixture", SOURCE)
    registry.publish(
        replace(in_process(worker, SOURCE), archive_sha256=worker.loaded.record.archive_sha256)
    )
    local = await consumer_values(client, host)
    await check_health_selection(
        host, app.state.settings, sessions, worker.loaded.record.archive_sha256
    )
    registry.publish(worker.loaded.registrations)
    remote = await consumer_values(client, host)
    await check_health_selection(
        host, app.state.settings, sessions, worker.loaded.record.archive_sha256
    )

    assert remote == local
    card, history, workouts, devices, statuses = remote
    assert card["days"][0]["steps"] == 314159
    assert card["charts"]["heart_rate"][0] == 42
    assert history["earliest_date"] == "2003-02-03"
    assert next(row for row in workouts if row["id"] == f"{OWNER}:z")["group"] == f"{OWNER}:a"
    assert [row["id"] for row in workouts[:-1]] == [f"{OWNER}:z", f"{OWNER}:a"]
    assert workouts[-1]["exercise_type"] == "Fixture core"
    assert [(item["id"], len(item["reports"])) for item in devices] == [(f"{OWNER}:a", 2)]
    assert statuses == [
        sdk.SourceAvailability(
            OWNER,
            f"PLUGIN:{OWNER}",
            True,
            sdk.ArchiveBounds(date(2003, 2, 3), date(2003, 2, 3)),
        )
    ]


async def check_health_selection(host, settings, sessions, release_digest):
    # Both loads and the database work between them share one reader budget of at most 1 s.
    with stopped_loop_clock():
        await load_health_selection(host, settings, sessions, release_digest)


async def load_health_selection(host, settings, sessions, release_digest):
    health = HostHealthReads(sessions, settings, host.snapshot).bind()
    request = {
        "metric": "steps",
        "window": {
            "first": DAY.isoformat(),
            "until": (DAY + timedelta(days=1)).isoformat(),
            "timezone": "UTC",
        },
        "cutoff_at": WINDOW.stop.isoformat(),
    }
    trace = HealthTrace()
    result = await health.load(request, trace)
    [row] = result["rows"]
    assert row["value"] == 314159 and row["method_version"] == "plugin/daily/1"
    assert row["selected"]["origin"] == {
        "kind": "plugin_reader",
        "plugin_id": OWNER,
        "reader_id": "synthetic-reader",
        "release_digest": release_digest,
    }
    assert row["evidence"]["ids"][0].startswith("reader.")
    result = await health.load({**request, "metric": "resting_bpm"}, trace)
    assert result["rows"][0]["value"] is None
    assert len(trace.rows) == 1


def failure_source(slot, failure, entered=None):
    is_policy = slot in POLICIES
    callback = POLICIES.get(slot, READER_NAMES.get(slot, slot))
    args = "items" if is_policy else "call, window"
    kind = "def" if is_policy else "async def"
    if failure == "timeout":
        body = "threading.Event().wait()" if is_policy else "await asyncio.Event().wait()"
        if entered is not None:
            body = f"os.write(os.open({str(entered)!r}, os.O_WRONLY), b'call')\n    {body}"
    else:
        # Capacity also uses a fatal callback so the test proves it was never entered.
        body = "os._exit(71)"
    code = SOURCE.replace("def setup(ctx):", f"{kind} fail({args}):\n    {body}\n\ndef setup(ctx):")
    code = code.replace(f"{slot}={callback}", f"{slot}=fail")
    if failure == "capacity":
        # Only the targeted slot can claim a credit in this combined read.
        if slot in {"heart_rate", "archive_bounds"}:
            code = code.replace("daily=daily, ", "")
        elif slot == "daily":
            code = code.replace("heart_rate=heart, ", "")
        if is_policy:
            # Reach the saturated policy without an earlier reader of the same owner.
            if slot == "merge_devices":
                code = code.replace("devices=devices, ", "")
            else:
                code = code.replace("workouts=workouts, ", "")
                if slot == "source_match":
                    code = code.replace("duplicate_policy=first, ", "")
        code += """
    ctx.readers.add("capacity-probe", source_code=OWNER, label={"tr": "Test", "en": "Test"},
                    availability=hold)
"""
    return code


@asynccontextmanager
async def occupied(worker, failure, sessions):
    if failure != "capacity":
        yield
        return
    occupied_slots, release = asyncio.Event(), asyncio.Event()
    calls = 0

    # This probe occupies root CALL slots. Use a fake non-DB port so the
    # separate checkout deadline cannot release a slot during a slow request.
    async def wait(method, url, **args):
        nonlocal calls
        assert (method, url) == ("GET", "https://fixture.invalid/hold")
        calls += 1
        if calls == ROOT_CALL_LIMIT:
            occupied_slots.set()
        await release.wait()
        return Response(200, {}, b"")

    registrations = worker.loaded.registrations
    entry = next(
        item for item in registrations.descriptors if item.registration.local_id == "capacity-probe"
    )
    dispatch = dispatch_for(registrations)
    context = call(OWNER, http=SimpleNamespace(request=wait))
    pending = [
        asyncio.create_task(
            dispatch.read(
                entry.options["availability"], "availability", context, WINDOW, deadline=deadline()
            )
        )
        for _ in range(ROOT_CALL_LIMIT)
    ]
    try:
        await asyncio.wait_for(occupied_slots.wait(), 4)
        yield
    finally:
        release.set()
        await asyncio.gather(*pending)


def without_policies(code):
    return code.replace(
        "                    duplicate_policy=first, source_match=second, merge_devices=merge)",
        "                    )",
    )


def assert_available_scope(slot, result):
    endpoint = TARGETS[slot]
    if endpoint == DASHBOARD:
        assert result["days"][0]["sources"]["steps"]["source"] == HEALTHY
        assert result["charts"]["sources"]["heart_rate"]["source"] == HEALTHY
    elif endpoint == HISTORY:
        assert result["earliest_date"] == "2003-02-03"
        assert result["days"][0]["value"] == 314159
    elif endpoint == WORKOUTS:
        assert {row["id"] for row in result if row["source_code"] == HEALTHY} == {
            f"{HEALTHY}:a",
            f"{HEALTHY}:z",
        }
        assert len([row for row in result if row["exercise_type"] == "Fixture core"]) == 1
        assert not any(row["source_code"] == OWNER for row in result)
    elif endpoint == DEVICES:
        assert {item["id"] for item in result["devices"]} == {f"{HEALTHY}:a", f"{HEALTHY}:z"}
    else:
        statuses = {status.source: status for status in result}
        assert statuses[HEALTHY].available
        assert not statuses[OWNER].available and statuses[OWNER].reason == "unavailable"
        assert statuses[OWNER].bounds == sdk.ArchiveBounds(None, None)


@pytest.mark.parametrize("slot", TARGETS)
@pytest.mark.parametrize("failure", ["death", "capacity", "timeout"])
async def test_failed_worker_drops_its_scope(
    reads, sessions, worker, tmp_path, monkeypatch, slot, failure
):
    registry, client, app = reads
    host = app.state.plugin_readers
    install_host_context(app)
    await seed_core_workout(sessions)
    healthy = PluginWorker(tmp_path / "healthy-worker")
    entry = WorkerSignal(tmp_path / "entry")
    try:
        await load(
            healthy, tmp_path / "healthy", without_policies(SOURCE.replace(OWNER, HEALTHY)), HEALTHY
        )
        await load(worker, tmp_path / "failed", failure_source(slot, failure, entry.path))
        registry.publish(healthy.loaded.registrations)
        registry.publish(worker.loaded.registrations)
        if slot == "daily" and failure == "timeout":
            host.runtime.budgets = replace(host.runtime.budgets, callback_seconds=0.25)

        attempted = Counter()
        request = worker.loaded.process.request

        async def expire():
            assert await entry.read() == b"call"
            # The healthy worker shares the budget. Its admission ends before the clock jumps;
            # the runtime only counts admissions, so there is no event to await.
            while host.runtime.in_use > 1:  # noqa: ASYNC110
                await asyncio.sleep(0)
            advance_loop_clock(1)

        async def traced(kind, payload, **kwargs):
            attempted[payload["slot"]] += 1
            if failure != "timeout" or payload["slot"] != slot:
                return await request(kind, payload, **kwargs)
            expiry = asyncio.create_task(expire())
            try:
                return await request(kind, payload, **kwargs)
            finally:
                expiry.cancel()

        async with occupied(worker, failure, sessions):
            monkeypatch.setattr(worker.loaded.process, "request", traced)
            endpoint = TARGETS[slot]
            with entry, stopped_loop_clock():
                result = (
                    await host.snapshot().plugins.status(WINDOW)
                    if endpoint is None
                    else await get(client, endpoint)
                )
            assert_available_scope(slot, result)
            if endpoint in (DASHBOARD, DEVICES):
                reason = "unavailable" if failure == "death" else failure
                assert result["unavailable_readers"] == [{"plugin_id": OWNER, "reason": reason}]
            assert attempted[slot] == 1
            assert host.runtime.in_use == 0
        if failure == "capacity":
            # The same process and generation still serve a new, independent request.
            assert worker.loaded.process.returncode is None
            slot_ok = "heart_rate" if slot != "heart_rate" else "daily"
            with stopped_loop_clock():
                result = await host.snapshot().plugins.prefetch((slot_ok, WINDOW))
            assert all(reader.available for reader in result.readers)
        else:
            expected = WorkerCode.CRASHED if failure == "death" else WorkerCode.TIMEOUT
            assert await worker.loaded.wait_closed() == expected

        async with sessions() as session:
            assert await session.scalar(select(func.count()).select_from(ManualWorkout)) == 1
            assert await session.scalar(select(func.count()).select_from(PluginMetricResult)) == 0
    finally:
        await healthy.close()


async def test_request_deadline_is_shared_and_shorter_host_budget_wins(
    reads, worker, tmp_path, monkeypatch
):
    registry, client, app = reads
    host = app.state.plugin_readers
    install_host_context(app)
    await load(worker, tmp_path / "fixture", SOURCE)
    registry.publish(worker.loaded.registrations)
    runtime = host.runtime
    runtime.budgets = replace(runtime.budgets, callback_seconds=0.5)
    end_by_slot = {}
    ready = {}

    async def admit(owner):
        ready.setdefault(owner, asyncio.get_running_loop().time())
        return True

    dispatch_request = worker.loaded.process.request

    async def tracked(kind, payload, *, deadline, handler):
        end_by_slot[payload["slot"]] = deadline
        reply = await dispatch_request(kind, payload, deadline=deadline, handler=handler)
        # A budget opened after this call, not shared with it, would end later.
        advance_loop_clock(0.1)
        return reply

    runtime.ready = admit
    monkeypatch.setattr(worker.loaded.process, "request", tracked)
    with stopped_loop_clock():
        await get(client, WORKOUTS)
    assert set(end_by_slot) == {"workouts", "duplicate_policy", "source_match"}
    assert len(set(end_by_slot.values())) == 1
    assert 0 < end_by_slot["workouts"] - ready[OWNER] <= 0.5
    end_by_slot.clear()
    with stopped_loop_clock():
        await get(client, DASHBOARD)
    assert set(end_by_slot) == {"daily", "heart_rate"}
    assert len(set(end_by_slot.values())) == 1

    @app.get("/test-reader-snapshots")
    async def separate_snapshots():
        await host.snapshot().plugins.daily(WINDOW)
        await host.snapshot().plugins.heart(WINDOW)
        return {}

    end_by_slot.clear()
    with stopped_loop_clock():
        await get(client, "/test-reader-snapshots")
    assert set(end_by_slot) == {"daily", "heart_rate"}
    assert len(set(end_by_slot.values())) == 1


async def test_unknown_is_propagated_once_and_liveness_is_released(
    reads, worker, tmp_path, monkeypatch
):
    registry, _, app = reads
    host = app.state.plugin_readers
    install_host_context(app)
    await load(worker, tmp_path / "fixture", SOURCE)
    registry.publish(worker.loaded.registrations)
    attempts = 0

    async def unknown(self, *args, **options):
        nonlocal attempts
        attempts += 1
        raise OutcomeUnknown()

    monkeypatch.setattr(WorkerDispatcher, "read", unknown)
    snapshot = host.snapshot()
    with pytest.raises(OutcomeUnknown, match="^outcome_unknown$"):
        await snapshot.plugins.daily(WINDOW)
    assert attempts == 1
    assert host.runtime.in_use == 0


async def test_history_after_death_never_reuses_worker_bounds(reads, worker, tmp_path):
    registry, client, app = reads
    install_host_context(app)
    await load(worker, tmp_path / "fixture", SOURCE)
    registry.publish(worker.loaded.registrations)
    with stopped_loop_clock():
        assert (await get(client, HISTORY))["earliest_date"] == "2003-02-03"

    os.kill(worker.loaded.process.pid, signal.SIGKILL)
    assert await worker.loaded.wait_closed() == WorkerCode.CRASHED
    history = await get(client, HISTORY)
    assert history["earliest_date"] is None and history["latest_date"] is None
    assert all(day["value"] is None for day in history["days"])


@pytest.mark.parametrize("remote", [False, True])
async def test_workout_holders_conflict_in_shared_placement(
    reads, sessions, worker, tmp_path, remote
):
    registry, client, app = reads
    install_host_context(app)
    code = SOURCE.replace(
        "    return first(items)",
        """    choice = first(items)
    child, _ = choice.holders[0]
    other = next(key for key in choice.selected if key.source != OWNER)
    return SourceSelection(choice.selected, choice.secondary, ((child, other),))""",
    )
    await load(worker, tmp_path / "fixture", code)
    await seed_core_workout(sessions)
    registry.publish(worker.loaded.registrations if remote else in_process(worker, code))
    with pytest.raises(ValueError, match="^multiple_workout_holders$"), stopped_loop_clock():
        await get(client, WORKOUTS)


async def test_device_policies_check_groups_across_workers(reads, worker, tmp_path):
    registry, client, app = reads
    install_host_context(app)
    code = SOURCE.replace(
        "    return [DeviceMerge(mine[0], mine, (PROVIDER,), None)] if mine else []",
        """    relay = next(item.identity for item in items if item.identity.source != OWNER)
    return [DeviceMerge(mine[0], (mine[0], relay), (PROVIDER, relay.provider), None)]""",
    )
    healthy = PluginWorker(tmp_path / "healthy-worker")
    try:
        await load(
            healthy, tmp_path / "healthy", without_policies(SOURCE.replace(OWNER, HEALTHY)), HEALTHY
        )
        await load(worker, tmp_path / "fixture", code)
        registry.publish(healthy.loaded.registrations)
        registry.publish(worker.loaded.registrations)
        with stopped_loop_clock():
            result = await get(client, DEVICES)
        merged = next(item for item in result["devices"] if item["id"] == f"{OWNER}:a")
        assert {report["id"] for report in merged["reports"]} == {f"{OWNER}:a", f"{HEALTHY}:a"}

        await load(healthy, tmp_path / "healthy-merge", code.replace(OWNER, HEALTHY), HEALTHY)
        registry.publish(healthy.loaded.registrations)
        with pytest.raises(ValueError, match="^conflicting_device_groups$"), stopped_loop_clock():
            await get(client, DEVICES)
    finally:
        await healthy.close()


@pytest.mark.parametrize("remote", [False, True])
async def test_empty_workout_candidates_still_require_a_valid_selection(
    reads, worker, tmp_path, remote
):
    registry, client, app = reads
    install_host_context(app)
    code = SOURCE.replace("workouts=workouts, ", "").replace(
        "    return first(items)",
        "    return SourceSelection((CandidateKey(OWNER, PROVIDER, 'invented-missing'),))",
    )
    await load(worker, tmp_path / "fixture", code)
    registry.publish(worker.loaded.registrations if remote else in_process(worker, code))
    with pytest.raises(ValueError, match="^invalid_source_selection$"), stopped_loop_clock():
        await get(client, WORKOUTS)


async def test_worker_admission_wait_obeys_the_budget_without_dispatch(reads, worker, tmp_path):
    registry, client, app = reads
    host = app.state.plugin_readers
    install_host_context(app)
    await load(worker, tmp_path / "fixture", SOURCE)
    registry.publish(worker.loaded.registrations)
    host.runtime.budgets = replace(host.runtime.budgets, callback_seconds=0.125)
    entered = asyncio.Event()

    async def unavailable(owner):
        entered.set()
        advance_loop_clock(0.125)
        await asyncio.Event().wait()

    host.runtime.ready = unavailable
    with stopped_loop_clock():
        response = await get(client, DASHBOARD)
    assert entered.is_set()
    assert response["days"][0]["steps"] is None
    assert response["charts"]["heart_rate"] == [None] * 24
    assert response["unavailable_readers"] == [{"plugin_id": OWNER, "reason": "timeout"}]
    assert worker.loaded.process.returncode is None and host.runtime.in_use == 0
    host.runtime.ready = None
    with stopped_loop_clock():
        recovered = await get(client, DASHBOARD)
    assert recovered["days"][0]["steps"] == 314159
    assert "unavailable_readers" not in recovered


def test_published_reader_slots_are_never_called_directly():
    forbidden_names = {"callback", "proxy", "policy"}
    slot_names = set(TARGETS)
    root = Path(__file__).resolve().parents[1] / "app" / "services"
    modules = (
        "dashboard_views/active_readers.py",
        "dashboard_views/dashboard_workouts.py",
        "dashboard_views/plugin_devices.py",
        "readers/plugin_reading.py",
    )
    violations = []
    for module in modules:
        for node in ast.walk(ast.parse((root / module).read_text())):
            if not isinstance(node, ast.Call):
                continue
            target = node.func
            if isinstance(target, ast.Name) and target.id in forbidden_names:
                violations.append((module, node.lineno))
            if isinstance(target, ast.Attribute) and target.attr in slot_names:
                parent = ast.unparse(target.value).split(".")[-1]
                if parent in {"reader", "readers", "registration", "options"}:
                    violations.append((module, node.lineno))
            if isinstance(target, ast.Subscript) and ast.unparse(target.value).endswith("options"):
                violations.append((module, node.lineno))
    assert not violations


# Several reads share one reader budget here; check results, not load (the timeout cases below
# keep the 1 s cap).
@pytest.mark.usefixtures("unhurried_read_budget")
@pytest.mark.parametrize("case", ["core", "one_day", "undeclared"])
async def test_sdk_and_history_choose_from_the_same_daily_window(reads, sessions, case):
    registry, client, app = reads
    host = app.state.plugin_readers
    install_host_context(app)
    app.state.settings.source_precedence_health = "FITBIT"
    await store(sessions, "steps", steps("synthetic-window-end", count=7, start=START))
    calls = Counter()
    windows = []
    older = DAY - timedelta(days=1)

    def publish(owner, *, metrics, make_rows):
        async def daily(_call, window):
            calls[owner] += 1
            windows.append(window)
            return [sdk.DailyRead(make_rows(owner, window))]

        pending = builder(["sources"], plugin_id=owner)
        pending.context.readers.add(
            "synthetic", daily=daily, daily_metrics=metrics, source_code=owner, label=LABEL
        )
        registry.publish(replace(pending.seal(), archive_sha256="71" * 32))

    def rows(owner, window):
        cell = sdk.DailyValue(-0.0, owner, f"PLUGIN:{owner}")
        if case == "undeclared":
            return {older: {"steps": cell}}
        result = {DAY: {"steps": sdk.DailyValue(window.stop.day, owner, cell.provider)}}
        if case == "one_day":
            result[older] = {"steps": cell}
        return result

    publish(OWNER, metrics=("resting_bpm",) if case == "undeclared" else ("steps",), make_rows=rows)
    publish(
        HEALTHY,
        metrics=None,
        make_rows=lambda owner, _: {DAY: {"steps": sdk.DailyValue(None, owner, f"PLUGIN:{owner}")}},
    )
    expected_window = sdk.ReadWindow(START - timedelta(days=29), WINDOW.stop, "UTC", ("steps",))
    health = sdk.CivilWindow(
        expected_window.start.date().isoformat(), WINDOW.stop.date().isoformat(), "UTC"
    )
    ledger = ReceiptLedger(
        Invocation(
            "example.health-consumer",
            1,
            "board",
            "metric",
            (expected_window.start, expected_window.stop),
        )
    )
    port = BoundHealth(
        HostHealthReads(sessions, app.state.settings, host.snapshot).bind(),
        ReadAccess(lambda: True, True, True),
        ledger,
        None,
    )
    before = await get(client, HISTORY)
    old, latest = (before["days"][i]["value"] for i in (1, 0))
    assert latest == 7 and old == (0 if case == "one_day" else None)
    expected_calls = Counter({HEALTHY: 1} if case == "undeclared" else {OWNER: 1, HEALTHY: 1})
    assert calls == expected_calls
    sdk_values = await port.daily("steps", window=health)
    [latest_row, old_row, *_] = reversed(sdk_values.rows)
    assert pack("!d", latest_row.value) == pack("!d", latest)
    assert old_row.value == old and latest_row.evidence.count > 0
    assert latest_row.ref in ledger._refs and sdk_values.ref in ledger._refs
    assert not isinstance(latest_row.selected, ReaderSelection)
    coverage = await port.coverage("steps", window=health)
    assert coverage.ref in ledger._refs
    assert coverage.evidence.count == latest_row.evidence.count + (case == "one_day")
    if case == "one_day":
        assert pack("!d", old_row.value) == pack("!d", old)
        assert isinstance(old_row.selected, ReaderSelection)
        origin = old_row.selected.origin
        assert (origin.kind, origin.plugin_id, origin.reader_id, origin.release_digest) == (
            "plugin_reader",
            OWNER,
            "synthetic",
            "71" * 32,
        )
        assert old_row.method_version == "plugin/daily/1"
        assert old_row.evidence.count == 1 and old_row.evidence.ids[0].startswith("reader.")
        assert {group.days for group in coverage.selections} == {1}
        assert {group.selected for group in coverage.selections} == {
            latest_row.selected,
            old_row.selected,
        }
        receipt, _ = ledger._refs[coverage.ref]
        assert any(member.selected == old_row.selected for member in receipt.members)
    assert calls == expected_calls + expected_calls + expected_calls
    assert windows == [expected_window] * sum(calls.values())
    if case == "undeclared":
        card = await get(client, f"/api/dashboard?end_date={DAY}&days=2")
        assert all(row["steps"] is None for row in card["days"] if row["date"] == str(older))
        assert calls[OWNER] == 1


@pytest.mark.usefixtures("unhurried_read_budget")
@pytest.mark.parametrize("operation", ["sleep_sessions", "coverage"])
@pytest.mark.parametrize("winner", ["core", "plugin"])
async def test_sleep_read_requires_core_winner_for_receipts(reads, sessions, operation, winner):
    registry, client, app = reads
    app.state.settings.source_precedence_health = "FITBIT"
    if winner == "core":
        await store(
            sessions,
            "sleep",
            sleep(
                "synthetic-sleep",
                start=START + timedelta(minutes=5),
                end=START + timedelta(minutes=12),
            ),
        )
    windows = []

    async def daily(_call, window):
        windows.append(window)
        return [
            sdk.DailyRead({DAY: {"sleep_seconds": sdk.DailyValue(0, OWNER, f"PLUGIN:{OWNER}")}})
        ]

    pending = builder(["sources"], plugin_id=OWNER)
    pending.context.readers.add(
        "sleeper", daily=daily, daily_metrics=("sleep_seconds",), source_code=OWNER, label=LABEL
    )
    registry.publish(pending.seal())
    history_window = sdk.ReadWindow(
        START - timedelta(days=29), WINDOW.stop, "UTC", ("sleep_seconds",)
    )
    ledger = ReceiptLedger(
        Invocation(
            "example.sleep-consumer",
            1,
            "sleep",
            "metric",
            (history_window.start, history_window.stop),
        )
    )
    port = BoundHealth(
        HostHealthReads(sessions, app.state.settings, app.state.plugin_readers.snapshot).bind(),
        ReadAccess(lambda: True, True, True),
        ledger,
        None,
    )
    window = sdk.CivilWindow(
        history_window.start.date().isoformat(), WINDOW.stop.date().isoformat(), "UTC"
    )

    async def read():
        if operation == "coverage":
            return await port.coverage("sleep_sessions", window=window)
        return await port.sleep_sessions(window=window)

    if winner == "plugin":
        with pytest.raises(sdk.HealthReadError, match="^reader_scope_unsupported$"):
            await read()
        assert not ledger._refs
    else:
        result = await read()
        assert result.ref in ledger._refs
        selected, _ = ledger._refs[result.ref]
        [row] = selected.members
        board = await get(client, "/api/dashboard/history?metric=sleep")
        assert pack("!d", row.value) == pack("!d", board["days"][0]["value"])
        assert row.selected.source == "FITBIT" and row.evidence.count
    assert windows == [history_window] * (2 if winner == "core" else 1)


@pytest.mark.parametrize("failure", ["capacity", "timeout"])
@pytest.mark.parametrize("intersects", [False, True])
async def test_scoped_reader_failure_is_atomic(
    reads, sessions, worker, tmp_path, failure, intersects
):
    registry, _, app = reads
    host = app.state.plugin_readers
    install_host_context(app)
    host.runtime.budgets = replace(host.runtime.budgets, callback_seconds=0.15)
    source = failure_source("daily", failure).replace(
        "daily=fail,", 'daily=fail, daily_metrics=("steps",),'
    )
    if failure == "capacity":
        source = source.replace("    os._exit(71)\n", "    return []\n")
    await load(worker, tmp_path / "fixture", source)
    registry.publish(worker.loaded.registrations)
    ledger = ReceiptLedger(
        Invocation("example.failure-consumer", 1, "failure", "metric", (WINDOW.start, WINDOW.stop))
    )
    port = BoundHealth(
        HostHealthReads(sessions, app.state.settings, host.snapshot).bind(),
        ReadAccess(lambda: True, True, True),
        ledger,
        None,
    )
    window = sdk.CivilWindow(DAY.isoformat(), WINDOW.stop.date().isoformat(), "UTC")
    # The refused read and the recovered one share the 0.15 s; only the timeout may spend it.
    with stopped_loop_clock() if failure == "capacity" else nullcontext():
        async with occupied(worker, failure, sessions):
            if intersects:
                with pytest.raises(sdk.HealthReadError, match="^read_context_unavailable$"):
                    await port.daily("steps", window=window)
                assert not ledger._refs
            else:
                page = await port.daily("resting_bpm", window=window)
                [row] = page.rows
                assert row.value is None and page.ref in ledger._refs
                assert worker.loaded.process.returncode is None
        if intersects and failure == "capacity":
            recovered = await port.daily("steps", window=window)
            assert recovered.rows[0].value is None and recovered.ref in ledger._refs
    assert host.runtime.in_use == 0
