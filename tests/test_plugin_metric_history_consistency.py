"""Persisted history must agree with the evidence available at each detail level."""

import json
from dataclasses import replace

import pytest
from support.metric_runtime import KEY, METRIC, OWNER
from test_metric_history_cli import cli, core_only  # noqa: F401
from test_plugin_health_reader_evidence import reader_day, reader_publication
from test_plugin_health_wire import (
    CUTOFF,
    REF,
    as_coverage,
    daily_page,
    evidence_id,
    ledger,
    measured_day,
    page,
)
from test_plugin_metric_history_witnesses import coverage_for
from test_plugin_metric_wire import _history, identity, resolve

from app.core.plugin_evidence_codec import encode_json, wire_data
from app.core.plugin_health_contract import (
    ReceiptLedger,
    Selection,
    Sleep,
    evidence_for,
    parse_instant,
    session_id,
)
from app.core.plugin_metric_contract import HistoryPage, MetricHistoryError, decode_history
from app.services.interpretation.metric_publication import MetricRelease, Publication
from app.services.operations.metric_history_store import HistoryOwner, MetricHistoryStore


def coverage_publication(coverage, rows):
    book = ReceiptLedger(replace(ledger().invocation, owner=OWNER))
    issued = book.issue(coverage, rows=rows)
    metric = replace(identity(book), owner_key=KEY, local_id=METRIC)
    release = MetricRelease(
        HistoryOwner(OWNER, KEY),
        "installed",
        metric.plugin_version,
        metric.release_kind,
        metric.release_digest,
        1,
    )
    publication = Publication(release, metric, parse_instant(CUTOFF), book)
    return publication.prepared(resolve(book, (issued.ref,)))


def sleep_row(day, provider, value):
    row = Sleep(
        "",
        f"{day}T01:17:00.000000Z",
        f"{day}T02:19:00.000000Z",
        day,
        Selection(provider, provider),
        value,
        "s",
        "estimated_asleep_duration",
        f"{provider.lower()}/sleep/normalized/1",
        (),
        "unavailable" if value is None else None,
        evidence_for((evidence_id(512 + int(value is None), provider.lower()),)),
        REF,
    )
    return replace(row, session_id=session_id(row))


def sleep_coverage(*rows):
    ordered = tuple(
        sorted(rows, key=lambda row: (row.wake_date, row.end, row.start, row.session_id))
    )
    return coverage_publication(as_coverage(page(metric="sleep_sessions", rows=ordered)), ordered)


@pytest.mark.parametrize("format_", ["json", "ndjson"])
@pytest.mark.parametrize("detail", ["full", "summary"])
@pytest.mark.usefixtures("core_only")
async def test_cli_reads_legacy_coverage_with_an_unmeasured_sleep(sessions, detail, format_):
    measured = sleep_row("2042-01-06", "DEMO", 103.125)
    missing = sleep_row("2042-01-07", "GARMIN", None)
    await MetricHistoryStore(sessions).append(sleep_coverage(measured, missing))

    output = await cli("--format", format_, "--detail", detail)
    assert (output.exit_code, output.stderr) == (0, "")
    raw = json.loads(output.stdout)
    item = raw["items"][0] if format_ == "json" else raw
    [read] = item["selection"]
    assert {group["selected"]["provider"] for group in read["groups"]} == {"DEMO", "GARMIN"}
    [selection] = read["selections"]
    assert (selection["selected"]["provider"], selection["days"]) == ("DEMO", 1)
    assert sorted(member["value"] is None for member in item["inputs"]["members"]) == (
        [False, True] if detail == "full" else []
    )


@pytest.mark.parametrize("detail", ["full", "summary"])
@pytest.mark.usefixtures("core_only")
async def test_sleep_groups_can_share_one_measured_day(sessions, detail):
    first = sleep_row("2042-01-06", "DEMO", 103.125)
    second = sleep_row("2042-01-06", "GARMIN", 145.375)
    await MetricHistoryStore(sessions).append(sleep_coverage(first, second))
    output = await cli("--detail", detail)
    assert (output.exit_code, output.stderr) == (0, "")
    [item] = decode_history(output.stdout, detail=detail).items
    [read] = item.selection
    assert read.coverage.closed_with_value == 1
    assert [group.days for group in read.selections] == [1, 1]


@pytest.mark.parametrize("format_", ["json", "ndjson"])
@pytest.mark.parametrize(
    "case",
    ["origin", "digest", "count", "missing_core", "measured_days", "window_days", "duplicate"],
)
@pytest.mark.usefixtures("core_only")
async def test_cli_rejects_inconsistent_history(sessions, format_, case):
    if case == "missing_core":
        reader = reader_day("steps")
        core = measured_day("steps", "2042-01-07")
        item = coverage_publication(coverage_for(reader, core), (reader, core))
        item = replace(item, evidence=wire_data(reader.evidence))
    else:
        item = reader_publication()
        read = next(read for read in item.selection if read["query"] == "coverage")
        [selection] = read["selections"]
        group = next(group for group in read["groups"] if group["selected"] is not None)
        if case == "origin":
            for entry in (group, selection):
                entry["selected"]["origin"]["reader_id"] = "different-fictional-cell"
        elif case == "digest":
            group["digest"] = "3a" * 32
        elif case == "count":
            group["count"] += 1
        elif case in ("measured_days", "window_days"):
            selection["days"] = 2 if case == "measured_days" else 3
        else:
            read["selections"].append(selection)
    await MetricHistoryStore(sessions).append(item)

    details = ("full",) if case in ("origin", "digest", "count") else ("full", "summary")
    for detail in details:
        output = await cli("--format", format_, "--detail", detail)
        assert (output.exit_code, output.stdout, output.stderr.strip()) == (
            1,
            "",
            "invalid_metric_result",
        )


def test_full_history_resolves_each_read_against_its_own_members():
    book = ledger()
    row = measured_day("steps")
    first = book.issue(daily_page("steps", row))
    second = book.issue(
        daily_page(
            "steps",
            replace(row, value=6.625),
        )
    )
    resolved = resolve(book, (first.ref, second.ref))
    item = _history(book, resolved)
    history = HistoryPage(1, (item,), None)
    assert decode_history(encode_json(history)) == history

    first_read, second_read = item.selection
    forged = replace(item, selection=(first_read, replace(second_read, groups=first_read.groups)))
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        decode_history(encode_json(replace(history, items=(forged,))))
