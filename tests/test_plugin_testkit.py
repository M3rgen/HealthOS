"""Developer fixtures are imported separately from the installed host runtime."""

import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.cli.plugin_authoring import check_project, new_project
from app.core.plugin_sdk import ReadWindow
from plugin_testkit.healthos_plugin_testkit.archive import SyntheticArchive
from plugin_testkit.healthos_plugin_testkit.frontend import FrontendFixture
from plugin_testkit.healthos_plugin_testkit.host import PluginHost

ROOT = Path(__file__).resolve().parents[1]


def updated(root, text):
    manifest = check_project(root)
    module = manifest["entrypoint"].partition(":")[0]
    (root / module / "__init__.py").write_text(text)


def test_generated_repository_runs_normal_pytest_in_a_separate_process(tmp_path, monkeypatch):
    root = new_project("owner.daily", tmp_path / "demo")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--parent-suite-only-option")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=root,
        env={
            **{name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")},
            "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "plugin_testkit", ROOT))),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout


async def test_real_registration_context_mock_http_private_files_and_jobs(tmp_path):
    root = new_project("owner.daily", tmp_path / "pluginsrc")
    manifest = root / "healthos-plugin.toml"
    manifest.write_text(
        manifest.read_text()
        .replace('["routes", "frontend"]', '["routes", "jobs", "frontend"]')
        .replace("secrets = false", "secrets = true")
        .replace("outbound_hosts = []", 'outbound_hosts = ["service.example"]')
        .replace(
            "[frontend]",
            """[[secrets]]
name = "api_token"
title = { tr = "Anahtar", en = "Token" }
min_length = 4
required_for_activation = true

[frontend]""",
        )
    )
    updated(
        root,
        """from .helpers import route

def setup(ctx):
    async def work(call):
        await call.archive.append_records([{"kind":"scores", "key":"daily", "body":{"score":1}}])
    ctx.routes.add("GET","/status/{day}",route)
    ctx.jobs.add("refresh",work,interval_seconds=60)
""",
    )
    (root / "plugin_owner__daily/helpers.py").write_text("""async def route(call):
    reply = await call.http.request("GET","https://service.example/demo")
    await call.jobs.enqueue("refresh",dedupe_key="today")
    token = await call.secrets.read("api_token")
    return {"day": call.path["day"], "has_token": bool(token), "mock": reply.status_code}
""")
    host = PluginHost(tmp_path / "private")
    host.http.respond("GET", "https://service.example/demo", status=202)
    with pytest.raises(ValueError, match="missing_configuration"):
        await host.load(root)
    try:
        await host.load(root, secrets={"api_token": "fixture-value"})
        assert (await host.request("GET", "/status/monday")).json() == {
            "day": "monday",
            "has_token": True,
            "mock": 202,
        }
        await host.request("GET", "/status/monday")
        assert len(host.jobs.queue) == 1
        await host.run_pending()
        assert len(host.archive.records) == 1
        assert host.http.requests[0][:2] == ("GET", "https://service.example/demo")
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in (tmp_path / "private").iterdir())
        with pytest.raises(ValueError, match="undeclared_fixture_host"):
            await host.http.request("GET", "https://unlisted.example/demo")
        host.http.respond("GET", "https://service.example:8443/demo")
        with pytest.raises(ValueError, match="undeclared_fixture_host"):
            await host.http.request("GET", "https://service.example:8443/demo")
        with pytest.raises(ValueError, match="no_mock_response"):
            await host.http.request("GET", "https://service.example/missing")
    finally:
        await host.stop()
    assert (await host.request("GET", "/status/monday")).status_code == 404
    await host.load(root)
    assert len(host.archive.records) == 1
    await host.stop()


@pytest.mark.parametrize("defect", ["definition", "source"])
async def test_synthetic_daily_rejects_false_spo2_metadata_before_receipt(defect):
    from test_plugin_health_wire import WINDOW, daily_page, ledger, measured_day

    from app.core import plugin_sdk as sdk
    from plugin_testkit.healthos_plugin_testkit.health import SyntheticHealth

    row = measured_day("spo2")
    fixtures = SyntheticHealth()
    fixtures.add(daily_page("spo2", row))
    bound = fixtures.bind(ledger().invocation, "read")
    assert (await bound.daily("spo2", window=WINDOW)).rows[0].definition == row.definition

    forged = (
        replace(row, definition="daily_average")
        if defect == "definition"
        else replace(row, selected=replace(row.selected, source="Synthetic label"))
    )
    fixtures.add(daily_page("spo2", forged))
    with pytest.raises(sdk.HealthReadError, match="^unsupported_contract$"):
        await bound.daily("spo2", window=WINDOW)


@pytest.mark.parametrize("phase", ["setup", "start", "stop"])
async def test_lifecycle_cleanup_releases_private_namespace_and_resources(tmp_path, phase):
    project = new_project("owner.daily", tmp_path / "project")
    note = tmp_path / "disposals"
    updated(
        project,
        f"""from pathlib import Path

async def status(call):
    return {{}}

def setup(ctx):
    async def release():
        Path({str(note)!r}).write_text("released")
    ctx.resources.add(object(), close=release)
    ctx.routes.add("GET", "/status",status)
    if {phase!r}=="setup":
        raise RuntimeError("fixture setup")
    class Hooks:
        async def start(self):
            if {phase!r}=="start":
                raise RuntimeError("fixture start")
        async def stop(self):
            if {phase!r}=="stop":
                raise RuntimeError("fixture stop")
    return Hooks()
""",
    )
    host = PluginHost(tmp_path / "private")
    private_before = {name for name in sys.modules if name.startswith("_healthos_plugin_")}
    with pytest.raises(RuntimeError, match="fixture " + phase):
        await host.load(project)
        await host.stop()
    assert not host.registry.snapshot() and note.read_text() == "released"
    assert {name for name in sys.modules if name.startswith("_healthos_plugin_")} == private_before


async def test_safe_mode_and_version_mismatch_precede_plugin_execution(tmp_path):
    project = new_project("owner.daily", tmp_path / "project")
    marker = tmp_path / "imported"
    updated(project, f"from pathlib import Path\nPath({str(marker)!r}).touch()")
    host = PluginHost(tmp_path / "private", host_version="0.5.0")
    await host.load(project, safe_mode=True)
    with pytest.raises(ValueError, match="incompatible_host"):
        await host.load(project)
    assert not marker.exists() and not host.registry.snapshot()


async def test_archive_retains_versions_and_payloads_and_batch_rolls_back():
    archive = SyntheticArchive("owner.daily")
    payload = await archive.append_payload(b'{"synthetic":1}', media_type="application/json")
    original = {
        "kind": "scores",
        "key": "weekday",
        "body": {"score": 1},
        "payload_id": payload.id,
        "start_time": "2025-12-31T21:00:00-03:00",
    }
    v1, repeat = await archive.append_records([original, original])
    [v2] = await archive.append_records([original | {"body": {"score": 2}}])
    assert v1.id == repeat.id and repeat.duplicate and v1.id != v2.id
    detached = archive.records
    detached[0]["body"]["score"] = 999
    assert archive.records[0]["body"]["score"] == 1
    with pytest.raises(ValueError, match="unknown_payload"):
        await archive.append_records(
            [
                original | {"key": "second"},
                original | {"payload_id": "99999999-9999-4999-8999-999999999999"},
            ]
        )
    assert len(archive.records) == 2
    await archive.append_records(
        [
            original | {"key": "early", "start_time": "2026-01-01T01:00:00+02:00"},
            original | {"key": "undated", "start_time": None},
        ]
    )
    pages = [
        p async for p in archive.replay("scores", since="2026-01-01", transaction=None, page_size=1)
    ]
    assert [[r["record_id"] for r in p] for p in pages] == [[v2.id]]


def test_frontend_fixture_runs_actual_mount_locale_update_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "plugin_testkit"))
    project = new_project("owner.daily", tmp_path / "project")
    result = FrontendFixture().render(project, locale="en", next_locale="tr")
    assert (result["initial"], result["updated"], result["after_cleanup"]) == (
        "Plugin status",
        "Eklenti durumu",
        "",
    )
    assert result["remaining_subscriptions"] == 0 and not result["calls"]


async def test_routes_validate_real_defaulted_arguments_and_installed_version(tmp_path):
    from importlib.metadata import version

    project = new_project("owner.daily", tmp_path / "project")
    updated(
        project,
        """async def echo(call):
    return call.json

def setup(ctx):
    schema = {
        "type": "object",
        "properties": {
            "value": {"type": "string", "x-labels": {"en": "Value", "tr": "Değer"}},
            "size": {"type": "integer", "default": 3, "x-labels": {"en": "Size", "tr": "Boyut"}},
        },
        "required": ["value"],
        "additionalProperties": False,
    }
    ctx.routes.add("POST", "/echo", echo, input_schema=schema)
""",
    )
    host = PluginHost(tmp_path / "private")
    assert host.version == version("healthos")
    try:
        await host.load(project)
        assert (await host.request("POST", "/echo", json={"value": "ok"})).json() == {
            "value": "ok",
            "size": 3,
        }
        with pytest.raises(ValueError, match="missing_required_setting"):
            await host.request("POST", "/echo", json={})
    finally:
        await host.stop()


async def test_registered_metric_runs_with_synthetic_health_and_owned_receipts(tmp_path):
    from dataclasses import replace

    from test_plugin_health_wire import CUTOFF, WINDOW, page

    from app.core.plugin_health_contract import instant_us, parse_instant

    project = new_project("example.synthetic", tmp_path / "project")
    manifest = project / "healthos-plugin.toml"
    manifest.write_text(
        manifest.read_text().replace(
            '["routes", "frontend"]', '["routes", "jobs", "metrics", "frontend"]'
        )
    )
    updated(
        project,
        """
from app.core.plugin_sdk import CivilWindow

WINDOW = CivilWindow("2042-01-06", "2042-01-08", "UTC")
last_ref = None

async def measured(call, window):
    response = await call.health.daily("hrv_ms", window=WINDOW)
    return call.metrics.result(value=response.rows[0].value, inputs=(response.ref,), parameters={})

async def empty(call, window):
    response = await call.health.daily("hrv_ms", window=WINDOW)
    return call.metrics.result(value=0, inputs=(response.rows[1].ref,), parameters={})

async def legacy(call, window):
    return {"value": 0, "unit": "ms", "method_version": "fixture/1", "evidence": ["legacy"]}

async def read_in_job(call):
    global last_ref
    response = await call.health.daily("hrv_ms", window=WINDOW)
    last_ref = response.ref
    return response.rows[0].value

async def read_in_route(call):
    response = await call.health.daily("hrv_ms", window=WINDOW)
    return {"value": response.rows[0].value, "missing": response.rows[1].value}

async def foreign(call, window):
    return call.metrics.result(value=0, inputs=(last_ref,), parameters={})

def setup(ctx):
    for key, callback in (
        ("measured", measured), ("empty", empty), ("legacy", legacy), ("foreign", foreign)
    ):
        ctx.metrics.add(key, callback, unit="ms", method_version="fixture/1")
    ctx.jobs.add("read", read_in_job, interval_seconds=60)
    ctx.routes.add("GET", "/read", read_in_route)
""",
    )
    from app.core import plugin_sdk as sdk
    from app.core.plugin_health_contract import window_bounds

    start, stop = window_bounds(WINDOW)
    bounds = sdk.ReadWindow(start, stop)
    host = PluginHost(tmp_path / "private")
    host.health.add(replace(page(), ref=""))
    try:
        await host.load(project)
        assert not hasattr(host.call(), "health")
        assert (await host.request("GET", "/read")).json() == {"value": 0, "missing": None}
        assert await host.run_job("read") == 0
        result = await host.metric("measured", bounds)
        assert result.value == 0 and result.evidence.count == 1
        assert result.selection[0].selection_mode == "full_query"
        assert result.cutoff_us == instant_us(parse_instant(CUTOFF))
        assert (await host.metric("legacy", bounds))["value"] == 0
        with pytest.raises(sdk.MetricHistoryError, match="^invalid_ref$"):
            await host.metric("foreign", bounds)
        with pytest.raises(sdk.MetricHistoryError, match="^invalid_metric_result$"):
            await host.metric("empty", bounds)
        await host.stop()
        manifest.write_text(
            manifest.read_text().replace('health_data = "read"', 'health_data = "none"')
        )
        await host.load(project)
        with pytest.raises(sdk.HealthReadError, match="^health_declaration_required$"):
            await host.metric("measured", bounds)
    finally:
        await host.stop()


@pytest.mark.parametrize("quota", ["rows", "bytes"])
@pytest.mark.parametrize("fits", [False, True])
async def test_health_delivery_budget_matches_production(sessions, tmp_path, quota, fits):
    from dataclasses import replace

    from support.metric_runtime import (
        METRIC,
        OWNER,
        WINDOW,
        history,
        legacy,
        make_host,
        record_measurement,
        refresh,
        register,
    )

    from app.core import plugin_sdk as sdk
    from app.core.plugin_evidence_codec import encode_json

    real = make_host(sessions, tmp_path / "host")
    await record_measurement(sessions)

    async def metric(call, _window):
        for _ in range(2):
            await call.health.daily("resting_bpm", window=WINDOW)
        return legacy(9)

    register(real, metric)
    async with real.runtime.admit(OWNER):
        fixture = await real.contexts.job(OWNER).health.daily("resting_bpm", window=WINDOW)
    if quota == "rows":
        budgets = replace(real.runtime.budgets, metric_records=1 + fits)
    else:
        budgets = replace(
            real.runtime.budgets, metric_input_bytes=2 * len(encode_json(fixture)) - (not fits)
        )
    real.contexts.metrics.budgets = budgets

    kit = PluginHost(tmp_path / "kit")
    project = new_project("example.synthetic", tmp_path / "project")
    manifest = project / "healthos-plugin.toml"
    manifest.write_text(
        manifest.read_text().replace('["routes", "frontend"]', '["metrics", "frontend"]')
    )
    updated(
        project,
        """
from app.core.plugin_sdk import CivilWindow

async def metric(call, window):
    civil = CivilWindow("2004-03-19", "2004-03-20", "UTC")
    for _ in range(2):
        await call.health.daily("resting_bpm", window=civil)
    return {"value": 9, "evidence": ["synthetic"], "unit": "points", "method_version": "fixture/1"}

def setup(ctx):
    ctx.metrics.add("pulse-index", metric, unit="points", method_version="fixture/1")
""",
    )
    kit.runtime.budgets = budgets
    kit.health.add(fixture)
    try:
        await kit.load(project)
        if not fits:
            with pytest.raises(sdk.HealthReadError, match="^metric_input_budget$"):
                await refresh(real)
            with pytest.raises(sdk.HealthReadError, match="^metric_input_budget$"):
                await kit.metric(METRIC, WINDOW)
            assert not (await history(real)).items
        else:
            await refresh(real)
            [saved] = (await history(real)).items
            assert (await kit.metric(METRIC, WINDOW))["value"] == saved.value == 9
    finally:
        await kit.stop()


async def test_synthetic_database_result_is_flat_and_copies_rows():
    from plugin_testkit.healthos_plugin_testkit.host import SyntheticDatabase

    database = SyntheticDatabase()
    database.respond("select fixture_value", columns=["fixture_value"], rows=[[19]], rowcount=1)
    database.respond("select fixtures", columns=["fixture_value"], rows=[[19], [23]])
    async with database.transaction() as tx:
        value = await tx.execute("select fixture_value", {})
        assert value.columns == ("fixture_value",)
        assert value.rows == ((19,),)
        assert value.rowcount == 1
        assert value.scalar_one() == 19
        rows = value.all()
        rows.clear()
        assert value.all() == [(19,)]
        multiple = await tx.execute("select fixtures", {})
        with pytest.raises(ValueError, match="^sql_expected_one_scalar$"):
            multiple.scalar_one()
        with pytest.raises(ValueError, match="^use_test_postgres_for_sql_transactions$"):
            await tx.execute("select unconfigured_fixture", {})


@pytest.mark.parametrize(
    ("columns", "rows"),
    [
        (["sample"], [[None]] * 501),
        ([f"sample_{index}" for index in range(33)], []),
        (["sample"], [["s" * 4096]] * 300),
    ],
)
def test_synthetic_database_rejects_out_of_budget_results(columns, rows):
    from plugin_testkit.healthos_plugin_testkit.host import SyntheticDatabase

    with pytest.raises(ValueError, match="^sql_result_budget$"):
        SyntheticDatabase().respond("select fixture_value", columns=columns, rows=rows)


async def test_synthetic_sql_uses_real_result_and_cell_conversions():
    from datetime import UTC, date, datetime
    from decimal import Decimal
    from uuid import UUID

    from app.core.plugin_sql_result import SqlResult, sql_from_wire, sql_to_wire
    from plugin_testkit.healthos_plugin_testkit.host import SyntheticDatabase

    cell = {
        "fixture": [
            b"fixture-bytes",
            date(2099, 1, 1),
            datetime(2099, 1, 1, tzinfo=UTC),
            Decimal("1.25"),
            UUID(int=42),
        ]
    }
    expected = sql_from_wire(sql_to_wire(SqlResult(("fixture",), ((cell,),), 1)))
    database = SyntheticDatabase()
    database.respond("select fixture", columns=["fixture"], rows=[[cell]], rowcount=1)
    cell["fixture"].clear()
    actual = await database.execute("select fixture", {})
    assert type(actual) is SqlResult
    assert actual == expected
    with pytest.raises(TypeError):
        actual.scalar_one()["fixture"] = ()


@pytest.mark.parametrize(
    ("columns", "rows", "rowcount", "code"),
    [
        (["sample"], [["x" * 65537]], 1, "sql_result_budget"),
        (["sample", "sample"], [], None, "sql_result_columns"),
        (["sample"], [], -1, "sql_result_type"),
    ],
)
def test_synthetic_sql_rejects_invalid_cells_and_metadata(columns, rows, rowcount, code):
    from plugin_testkit.healthos_plugin_testkit.host import SyntheticDatabase

    with pytest.raises(ValueError, match=f"^{code}$"):
        SyntheticDatabase().respond("select fixture", columns=columns, rows=rows, rowcount=rowcount)


def test_real_worker_fixture_from_generated_project(tmp_path):

    project = new_project("owner.daily", tmp_path / "project")
    updated(
        project,
        """
import os
async def status(call):
    return {"pid": os.getpid(), "uid": os.geteuid()}
def setup(ctx):
    ctx.routes.add("GET", "/status", status)
""",
    )
    test = project / "tests" / "test_plugin.py"
    test.write_text("""
import os
from pathlib import Path

async def test_real_worker(plugin_worker):
    await plugin_worker.load(Path.cwd())
    [route] = plugin_worker.loaded.registrations.descriptors
    frame = await plugin_worker.call("routes", route.registration.local_id)
    assert frame.payload["value"]["pid"] == plugin_worker.loaded.process.pid
    assert frame.payload["value"]["pid"] != os.getpid()
    assert frame.payload["value"]["uid"] == os.geteuid()
""")
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    env["PYTHONPATH"] = os.pathsep.join(map(str, (ROOT / "plugin_testkit", ROOT)))
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:xdist"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout


@pytest.mark.parametrize("metric", ["steps", "spo2"])
async def test_new_daily_testkit_validates_full_origins_before_metric_result(metric, tmp_path):
    from test_plugin_health_wire import WINDOW, daily_page, measured_day

    from app.core import plugin_sdk as sdk
    from app.core.plugin_health_contract import evidence_for, window_bounds

    project = new_project("example.synthetic", tmp_path / "project")
    manifest = project / "healthos-plugin.toml"
    manifest.write_text(
        manifest.read_text().replace('["routes", "frontend"]', '["routes", "metrics", "frontend"]')
    )
    updated(
        project,
        f"""
from app.core.plugin_sdk import CivilWindow

async def measure(call, _window):
    response = await call.health.daily({metric!r}, window=CivilWindow(
        {WINDOW.first!r}, {WINDOW.until!r}, "UTC"
    ))
    return call.metrics.result(
        value=response.rows[0].value, inputs=(response.ref,), parameters={{}}
    )

async def status(_call):
    return {{"enabled": True}}

def setup(ctx):
    ctx.routes.add("GET", "/status", status)
    ctx.metrics.add("measure", measure, unit="points", method_version="fixture/1")
""",
    )
    valid = tuple(f"raw.apple.{index + 1}." + "f" * 64 for index in range(65))
    forged = (*valid[:-1], "raw.garmin.1." + "f" * 64)
    response = daily_page(metric, measured_day(metric, keys=valid))
    bounds = sdk.ReadWindow(*window_bounds(WINDOW))
    host = PluginHost(tmp_path / "private")
    try:
        await host.load(project)
        host.health.add(response, evidence_ids=(valid, ()))
        result = await host.metric("measure", bounds)
        assert result.value == 12.375 and result.evidence == evidence_for(valid)
        assert result.inputs.members[0].metric == metric
        host.health.add(
            daily_page(metric, measured_day(metric, keys=forged)), evidence_ids=(forged, ())
        )
        with pytest.raises(sdk.HealthReadError, match="^unsupported_contract$"):
            await host.metric("measure", bounds)
    finally:
        await host.stop()


async def test_synthetic_host_applies_daily_metrics_to_windows_and_cells(tmp_path):
    project = new_project("example.daily", tmp_path / "fixture")
    manifest = project / "healthos-plugin.toml"
    manifest.write_text(
        manifest.read_text().replace('["routes", "frontend"]', '["sources", "frontend"]')
    )
    updated(
        project,
        """
from app.core.plugin_sdk import DailyRead, DailyValue

async def daily(call, window):
    assert "steps" in window.metrics
    return [DailyRead({window.start.date(): {
        "steps": DailyValue(0, "example.daily", "PLUGIN:example.daily"),
        "resting_bpm": DailyValue(17, "example.daily", "PLUGIN:example.daily"),
        "hrv_ms": DailyValue(0.03125, "example.daily", "PLUGIN:example.daily", definition="RMSSD"),
    }})]

def setup(ctx):
    ctx.readers.add("fixture", source_code=ctx.plugin_id, label={"tr": "Örnek", "en": "Sample"},
                    daily=daily, daily_metrics=("steps", "hrv_ms"))
""",
    )
    host = PluginHost(tmp_path / "host")
    await host.load(project)
    try:
        start = datetime(2040, 2, 3, tzinfo=UTC)
        window = ReadWindow(start, start + timedelta(days=1), metrics=("resting_bpm",))
        assert await host.read_daily(window) == []
        [observed] = await host.read_daily(replace(window, metrics=("steps", "resting_bpm")))
        cells = observed.days[start.date()]
        assert set(cells) == {"steps", "hrv_ms"} and cells["steps"].value == 0
        assert cells["hrv_ms"].definition == "RMSSD"
    finally:
        await host.stop()


@pytest.mark.parametrize(
    "metric,definition,valid",
    [
        ("hrv_ms", "RMSSD", True),
        ("hrv_ms", "SDNN", True),
        ("spo2", "daily_average", True),
        ("spo2", "mean_distinct_timestamps", True),
        ("hrv_ms", None, True),
        ("spo2", None, True),
        ("hrv_ms", "daily_average", False),
        ("spo2", "RMSSD", False),
        ("steps", "daily_step_total", False),
        ("resting_bpm", "resting_heart_rate", False),
        ("sleep_seconds", "SDNN", False),
        ("hrv_ms", "rmssd", False),
        ("hrv_ms", True, False),
    ],
)
def test_daily_value_definition_is_measure_specific_on_the_worker_wire(metric, definition, valid):
    from app.core.plugin_sdk import DailyRead, DailyValue
    from app.core.plugin_sdk_values import daily_in, daily_out
    from app.core.plugin_wire_values import WireError

    day = datetime(2040, 2, 3, tzinfo=UTC).date()
    cell = DailyValue(0.03125, "example.daily", "PLUGIN:example.daily", definition=definition)
    reading = DailyRead({day: {metric: cell}})
    if valid:
        encoded = daily_out(reading)
        fields = encoded["days"][day.isoformat()][metric]
        assert ("definition" in fields) == (definition is not None)
        assert daily_in(encoded) == reading
    else:
        with pytest.raises(WireError):
            daily_out(reading)
        encoded = daily_out(DailyRead({day: {metric: replace(cell, definition=None)}}))
        encoded["days"][day.isoformat()][metric]["definition"] = definition
        with pytest.raises(WireError):
            daily_in(encoded)
