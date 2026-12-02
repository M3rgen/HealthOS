"""Deliver definition-aware reader winners through the host, wire and metric receipts."""

from dataclasses import replace
from datetime import timedelta
from struct import pack

import pytest
from test_active_reader_integration import DAY, START
from test_active_reader_integration import reads as reads
from test_active_reader_integration import unhurried_read_budget as unhurried_read_budget
from test_plugin_metric_wire import resolve
from test_plugin_registry import LABEL, builder

from app.core import plugin_sdk as sdk
from app.core.plugin_health_contract import (
    Invocation,
    ReaderOrigin,
    ReceiptLedger,
    decode_health,
    encode_health,
)
from app.core.plugin_metric_contract import MetricHistoryError
from app.plugin_health_context import BoundHealth, HostHealthReads, ReadAccess

OWNER = "example.dailycells"
PUBLISHER = "example.calculator"
DIGEST = "ab" * 32
WINDOW = sdk.CivilWindow(
    (DAY - timedelta(days=1)).isoformat(), (DAY + timedelta(days=1)).isoformat(), "UTC"
)
VALUE = 0.2138671875
# The daily and coverage reads below share one reader budget; check results, not load.
pytestmark = pytest.mark.usefixtures("unhurried_read_budget")


@pytest.mark.parametrize(
    "metric,definitions",
    [
        ("hrv_ms", ("RMSSD", "SDNN")),
        ("spo2", ("daily_average", "mean_distinct_timestamps")),
    ],
)
@pytest.mark.parametrize("mode", ["defined", "missing", "mixed"])
async def test_reader_definitions_through_daily_coverage_and_publication(
    reads, sessions, metric, definitions, mode
):
    registry, _, app = reads
    source = f"PLUGIN:{OWNER}"

    def daily_for(day, definition, value):
        async def daily(_call, window):
            assert window.metrics == (metric,)
            return [
                sdk.DailyRead(
                    {day: {metric: sdk.DailyValue(value, OWNER, source, definition=definition)}}
                )
            ]

        return daily

    first, second = definitions
    second = first if mode == "defined" else None if mode == "missing" else second
    pending = builder(["sources"], plugin_id=OWNER)
    for name, day, definition, value in (
        ("older", DAY - timedelta(days=1), first, VALUE * 2),
        ("newer", DAY, second, VALUE),
        ("loser", DAY, None, VALUE * 3),
    ):
        pending.context.readers.add(
            name,
            daily=daily_for(day, definition, value),
            source_code=OWNER,
            label=LABEL,
            daily_metrics=(metric,),
        )
    registry.publish(replace(pending.seal(), archive_sha256=DIGEST))
    ledger = ReceiptLedger(
        Invocation(
            PUBLISHER,
            1,
            "observations",
            "metric",
            (START - timedelta(days=1), START + timedelta(days=1)),
        )
    )
    port = BoundHealth(
        HostHealthReads(sessions, app.state.settings, app.state.plugin_readers.snapshot).bind(),
        ReadAccess(lambda: True, True, True),
        ledger,
        None,
    )

    if mode == "missing":
        for operation in (port.daily, port.coverage):
            with pytest.raises(sdk.HealthReadError, match="^reader_scope_unsupported$"):
                await operation(metric, window=WINDOW)
            assert not ledger._refs
        return

    page = await port.daily(metric, window=WINDOW)
    assert decode_health(encode_health(page)) == page
    older, newer = page.rows
    assert [row.definition for row in page.rows] == [first, second]
    assert pack("!d", newer.value) == pack("!d", VALUE)
    assert older.selected.origin == ReaderOrigin("plugin_reader", OWNER, "older", DIGEST)
    assert newer.selected.origin == ReaderOrigin("plugin_reader", OWNER, "newer", DIGEST)

    coverage = await port.coverage(metric, window=WINDOW)
    assert decode_health(encode_health(coverage)) == coverage
    assert {group.selected for group in coverage.selections} == {older.selected, newer.selected}
    assert all(group.days == 1 for group in coverage.selections)
    assert set(coverage.evidence.ids) == {older.evidence.ids[0], newer.evidence.ids[0]}

    for receipt in (page.ref, coverage.ref):
        if mode == "mixed":
            with pytest.raises(MetricHistoryError, match="^mixed_definition$"):
                resolve(ledger, (receipt,))
            result = resolve(ledger, (receipt,), value=None, missing_reason="mixed_definition")
        else:
            result = resolve(ledger, (receipt,), value=VALUE)
        assert result.evidence == coverage.evidence
        assert {member.selected for member in result.inputs.members} == {
            older.selected,
            newer.selected,
        }
