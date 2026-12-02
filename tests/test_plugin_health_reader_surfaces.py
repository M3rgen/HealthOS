"""Compare a legacy worker's daily value across the HTTP and worker SDK surfaces."""

from dataclasses import replace
from datetime import timedelta
from struct import pack

import pytest
from support.metric_runtime import make_host
from support.plugin_dispatch_project import project
from test_active_reader_integration import reads as reads
from test_dashboard_worker_readers import (
    DASHBOARD,
    DAY,
    HISTORY,
    SOURCE,
    install_host_context,
    load,
)
from test_plugin_health_composition import http
from test_plugin_worker_registration import worker_fixture as worker_fixture

from app.core.plugin_sdk import CivilWindow
from plugin_testkit.healthos_plugin_testkit.worker import PluginWorker

CONSUMER = "fixture.number-check"
ROUTE = """
from struct import pack

from app.core.plugin_sdk import CivilWindow, HealthReadError

async def sample(call):
    window = CivilWindow(FIRST, UNTIL, "UTC")
    try:
        [row] = (await call.health.daily(METRIC, window=window)).rows
    except HealthReadError as error:
        return {"error": error.code}
    return {"bits": pack("!d", row.value).hex()}

def setup(ctx):
    ctx.routes.add("GET", "/sample", sample)
"""


async def load_consumer(host, worker, path, window, metric):
    path.mkdir()
    source = (
        ROUTE.replace("FIRST", repr(window.first))
        .replace("UNTIL", repr(window.until))
        .replace("METRIC", repr(metric))
    )
    await worker.load(project(path, source, plugin_id=CONSUMER))
    loaded = worker.loaded
    host.contexts.builder(replace(loaded.record, receiver_owner="e1" * 32), {})
    host.registry.publish(loaded.registrations)
    host.runtime.ready = None


@pytest.mark.parametrize("value", [-0.0, 19.25])
async def test_undeclared_reader_preserves_binary64_on_all_surfaces(
    reads, sessions, tmp_path, worker, value
):
    registry, client, app = reads
    install_host_context(app)
    await load(worker, tmp_path / "number-reader", SOURCE.replace("314159", repr(value)))
    registry.publish(worker.loaded.registrations)
    expected = pack("!d", value).hex()
    for endpoint, field in ((DASHBOARD, "steps"), (HISTORY, "value")):
        reply = await client.get(endpoint)
        assert reply.status_code == 200, reply.text
        row = next(row for row in reply.json()["days"] if row["date"] == str(DAY))
        assert pack("!d", row[field]).hex() == expected
        assert f'"{field}":{value!r}'.encode() in reply.content

    host = make_host(sessions, tmp_path)
    host.contexts.builder(worker.loaded.record, {})
    host.registry.publish(worker.loaded.registrations)
    peer = PluginWorker(tmp_path / "number-consumer")
    try:
        await load_consumer(
            host,
            peer,
            tmp_path / "consumer-project",
            CivilWindow(str(DAY), str(DAY + timedelta(days=1)), "UTC"),
            "steps",
        )
        async with http(host) as api:
            reply = await api.get(f"/api/plugins/{CONSUMER}/sample")
        assert reply.status_code == 200, reply.text
        assert reply.json() == {"bits": expected}
    finally:
        await peer.close()
