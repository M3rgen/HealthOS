import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_plugin_registry import builder

from app.core.plugin_types import DEFAULT_BUDGETS, ReadWindow
from app.services.interpretation.metric_publication import MetricRelease
from app.services.interpretation.plugin_metrics import PluginMetricError, PluginMetrics
from app.services.operations.metric_history_store import HistoryOwner
from app.services.operations.plugin_registry import PluginRegistry
from app.services.synchronization.plugin_runtime import PluginRuntime, PluginRuntimeError

NOW = datetime(2026, 1, 10, tzinfo=UTC)
WINDOW = ReadWindow(NOW - timedelta(days=1), NOW)
PLUGIN = "example.score"


class Source:
    async def query(self, kind, *, window, limit):
        return [{"record_id": "stable"}][:limit]


def service(callback, *, budgets=DEFAULT_BUDGETS):
    registry = PluginRegistry()
    build = builder(["metrics"], plugin_id=PLUGIN)
    build.context.metrics.add("daily", callback, unit="score", method_version="score/1")
    registry.publish(build.seal())
    observations = []

    async def save(observation):
        observations.append(observation)

    service = PluginMetrics(
        PluginRuntime(registry.snapshot, budgets=budgets),
        lambda _: Source(),
        lambda _, bound: bound.archive,
        save,
        lambda owner: MetricRelease(
            HistoryOwner(owner, "a" * 64), "installed", "0.1.0", "archive", "b" * 64, 1
        ),
    )
    service.default_window = lambda: WINDOW
    return service, observations


async def test_refresh_preserves_source_definition_evidence_and_unknown_state():
    async def compute(archive, window):
        [row] = await archive.query("steps", window=window)
        return {
            "value": None,
            "missing_reason": "incomplete",
            "uncertainty": "partial",
            "unit": "score",
            "method_version": "score/1",
            "evidence": [row["record_id"]],
        }

    metrics, saved = service(compute)
    assert await metrics.bind(PLUGIN).refresh("daily") is None
    [first] = saved
    assert first.provenance == "declared" and first.method_version == "score/1"
    assert first.value is None and first.missing_reason == "plugin_reported_missing"
    assert first.uncertainty == "plugin_reported_uncertainty" and first.evidence["count"] == 1
    result = await metrics.refresh(PLUGIN, "daily", WINDOW)
    assert (result.plugin_id, result.local_id, result.window) == (PLUGIN, "daily", WINDOW)
    assert result.release_version and result.result.method_version == "score/1"
    assert result.result.value is None and result.result.missing_reason == "incomplete"
    assert result.result.evidence == ("stable",) and result.result.uncertainty == "partial"


@pytest.mark.parametrize(
    ("value", "reason", "evidence", "valid"),
    [
        (0, None, [], False),
        (0, None, [""], False),
        (0, None, ["synthetic-record-1"], True),
        (None, "incomplete", [], True),
    ],
    ids=["empty-evidence", "empty-reference", "one-reference", "missing-value"],
)
async def test_refresh_requires_evidence_for_numeric_values(value, reason, evidence, valid):
    async def compute(archive, window):
        return {
            "value": value,
            "missing_reason": reason,
            "unit": "score",
            "method_version": "score/1",
            "evidence": evidence,
        }

    metrics, saved = service(compute)
    if not valid:
        with pytest.raises(PluginMetricError, match="^invalid_metric_result$"):
            await metrics.refresh(PLUGIN, "daily", WINDOW)
        assert saved == []
        return

    observation = await metrics.refresh(PLUGIN, "daily", WINDOW)
    [stored] = saved
    assert (stored.plugin_id, stored.local_id, stored.plugin_version) == (
        observation.plugin_id,
        observation.local_id,
        observation.release_version,
    )
    assert stored.value == value and stored.evidence["count"] == len(evidence)
    assert observation.result.value == value
    assert observation.result.missing_reason == reason
    assert observation.result.evidence == tuple(evidence)


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("version", "invalid_metric_result"),
        ("output", "metric_output_budget"),
        ("input", "metric_input_budget"),
        ("records", "metric_input_budget"),
        ("window", "metric_window"),
        ("wider", "metric_window"),
    ],
)
async def test_budgets_and_method_provenance_precede_save(case, error):
    async def compute(archive, window):
        if case in {"records", "input"}:
            await archive.query("steps", window=window)
            await archive.query("steps", window=window)
        if case == "wider":
            await archive.query(
                "steps", window=ReadWindow(window.start - timedelta(hours=1), window.stop)
            )
        return {
            "unit": "score",
            "method_version": "other" if case == "version" else "score/1",
            "value": 1,
            "evidence": ["x" * 300 if case == "output" else "x"],
        }

    budgets = replace(
        DEFAULT_BUDGETS,
        metric_records=1,
        metric_input_bytes=5 if case == "input" else 500,
        json_output_bytes=128,
    )
    metrics, saved = service(compute, budgets=budgets)
    span = ReadWindow(NOW - timedelta(days=91), NOW) if case == "window" else WINDOW
    with pytest.raises(PluginMetricError, match=error):
        await metrics.refresh(PLUGIN, "daily", span)
    assert not saved


@pytest.mark.parametrize("deadline", [False, True])
async def test_catching_a_budget_failure_cannot_publish_a_metric(deadline):
    async def compute(archive, window):
        try:
            if deadline:
                await asyncio.Future()
            else:
                await archive.query("steps", window=window)
        except (PluginMetricError, asyncio.CancelledError):
            return {
                "value": 0,
                "unit": "score",
                "method_version": "score/1",
                "evidence": ["synthetic-record-1"],
            }

    metrics, saved = service(compute, budgets=replace(DEFAULT_BUDGETS, metric_input_bytes=1))
    metrics.runtime.budgets = replace(DEFAULT_BUDGETS, callback_seconds=0.03)
    with pytest.raises((PluginMetricError, PluginRuntimeError, asyncio.CancelledError)):
        await metrics.refresh(PLUGIN, "daily", WINDOW)
    assert saved == []
