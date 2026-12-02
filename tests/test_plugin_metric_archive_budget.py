"""Daily archive inputs consume their encoded bytes within the shared metric budget."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.plugin_evidence_codec import encode_json
from app.core.plugin_sdk_protocol import Op, result_out
from app.core.plugin_types import DEFAULT_BUDGETS, DailyRead, DailyValue, ReadWindow
from app.services.interpretation.plugin_metrics import MetricArchive, PluginMetricError


@pytest.mark.parametrize(
    "metric,definition,expected_bytes", [("steps", None, 153), ("hrv_ms", "RMSSD", 175)]
)
async def test_daily_archive_charges_only_the_fields_on_the_wire(
    metric, definition, expected_bytes
):
    day = date(2042, 1, 6)
    cell = DailyValue(17.25, "fixture.worker", "PLUGIN:fixture.worker")
    if definition is not None:
        cell = replace(cell, definition=definition)
    rows = [DailyRead({day: {metric: cell}})]
    source = SimpleNamespace(daily=AsyncMock(return_value=rows))
    start = datetime(2042, 1, 6, tzinfo=UTC)
    window = ReadWindow(start, start + timedelta(days=1))
    assert len(encode_json(result_out(Op.ARCHIVE_DAILY, rows, {}))) == expected_bytes

    archive = MetricArchive(
        source, window, replace(DEFAULT_BUDGETS, metric_input_bytes=expected_bytes + 1)
    )
    archive.charge_bytes(1, 1)
    assert await archive.daily(metric, window=window) == rows
    assert (archive.bytes, archive.records) == (expected_bytes + 1, 2)

    tight = MetricArchive(
        source, window, replace(DEFAULT_BUDGETS, metric_input_bytes=expected_bytes - 1)
    )
    with pytest.raises(PluginMetricError, match="^metric_input_budget$"):
        await tight.daily(metric, window=window)
    assert (tight.exhausted, tight.bytes, tight.records) == (True, 0, 0)
