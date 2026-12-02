"""Coverage and stored history agree with their selected measurement witnesses."""

from dataclasses import replace

import pytest
from test_metric_history_cli import cli, core_only  # noqa: F401
from test_plugin_health_reader_evidence import reader_day, reader_publication
from test_plugin_health_wire import as_coverage, daily_page, ledger, measured_day
from test_plugin_metric_wire import _history, resolve

from app.core.plugin_evidence_codec import MAX_EVIDENCE_IDS, encode_json, evidence_for, wire_data
from app.core.plugin_health_contract import HealthReadError, decode_health, encode_health
from app.core.plugin_metric_contract import HistoryPage, MetricHistoryError, decode_history
from app.services.operations.metric_history_store import MetricHistoryStore


def coverage_for(*rows):
    daily = daily_page("steps", rows[0])
    days = len(rows)
    daily = replace(
        daily,
        window=replace(daily.window, until=f"2042-01-{6 + days:02}"),
        rows=rows,
        coverage=replace(
            daily.coverage,
            requested_days=days,
            closed_days=days,
            closed_with_value=days,
            missing_days=(),
        ),
    )
    return as_coverage(daily)


@pytest.mark.parametrize("boundary", ["encode", "decode"])
def test_mixed_coverage_rejects_missing_core_witness(boundary):
    reader = reader_day("steps")
    core = measured_day("steps", "2042-01-07")
    coverage = coverage_for(reader, core)
    assert decode_health(encode_health(coverage)) == coverage

    wrong = replace(coverage, evidence=reader.evidence)
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        if boundary == "encode":
            encode_health(wrong)
        else:
            decode_health(encode_json(wrong))


def test_mixed_coverage_accepts_shared_core_witness():
    reader = reader_day("steps")
    core = measured_day("steps", "2042-01-07")
    coverage = coverage_for(reader, core, replace(core, date="2042-01-08"))
    assert coverage.evidence.count == 2
    assert any(group.days == 2 for group in coverage.selections)
    assert decode_health(encode_health(coverage)) == coverage


@pytest.fixture
def publication(monkeypatch):
    # Apple SpO2 uses the same valid definition on both sides of an origin loss.
    monkeypatch.setattr(
        "test_plugin_health_reader_evidence.reader_day",
        lambda: reader_day(definition="mean_distinct_timestamps"),
    )
    return reader_publication()


def core_keys(count):
    return tuple(f"raw.apple.{700 + i}." + "d" * 64 for i in range(count))


@pytest.mark.parametrize("format_", ["json", "ndjson"])
@pytest.mark.parametrize("detail", ["full", "summary"])
@pytest.mark.parametrize(
    "defect", ["missing_origin", "different_origin", "extra_core", "clipped_core"]
)
@pytest.mark.usefixtures("core_only")
async def test_cli_rejects_contradictory_stored_history(
    sessions, publication, detail, format_, defect
):
    if defect in ("missing_origin", "different_origin"):
        coverage = next(read for read in publication.selection if read["query"] == "coverage")
        [group] = coverage["selections"]
        if defect == "missing_origin":
            del group["selected"]["origin"]
        else:
            group["selected"]["origin"]["reader_id"] = "other-cell"
    else:
        extra = core_keys(MAX_EVIDENCE_IDS if defect == "clipped_core" else 1)
        evidence = evidence_for((*publication.evidence["ids"], *extra))
        publication = replace(publication, evidence=wire_data(evidence))
    await MetricHistoryStore(sessions).append(publication)

    result = await cli("--format", format_, "--detail", detail)
    assert (result.exit_code, result.stdout, result.stderr.strip()) == (
        1,
        "",
        "invalid_metric_result",
    )


def test_full_history_rejects_a_different_reader_witness_from_the_members():
    reader = reader_day("steps")
    core = measured_day("steps", "2042-01-07")
    book = ledger()
    issued = book.issue(coverage_for(reader, core), rows=(reader, core))
    item = _history(book, resolve(book, (issued.ref,)))
    wrong = replace(item, evidence=evidence_for(("reader." + "9" * 64, *core.evidence.ids)))
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        decode_history(encode_json(HistoryPage(1, (wrong,), None)))


@pytest.mark.parametrize("detail", ["full", "summary"])
@pytest.mark.parametrize("count", [MAX_EVIDENCE_IDS, MAX_EVIDENCE_IDS + 1])
def test_history_accepts_a_reader_witness_beyond_the_sample(detail, count):
    reader = reader_day("steps")
    keys = core_keys(count)
    core = measured_day("steps", "2042-01-07", keys=keys)
    coverage = replace(
        coverage_for(reader, core), evidence=evidence_for((*reader.evidence.ids, *keys))
    )
    book = ledger()
    issued = book.issue(coverage, rows=(reader, core), evidence_ids=(reader.evidence.ids, keys))
    item = _history(book, resolve(book, (issued.ref,)))
    assert not item.evidence.complete and reader.evidence.ids[0] not in item.evidence.ids
    if detail == "summary":
        item = replace(item, inputs=replace(item.inputs, members=(), complete=False))
    history = HistoryPage(1, (item,), None)
    assert decode_history(encode_json(history), detail=detail) == history
