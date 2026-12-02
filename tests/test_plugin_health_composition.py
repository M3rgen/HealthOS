"""Production binding exposes combined reads only at the intended callback boundaries."""

from dataclasses import asdict
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import time_machine
from sqlalchemy import text
from support.metric_runtime import (
    ALT_WINDOW,
    METRIC,
    OWNER,
    REFERENCE,
    WINDOW,
    compute,
    history,
    legacy,
    make_host,
    record,
    record_measurement,
    refresh,
    register,
)
from support.plugin_lifecycle_worker import with_test_dispatch
from test_plugin_dispatch import application, client

from app.api.plugin_dispatch import PluginExtensions
from app.core import plugin_health_contract as health
from app.core.plugin_evidence_codec import canonical_digest, evidence_for, number_atom
from app.core.plugin_metric_contract import MetricHistoryError
from app.services.interpretation.plugin_metrics import PluginMetricError
from app.services.readers import health_evidence

LABEL = {"tr": "Ölçüm", "en": "Measurement"}


def http(host):
    return client(
        application(
            PluginExtensions(
                runtime=host.runtime, context=host.contexts.route, readonly_db=host.readonly_db
            )
        )
    )


@pytest.mark.parametrize("declaration", ["none", "read", "write"])
async def test_declaration_and_scope_in_real_metric_job_and_private_routes(
    sessions, tmp_path, declaration
):
    host = make_host(sessions, tmp_path)
    await record_measurement(sessions)
    seen = []

    async def observe(call, window):
        for method, args in (
            (call.health.daily, ("resting_bpm",)),
            (call.health.sleep_sessions, ()),
            (call.health.coverage, ("resting_bpm",)),
        ):
            if declaration == "none":
                with pytest.raises(health.HealthReadError, match="^health_declaration_required$"):
                    await method(*args, window=window)
            else:
                result = await method(*args, window=window)
                assert result.window == window and result.contract_version == 1
        if declaration == "none":
            with pytest.raises(MetricHistoryError, match="^health_declaration_required$"):
                await call.metrics.history(METRIC)
        else:
            assert (await call.metrics.history(METRIC)).format_version == 1

    async def metric(call, window):
        await observe(call, WINDOW)
        seen.append("metric")
        return legacy(0)

    async def job(call):
        await observe(call, ALT_WINDOW)
        seen.append("job")
        assert await call.metrics.refresh(METRIC, window=WINDOW) is None

    async def get(call):
        assert not hasattr(call.metrics, "refresh")
        assert not hasattr(call.archive, "append_records")
        await observe(call, ALT_WINDOW)
        seen.append("get")
        return {"observed": True}

    async def post(call):
        await observe(call, ALT_WINDOW)
        seen.append("post")
        assert await call.metrics.refresh(METRIC, window=WINDOW) is None
        return {"observed": True}

    def configure(ctx):
        ctx.jobs.add("scheduled", job, interval_seconds=120)
        ctx.routes.add("GET", "/observe", get)
        ctx.routes.add("POST", "/observe", post)

    published = register(
        host, metric, declaration=declaration, configure=configure, extensions=("jobs", "routes")
    )
    await host.jobs.run(OWNER, "scheduled", published)
    async with http(host) as api:
        assert (await api.get(f"/api/plugins/{OWNER}/observe")).json() == {"observed": True}
        assert (await api.post(f"/api/plugins/{OWNER}/observe")).json() == {"observed": True}
    assert seen == ["job", "metric", "get", "post", "metric"]


@pytest.mark.parametrize("source", ["job", "route", "prior_metric"])
async def test_receipts_cannot_move_between_invocations(sessions, tmp_path, source):
    host = make_host(sessions, tmp_path)
    await record_measurement(sessions)
    receipts = []

    async def observe(call):
        page = await call.health.daily("resting_bpm", window=WINDOW)
        receipts.append(page.rows[0].ref)
        return {"observed": True}

    async def metric(call, _window):
        if not receipts:
            await observe(call)
            return legacy(0)
        return call.metrics.result(value=REFERENCE, inputs=(receipts[0],), parameters={})

    def configure(ctx):
        ctx.jobs.add("observe", observe, interval_seconds=120)
        ctx.routes.add("GET", "/observe", observe)

    published = register(host, metric, configure=configure, extensions=("jobs", "routes"))
    if source == "job":
        await host.jobs.run(OWNER, "observe", published)
    elif source == "route":
        async with http(host) as api:
            assert (await api.get(f"/api/plugins/{OWNER}/observe")).status_code == 200
    else:
        await refresh(host)
    with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
        await refresh(host)
    assert len((await history(host)).items) == int(source == "prior_metric")


async def test_closed_context_and_default_rolling_window(sessions, tmp_path):
    host = make_host(sessions, tmp_path)
    captured = []

    async def metric(call, window):
        captured.append((call, window))
        with pytest.raises(health.HealthReadError, match="^window_outside_metric$"):
            await call.health.daily("resting_bpm", window=WINDOW)
        return legacy(0)

    register(host, metric)
    async with host.runtime.admit(OWNER):
        await host.contexts.job(OWNER).metrics.refresh(METRIC)
    [(call, window)] = captured
    assert (window.stop - window.start).total_seconds() == 86_400
    async with host.runtime.admit(OWNER):
        with pytest.raises(health.HealthReadError, match="^read_context_unavailable$"):
            await call.health.daily("resting_bpm", window=WINDOW)
        with pytest.raises(MetricHistoryError, match="^read_context_unavailable$"):
            await call.metrics.history(METRIC)


@pytest.mark.parametrize("slot", ["heart_rate", "daily", "declared_steps", "own_daily"])
async def test_health_read_evaluates_only_required_daily_readers(sessions, tmp_path, slot):
    host = make_host(sessions, tmp_path)
    await record_measurement(sessions)
    foreign = "example.reader-fixture"
    reader = AsyncMock(return_value=[])
    options = {"heart_rate": reader} if slot == "heart_rate" else {"daily": reader}
    if slot == "declared_steps":
        options["daily_metrics"] = ("steps",)

    def configure(ctx):
        owner = OWNER if slot == "own_daily" else foreign
        ctx.readers.add("fixture", source_code=owner, label=LABEL, **options)

    if slot == "own_daily":
        register(host, compute, configure=configure, extensions=("sources",))
        with pytest.raises(health.HealthReadError, match="^recursive_call$"):
            await refresh(host)
        assert not (await history(host)).items
    else:
        pending = host.contexts.builder(record(["sources"], owner=foreign), {})
        configure(pending.context)
        host.registry.publish(with_test_dispatch(pending.seal()))
        register(host, compute)
        await refresh(host)
        [item] = (await history(host)).items
        assert item.value == REFERENCE and item.evidence.count == 1
    assert reader.await_count == int(slot == "daily")


@pytest.mark.parametrize(
    ("target", "code"),
    [
        ("rows", "metric_input_budget"),
        ("encoded", "metric_output_budget"),
        ("calls", "metric_input_budget"),
    ],
)
async def test_caught_read_budget_errors_still_prevent_publication(
    sessions, tmp_path, monkeypatch, target, code
):
    from dataclasses import replace

    host = make_host(sessions, tmp_path)
    if target == "rows":
        host.contexts.metrics.budgets = replace(host.runtime.budgets, metric_records=1)
    elif target == "encoded":
        monkeypatch.setattr(health, "HEALTH_RESPONSE_BYTES", 64)
    else:
        monkeypatch.setattr(health, "MAX_READS", 1)

    async def metric(call, _window):
        with pytest.raises(health.HealthReadError, match=f"^{code}$"):
            for _ in range(2):
                await call.health.daily("resting_bpm", window=WINDOW)
        return legacy(0)

    register(host, metric)
    with pytest.raises(PluginMetricError, match=f"^{code}$"):
        await refresh(host)
    assert not (await history(host)).items


async def test_window_metric_version_and_read_only_transaction(sessions, tmp_path, monkeypatch):
    from app.services.dashboard_views import host_health_read

    host = make_host(sessions, tmp_path)
    bound = host_health_read.read_host_health
    sqlite = sessions.kw["bind"].dialect.name == "sqlite"
    read_mode = text("PRAGMA query_only" if sqlite else "SHOW transaction_read_only")

    async def test_transaction(session, request, **kwargs):
        assert await session.scalar(read_mode) == (1 if sqlite else "on")
        return await bound(session, request, **kwargs)

    monkeypatch.setattr(host_health_read, "read_host_health", test_transaction)
    register(host, compute)
    async with host.runtime.admit(OWNER):
        call = host.contexts.job(OWNER)
        for metric, window, version, code in (
            ("oxygen_saturation", WINDOW, 1, "unsupported_metric"),
            ("hrv_ms", WINDOW, True, "unsupported_contract"),
            ("hrv_ms", health.CivilWindow("2004-03-01", "2004-04-02", "UTC"), 1, "invalid_window"),
        ):
            with pytest.raises(health.HealthReadError, match=f"^{code}$"):
                await call.health.daily(metric, window=window, contract_version=version)
        first = await call.health.daily("resting_bpm", window=WINDOW)
        second = await call.health.daily("resting_bpm", window=WINDOW)
    assert first.ref != second.ref and first.cutoff_at < second.cutoff_at
    async with sessions() as db:
        assert await db.scalar(read_mode) == (0 if sqlite else "off")


def test_projection_and_evidence_use_the_sdk_canonical_number_codec():
    identifier = UUID(int=723)
    inputs = [("integer", 33), ("fraction", 12.625), ("zero", -0.0)]
    observed = health_evidence.projection_id("demo", "resting", identifier, tuple(inputs))
    digest = canonical_digest(
        "projection",
        (
            "demo",
            "resting",
            str(identifier),
            [(key, number_atom(value)) for key, value in inputs],
            (),
        ),
    )
    assert observed == f"projection.demo.resting.{identifier}.{digest}"
    equivalent = tuple((key, float(value) if value else 0.0) for key, value in inputs)
    assert health_evidence.projection_id("demo", "resting", identifier, equivalent) == observed
    assert health_evidence.evidence_summary((observed, observed)) == asdict(
        evidence_for((observed,))
    )


@pytest.mark.parametrize(
    "surface",
    ["umay-read", "umay-write", "receiver", "import", "export", "sender", "source", "event"],
)
@time_machine.travel("2004-03-20T00:00:00Z", tick=False)
async def test_other_callback_factories_do_not_expose_health_or_history(
    sessions, tmp_path, surface
):
    from types import SimpleNamespace

    from app.core.plugin_http import OfflineTransport, PluginHttpClient
    from app.services.providers.plugin_ingress import IngressCall

    host = make_host(sessions, tmp_path)

    def configure(ctx):
        ctx.readers.add("reader", source_code=OWNER, label=LABEL, heart_rate=AsyncMock())

    async def inner(call, _window):
        with pytest.raises(health.HealthReadError, match="^read_context_unavailable$"):
            await call.health.daily("resting_bpm", window=WINDOW)
        with pytest.raises(MetricHistoryError, match="^read_context_unavailable$"):
            await call.metrics.history(METRIC)
        return legacy(37)

    published = register(host, inner, configure=configure, extensions=("sources",))
    if surface.startswith("umay-"):
        descriptor = SimpleNamespace(registration=SimpleNamespace(effect=surface.split("-")[1]))
        call = host.tools.context_factory(published, descriptor, "local")
    elif surface in ("receiver", "import"):
        ingress = host.webhooks.host if surface == "receiver" else host.imports.host
        call = ingress.make_call(
            IngressCall(OWNER, {}, b"", None, host.contexts.archive(OWNER), None)
        )
    elif surface == "source":
        [reader] = host.readers.snapshot().plugins.readers
        call = reader.call
    elif surface == "event":
        call = host.events.context(OWNER)
    else:
        http_client = PluginHttpClient((), transport=OfflineTransport())
        service = host.exports if surface == "export" else host.sending
        call = service.context_factory(OWNER, http_client)
    assert not hasattr(call, "health")
    assert not hasattr(getattr(call, "metrics", None), "history")
    if surface in ("umay-read", "source"):
        assert not hasattr(call, "metrics")
        return
    async with host.runtime.admit(OWNER):
        await call.metrics.refresh(METRIC)
    [saved] = (await history(host)).items
    assert (saved.provenance, saved.value) == ("declared", 37)


async def test_setup_start_and_stop_do_not_gain_health(sessions, tmp_path, monkeypatch):
    from test_plugin_development_runtime import OWNER as DEV_OWNER
    from test_plugin_development_runtime import local_app

    from app.cli.plugin_authoring import new_project

    project = new_project(DEV_OWNER, tmp_path / "checkout")
    backend = project / "plugin_example__starter" / "__init__.py"
    backend.write_text(
        backend.read_text()
        + """

original = setup

class Hooks:
    def __init__(self, ctx):
        self.ctx = ctx

    async def start(self):
        assert not hasattr(self.ctx, "health")
        assert not hasattr(self.ctx.metrics, "history")

    async def stop(self):
        assert not hasattr(self.ctx, "health")
        assert not hasattr(self.ctx.metrics, "history")

def setup(ctx):
    assert not hasattr(ctx, "health")
    assert not hasattr(ctx.metrics, "history")
    original(ctx)
    return Hooks(ctx)
"""
    )
    host = local_app(monkeypatch, sessions, tmp_path, project).state.runtime.plugins
    await host.boot()
    loaded = await host.active_plugin(DEV_OWNER)
    assert loaded is not None
    # The real loader installs these hooks. Make assertions visible even though shutdown
    # ordinarily contains errors in third-party stop hooks.
    assert await loaded.close() is None
    await host.shutdown()


async def test_successive_reads_observe_a_new_commit_in_one_callback(sessions, tmp_path):
    from support.metric_runtime import LATE

    host = make_host(sessions, tmp_path)
    await record_measurement(sessions)

    async def metric(call, _window):
        first = await call.health.daily("resting_bpm", window=WINDOW)
        await record_measurement(sessions, LATE)
        next_ = await call.health.daily("resting_bpm", window=WINDOW)
        assert first.rows[0].value == REFERENCE and next_.rows[0].value == LATE
        return call.metrics.result(value=LATE, inputs=(first.ref, next_.ref), parameters={})

    register(host, metric)
    await refresh(host)
    [published] = (await history(host)).items
    cutoffs = [read.cutoff_at for read in published.selection]
    assert len(cutoffs) == len(set(cutoffs)) == 2
    assert published.cutoff_us == health.instant_us(health.parse_instant(max(cutoffs)))


async def test_explicit_metric_window_rejects_future_dates(sessions, tmp_path):
    host = make_host(sessions, tmp_path)
    register(host, compute)
    async with host.runtime.admit(OWNER):
        call = host.contexts.job(OWNER)
        with pytest.raises(health.HealthReadError, match="^invalid_window$"):
            await call.metrics.refresh(
                METRIC, window=health.CivilWindow("2080-06-04", "2080-06-05", "UTC")
            )
    assert not (await history(host)).items
