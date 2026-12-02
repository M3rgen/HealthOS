"""Keep the SDK caller alive when a nested real metric callback fails."""

from dataclasses import replace

from support.metric_runtime import METRIC, WINDOW, make_host
from support.plugin_dispatch_project import project
from test_plugin_health_composition import http
from test_plugin_worker_readers import OWNER
from test_plugin_worker_registration import worker_fixture as worker_fixture

SOURCE = f"""
from app.core.plugin_sdk import CivilWindow
from app.core.plugin_sdk_protocol import SdkError

async def refresh(call):
    window = CivilWindow({WINDOW.first!r}, {WINDOW.until!r}, "UTC")
    try:
        await call.metrics.refresh({METRIC!r}, window=window)
    except SdkError as error:
        return {{"error": str(error)}}
    return {{"unexpected": True}}

async def healthy(call):
    return {{"alive": True}}

async def compute(call, window):
    raise RuntimeError("fixture callback detail")

def setup(ctx):
    ctx.metrics.add({METRIC!r}, compute, unit="points", method_version="fixture/1")
    ctx.routes.add("POST", "/refresh", refresh)
    ctx.routes.add("GET", "/healthy", healthy)
"""


async def test_failed_nested_metric_returns_a_fixed_error_and_preserves_worker(
    sessions, tmp_path, worker
):
    host = make_host(sessions, tmp_path)
    await worker.load(project(tmp_path, SOURCE, extensions=("routes", "frontend", "metrics")))
    loaded = worker.loaded
    host.contexts.builder(replace(loaded.record, receiver_owner="b9" * 32), {})
    host.registry.publish(loaded.registrations)
    host.runtime.ready = None
    async with http(host) as api:
        failed = await api.post(f"/api/plugins/{OWNER}/refresh")
        assert failed.status_code == 200, failed.text
        assert failed.json() == {"error": "callback_failed"}
        assert (await api.get(f"/api/plugins/{OWNER}/healthy")).json() == {"alive": True}
    assert loaded.process.returncode is None and host.runtime.in_use == 0
