import tomllib
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import httpx
from opentelemetry import metrics, trace

from app.main import create_app


async def test_telemetry_stays_disabled_with_export_environment(monkeypatch):
    monkeypatch.setenv("FASTAPI_OTEL_AUTO_CONFIGURE", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://collector.example")

    application = create_app()
    try:
        flags = ("tracing", "metrics", "logs", "operation_spans", "auto_configure")
        assert {key: application._telemetry[key] for key in flags} == dict.fromkeys(flags, False)
    finally:
        await application.state.runtime.shutdown()


async def test_http_request_does_not_start_spans_or_record_metrics(monkeypatch):
    tracer = Mock(spec=trace.Tracer)
    tracer.start_span.return_value = trace.INVALID_SPAN
    tracer.start_as_current_span.return_value = nullcontext(trace.INVALID_SPAN)
    tracer_provider = Mock(spec=trace.TracerProvider)
    tracer_provider.get_tracer.return_value = tracer

    meter = Mock(spec=metrics.Meter)
    meter_provider = Mock(spec=metrics.MeterProvider)
    meter_provider.get_meter.return_value = meter
    duration = meter.create_histogram.return_value
    active = meter.create_up_down_counter.return_value

    # Swap the global lookups for this test without using the API's write-once setters.
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: tracer_provider)
    monkeypatch.setattr(metrics, "get_meter_provider", lambda: meter_provider)

    application = create_app()
    try:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            response = await client.get("/health/live", params={"probe": "synthetic"})
    finally:
        await application.state.runtime.shutdown()

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert {
        "request spans": tracer.start_span.call_count,
        "operation spans": tracer.start_as_current_span.call_count,
        "duration measurements": duration.record.call_count,
        "active request measurements": active.add.call_count,
    } == {
        "request spans": 0,
        "operation spans": 0,
        "duration measurements": 0,
        "active request measurements": 0,
    }


def test_lock_has_no_opentelemetry_sdk_or_exporters():
    lock_path = Path(__file__).resolve().parents[1] / "uv.lock"
    with lock_path.open("rb") as lock_file:
        packages = {package["name"] for package in tomllib.load(lock_file)["package"]}

    assert not {
        name
        for name in packages
        if name == "opentelemetry-sdk" or name.startswith("opentelemetry-exporter-")
    }
