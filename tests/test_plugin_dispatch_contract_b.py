"""Compare the registered callback values and domain diagnostics across both dispatchers."""

import asyncio
import os
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock

import pytest
from support.plugin_dispatch_project import project
from test_plugin_archive import archive_sessions as archive_sessions
from test_plugin_archive import capacity as capacity
from test_plugin_dispatch_process import WINDOW, context, in_process
from test_plugin_worker_registration import deadline
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.api.plugin_dispatch import json_result
from app.api.plugin_extension_http import parse_json
from app.cli.plugin_development import PluginCommandError
from app.core import plugin_sdk as sdk
from app.core.plugin_dispatch_port import ReplayUnit, dispatch_for
from app.core.plugin_sdk_schema import READER_RESULT_ITEMS
from app.core.plugin_types import LegacySourceBinding
from app.plugin_dispatch_results import CallbackFailed
from app.services.archive.plugin_adoption import canonical_json, content_hash
from app.services.archive.plugin_records import replay_record
from app.services.interpretation.plugin_metrics import PluginMetricError, checked_result, size
from app.services.operations.plugin_export import selection
from app.services.operations.plugin_sending import DeliveryAttempt, DeliveryHttp, SendError
from app.services.providers.plugin_import_limits import ImportParseError
from app.services.providers.plugin_imports import FileOperation, ImportLease
from app.services.providers.plugin_ingress import IngressError, summary
from app.services.synchronization.plugin_runtime import PluginRuntime

OWNER = "fixture.worker"
EXTENSIONS = (
    "routes",
    "frontend",
    "exporters",
    "sources",
    "jobs",
    "metrics",
    "imports",
    "senders",
    "webhooks",
)
CODE = """
import os
from collections import OrderedDict
from pathlib import Path
from app.core.plugin_sdk import DailyRead, DailyValue, Download, MetricResult

seen = []
def effect(name, value):
    seen.append([name, value, os.getpid()])

async def route(call):
    mode = call.settings.get("mode")
    if mode == "refresh":
        await call.metrics.refresh("sample")
        return 17
    if mode == "ordered":
        return OrderedDict([("second", 2), ("first", chr(0))])
    if mode == "effects":
        return seen
    return call.json

async def exported(call, selected):
    if call.settings.get("mode") == "refresh":
        await call.metrics.refresh("sample")
    if call.settings.get("mode") == "generator":
        async def lazy():
            yield str(os.getpid()).encode()
        return Download(lazy(), "text/plain", "synthetic.txt")
    data = "/".join((type(selected["metrics"]).__name__, *selected["metrics"],
                     type(selected["sources"]).__name__, *selected["sources"]))
    return Download(data.encode(), "text/plain", "sample.txt")

async def normal(call, batch, records):
    if call.settings.get("mode") == "bad":
        return -1
    assert [row["key"] for row in records] == ["older", "newer"]
    assert len(records[0]["body"]) == 2 * 1024 * 1024
    return len(records)

async def metric(call, window):
    evidence = "x" * call.settings.get("evidence_size", 9000)
    raw = dict(value=17, unit="units", method_version="fixture-v1", evidence=[evidence])
    if call.settings.get("mode") == "raw":
        return {"metric": {**raw, "evidence": ["invented"]}}
    return MetricResult(**{**raw, "evidence": tuple(raw["evidence"])})

async def daily(call, window):
    if call.settings.get("empty"):
        return (DailyRead({}),) * call.settings["size"]
    return tuple(DailyRead({window.start.date(): {"steps": DailyValue(17, "fixture.worker",
                 "PLUGIN:fixture.worker")}}, [None, 17.0]) for _ in range(call.settings["size"]))

async def webhook(call, body):
    return {"status": "bogus"}

async def imported(call, chunks, operation):
    if call.settings.get("mode") == "summary":
        return {"status": "bogus"}
    if call.settings.get("mode") == "parser":
        async def consume(records):
            raise AssertionError("parser consumed unexpected records")
        def parse(stream):
            Path(call.settings["marker"]).write_text(str(os.getpid()))
            return ()
        await operation.parse(chunks, parse, consume)
    await operation.progress(stage="fixture-invalid-phase", completed=0)

async def job(call):
    effect("job", call.plugin_id)

async def event(call, item):
    effect("event", [item.id, item.window.start.isoformat(), item.counts["sample"]])

async def sender(call, selected):
    if hasattr(call, "http"):
        await call.http.post("https://synthetic-other.invalid", json={"fixture": True})
    effect("sender", [type(selected["sources"]).__name__, *selected["sources"]])

def setup(ctx):
    ctx.routes.add("GET", "/sample", route)
    ctx.exporters.add("synthetic-export", exported)
    ctx.normalizers.add("synthetic-archive", normal)
    ctx.metrics.add("sample", metric, unit="units", method_version="fixture-v1")
    ctx.readers.add("synthetic-reader", source_code="fixture.worker",
                    label={"tr":"Test","en":"Test"}, daily=daily)
    ctx.imports.add("synthetic-import", imported, media_types=["text/plain"], max_upload_bytes=128,
                    max_uncompressed_bytes=128)
    ctx.jobs.add("synthetic-job", job, interval_seconds=120)
    ctx.events.subscribe("sync.completed", event)
    ctx.senders.add("synthetic-send", sender, hosts=["fixture.invalid"])
    ctx.webhooks.add("synthetic-hook", webhook, secret="sample_token", max_body_bytes=128)
"""
SELECTED = MappingProxyType(
    selection(
        {
            "start_date": "2095-03-02",
            "end_date": "2095-03-03",
            "timezone": "UTC",
            "metrics": ["z", "a"],
            "sources": ["source-z", "source-a"],
        }
    )
)


class Calls:
    def __init__(self, registrations):
        self.registrations = registrations
        self.dispatch = dispatch_for(registrations)

    def proxy(self, interface, slot=None):
        [entry] = [item for item in self.registrations.descriptors if item.interface == interface]
        return entry.registration.callback if slot is None else entry.options[slot]

    async def route(self, call):
        async with self.dispatch.route(self.proxy("routes"), call, deadline=deadline()) as value:
            return value

    async def export(self, call):
        async with self.dispatch.export(
            self.proxy("exporters"), call, SELECTED, deadline=deadline()
        ) as download:
            if isinstance(download.body, bytes):
                return download.body
            return b"".join([chunk async for chunk in download.body])


@pytest.fixture
async def pair(tmp_path, worker):
    await worker.load(project(tmp_path, CODE, extensions=EXTENSIONS, receiver=True))
    return Calls(in_process(worker, CODE)), Calls(worker.loaded.registrations)


async def test_b02_plain_metric_dictionary_stays_plain(pair):
    call = context(settings={"mode": "raw"})

    async def result(path):
        return await path.dispatch.metric(path.proxy("metrics"), call, WINDOW, deadline=deadline())

    want = await result(pair[0])
    got = await result(pair[1])
    assert type(got) is type(want) is dict
    assert got == want
    for raw in (want, got):
        with pytest.raises(PluginMetricError, match="^invalid_metric_result$"):
            checked_result(raw, "units", "fixture-v1", 64 * 1024)


async def test_b13_metric_evidence_uses_owner_budget(pair):
    for path in pair:
        raw = await path.dispatch.metric(
            path.proxy("metrics"), context(), WINDOW, deadline=deadline()
        )
        result = checked_result(raw, "units", "fixture-v1", 64 * 1024)
        assert type(raw) is sdk.MetricResult and type(result.value) is int
        assert result.evidence == ("x" * 9000,)


@pytest.mark.parametrize("mode", ["ordered", "json"])
async def test_b14_route_round_trips_http_json(pair, mode):
    document = parse_json(b'{"second":2,"first":"\\u0000"}')
    call = context(settings={"mode": mode}, json=document)
    responses = [json_result(await path.route(call), 65536, head=False) for path in pair]
    assert responses[1].body == responses[0].body == b'{"second":2,"first":"\\u0000"}'


@pytest.mark.parametrize("interface", ["route", "export"])
async def test_b05_stream_owner_shares_only_its_root_admission(pair, interface):
    for path in pair:
        snapshot = {OWNER: path.registrations}
        runtime = PluginRuntime(snapshot.copy, capacity=1)
        entered = []

        async def refresh(local_id, runtime=runtime, entered=entered):
            async with runtime.admit(OWNER):
                assert runtime.in_use == 1
                entered.append(local_id)
                return None

        call = context(settings={"mode": "refresh"}, metrics=SimpleNamespace(refresh=refresh))

        async def independent(runtime=runtime):
            with pytest.raises(ValueError, match="^runtime_capacity$"):
                async with runtime.admit(OWNER):
                    pytest.fail("independent work reused the root admission")

        async with runtime.admit(OWNER):
            await asyncio.create_task(independent())
            got = await getattr(path, interface)(call)
            assert runtime.in_use == 1
        assert entered == ["sample"]
        assert got == (17 if interface == "route" else b"tuple/z/a/tuple/source-z/source-a")
        assert runtime.in_use == 0


async def test_b12_sender_filters_and_callback_side_effects_match(pair, worker):
    for path, pid in zip(pair, (os.getpid(), worker.loaded.process.pid), strict=True):
        call = context(settings={"mode": "effects"})
        await path.dispatch.job(path.proxy("jobs"), call, deadline=deadline())
        await path.dispatch.event(
            path.proxy("events"),
            call,
            sdk.SyncEvent("synthetic-event", OWNER, WINDOW, {"sample": 2}),
            deadline=deadline(),
        )
        await path.dispatch.sender(path.proxy("senders"), call, SELECTED, deadline=deadline())
        assert await path.route(call) == [
            ["job", OWNER, pid],
            ["event", ["synthetic-event", WINDOW.start.isoformat(), 2], pid],
            ["sender", ["tuple", "source-z", "source-a"], pid],
        ]
        assert await path.export(call) == b"tuple/z/a/tuple/source-z/source-a"


def archived(key, data):
    row = dict(
        id=key,
        source_key=key,
        body=canonical_json(data),
        legacy=True,
        content_hash=content_hash(data),
        channel="synthetic",
        source_name=None,
        source_timezone=None,
        device=None,
        start_time=None,
        end_time=None,
        payload_id=None,
    )
    binding = LegacySourceBinding(OWNER, "synthetic", "synthetic", OWNER)
    result, _ = replay_record(row, binding, "synthetic")
    return result


async def test_b04_real_legacy_replay_envelope_reaches_normalizer_in_order(pair):
    records = [archived("older", "x" * (2 * 1024 * 1024)), archived("newer", {"sample": 17})]
    batch = Mock(spec=sdk.ArchiveBatch)
    batch.session = None
    for path in pair:
        assert (
            await path.dispatch.normalize(
                path.proxy("normalizers"),
                context(),
                records,
                unit=ReplayUnit(batch),
                deadline=deadline(),
            )
            == 2
        )


@pytest.mark.parametrize(
    "mode, error, code",
    [
        ("progress", IngressError, "invalid_progress"),
        ("parser", ImportParseError, "parser_left_input"),
    ],
)
async def test_b15_import_preserves_specific_error(pair, mode, error, code, tmp_path, worker):
    async def progress(**kwargs):
        await ImportLease.progress(None, **kwargs)

    async def body():
        if mode == "parser":
            yield b"synthetic"

    for path, pid in zip(pair, (os.getpid(), worker.loaded.process.pid), strict=True):
        runtime = PluginRuntime(lambda path=path: {OWNER: path.registrations})
        lease = SimpleNamespace(
            id="synthetic-operation",
            plugin_id=OWNER,
            cancelled=False,
            progress=progress,
            check_cancelled=lambda: None,
            output_limit=128,
            input_limit=128,
            host=SimpleNamespace(idle_seconds=2, runtime=runtime),
            last_progress=0,
        )
        operation = FileOperation(lease)
        marker = tmp_path / f"parser-pid-{pid}"
        call = context(
            operation=operation,
            settings={"mode": mode, "marker": str(marker)},
            work=runtime.work(OWNER),
        )
        with pytest.raises(error, match=f"^{code}$") as failure:
            async with runtime.admit(OWNER):
                await path.dispatch.import_file(
                    path.proxy("imports"), call, body(), deadline=deadline(), input_limit=128
                )
        if mode == "progress":
            assert failure.value.status_code == 400
        else:
            assert marker.read_text() == str(pid)


async def test_b15_bad_count_keeps_cli_error(pair):
    batch = Mock(spec=sdk.ArchiveBatch)
    batch.session = None
    for path in pair:
        with pytest.raises(PluginCommandError, match="^invalid_replay_result$"):
            count = await path.dispatch.normalize(
                path.proxy("normalizers"),
                context(settings={"mode": "bad"}),
                [],
                unit=ReplayUnit(batch),
                deadline=deadline(),
            )
            if type(count) is not int or count < 0:
                raise PluginCommandError("invalid_replay_result", 1)


async def test_b16_many_reader_rows_and_exact_types_survive_finite_transfer(pair):
    call = context(settings={"size": 10001})
    for path in pair:
        rows = await path.dispatch.read(
            path.proxy("readers", "daily"), "daily", call, WINDOW, deadline=deadline()
        )
        assert type(rows) is tuple and len(rows) == 10001
        assert type(rows[0].step_hours[1]) is float
        assert type(rows[0].days[WINDOW.start.date()]["steps"].value) is int


async def test_b01_webhook_reuses_pending_receipt(archive_sessions, capacity, tmp_path, worker):
    from support.plugin_capacity_delivery_b import exercise_capacity

    await exercise_capacity(archive_sessions, capacity, tmp_path, worker)


async def test_b15_sender_reconstructs_host_delivery_error(pair, caplog):
    intent = SimpleNamespace(service=SimpleNamespace(endpoint="https://synthetic-approved.invalid"))
    for path in pair:
        attempt = DeliveryAttempt(None, intent)
        call = context(http=DeliveryHttp(attempt.issue))
        with pytest.raises(SendError, match="^destination_refused$"):
            await path.dispatch.sender(path.proxy("senders"), call, SELECTED, deadline=deadline())
        assert attempt.failure == "destination_refused"
    assert "synthetic-other.invalid" not in caplog.text


async def test_b16_reader_enforces_slot_limit(pair):
    slot = "daily"
    limit = READER_RESULT_ITEMS[slot]
    path = pair[1]

    async def read(size):
        call = context(settings={"size": size, "empty": True})
        return await path.dispatch.read(
            path.proxy("readers", slot), slot, call, WINDOW, deadline=deadline()
        )

    assert len(await read(limit)) == limit
    with pytest.raises(CallbackFailed, match="^sdk_payload_budget$"):
        await read(limit + 1)
    assert len(await read(1)) == 1


async def test_lazy_download_producer_runs_in_the_worker(pair, worker):
    call = context(settings={"mode": "generator"})
    assert await pair[0].export(call) == str(os.getpid()).encode()
    assert await pair[1].export(call) == str(worker.loaded.process.pid).encode()


async def test_b13_metric_output_budget_on_both_sides(pair):
    limit = 64 * 1024
    base = size(sdk.MetricResult(17, "units", "fixture-v1", ("",)), limit, "metric_output_budget")

    async def publish(path, length):
        result = await path.dispatch.metric(
            path.proxy("metrics"),
            context(settings={"evidence_size": length}),
            WINDOW,
            deadline=deadline(),
        )
        return checked_result(result, "units", "fixture-v1", limit)

    for path in pair:
        assert len((await publish(path, limit - base)).evidence[0]) == limit - base
        with pytest.raises(PluginMetricError, match="^metric_output_budget$"):
            await publish(path, limit - base + 1)


@pytest.mark.parametrize("value", ["letters: \\u0000", {"http_json": "literal-field"}])
async def test_b14_route_does_not_confuse_escape_tag_with_author_json(pair, value):
    call = context(json=value)
    for path in pair:
        assert await path.route(call) == value


@pytest.mark.parametrize("interface", ["webhooks", "imports"])
async def test_b15_invalid_delivery_summary_matches_owner(pair, interface):
    async def no_input():
        if False:
            yield b""

    call = context(body=b"synthetic", operation=None, settings={"mode": "summary"})
    for path in pair:
        with pytest.raises(IngressError, match="^invalid_import_summary$") as failure:
            if interface == "webhooks":
                value = await path.dispatch.webhook(
                    path.proxy(interface), call, call.body, deadline=deadline()
                )
            else:
                value = await path.dispatch.import_file(
                    path.proxy(interface), call, no_input(), deadline=deadline(), input_limit=128
                )
            summary(value)
        assert failure.value.status_code == 400
