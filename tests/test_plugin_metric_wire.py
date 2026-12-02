"""Prepared metric envelopes, canonical identities and closed history wire shapes."""

import json
import math
from dataclasses import replace
from datetime import date, timedelta

import pytest
from test_plugin_health_wire import (
    CUTOFF,
    WINDOW,
    as_coverage,
    daily_page,
    evidence_id,
    ledger,
    measured_day,
    page,
)

from app.core.plugin_evidence_codec import canonical_digest, encode_json, window_key
from app.core.plugin_health_contract import (
    CivilWindow,
    CoverageRead,
    HealthReadError,
    Selection,
    coverage_groups,
    evidence_for,
    instant_us,
    member_digest,
)
from app.core.plugin_metric_contract import (
    HistoryItem,
    HistoryPage,
    MetricHistoryError,
    MetricIdentity,
    UnknownCoverage,
    declared_evidence,
    declared_input_digest,
    decode_history,
    decode_prepared,
    encode_history,
    encode_prepared,
    input_manifest,
    parse_history_cursor,
    prepare_result,
    reported_code,
    resolve_result,
    result_digest,
)

LOCAL = "sample"


def identity(book):
    start, stop = map(instant_us, book.invocation.metric_bounds)
    return MetricIdentity(
        book.invocation.owner,
        "1" * 64,
        LOCAL,
        start,
        stop,
        "UTC",
        "0.0.0",
        "dev_tree",
        "2" * 64,
        "sample/1",
        "ms",
    )


def resolve(book, inputs, *, value=0, missing_reason=None, parameters=None):
    envelope = prepare_result(
        value=value,
        inputs=inputs,
        parameters=parameters or {},
        missing_reason=missing_reason,
    )
    return resolve_result(
        envelope, ledger=book, invocation=book.invocation, identity=identity(book)
    )


def test_fixtures_reversed_repeated_and_per_call_values_have_same_identity():
    first = ledger()
    second = ledger()
    a = first.issue(page())
    b = second.issue(page(cutoff="2042-01-10T00:00:00.000000Z"))
    params = {"edge": -0.0, "enabled": True, "setting": 4}
    chosen = resolve(first, (a.rows[0].ref, a.rows[1].ref, a.rows[0].ref), parameters=params)
    reversed_choice = resolve(
        second,
        (b.rows[1].ref, b.rows[0].ref),
        value=-0.0,
        parameters={"setting": 4.0, "enabled": True, "edge": 0},
    )
    assert (
        chosen.input_digest
        == reversed_choice.input_digest
        == "18a36a35c29db6d7b2f60a249b09412e65567b7893da2422cc3956744c3692a9"
    )
    assert (
        chosen.result_digest
        == reversed_choice.result_digest
        == "cecb57549d15e9bc19198854b80f9b53a0664308546f6185e273a51c35c79704"
    )
    assert chosen.inputs == reversed_choice.inputs
    assert chosen.cutoff_us != reversed_choice.cutoff_us
    assert chosen.selection[0].selection_mode == "subset"
    assert (
        chosen.selection[0].total,
        chosen.selection[0].delivered,
        chosen.selection[0].selected,
    ) == (
        2,
        2,
        2,
    )
    full = resolve(first, (a.ref, a.rows[0].ref), parameters=params)
    assert full.inputs == chosen.inputs
    assert full.input_digest != chosen.input_digest
    assert full.selection[0].selection_mode == "full_query"


def test_full_evidence_reconstructed_before_sampling_and_latest_cutoff_retained():
    first_keys = tuple(evidence_id(i) for i in range(66))
    other_keys = first_keys[64:] + (evidence_id(92, "apple"),)
    original = page()
    first_row = replace(original.rows[0], evidence=evidence_for(first_keys))
    other = replace(first_row, evidence=evidence_for(other_keys))
    book = ledger()
    a = book.issue(
        replace(original, rows=(first_row, original.rows[1])), evidence_ids=(first_keys, ())
    )
    b = book.issue(
        replace(original, cutoff_at="2042-02-01T00:00:00.000000Z", rows=(other, original.rows[1]))
    )
    selected = resolve(book, (b.rows[0].ref, a.rows[0].ref))
    assert selected.evidence == evidence_for(first_keys + other_keys)
    assert selected.evidence.count == 67
    assert len(selected.selection) == 2
    assert max(read.cutoff_at for read in selected.selection) == b.cutoff_at
    assert selected.cutoff_us > resolve(book, (a.ref,)).cutoff_us
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        book.issue(replace(original, rows=(first_row, original.rows[1])))


@pytest.mark.parametrize("count", [16, 17])
def test_manifest_sample_has_stable_sort_count_and_digest(count):
    start = date.fromisoformat(WINDOW.first)
    until = (start + timedelta(days=count)).isoformat()
    window = CivilWindow(WINDOW.first, until, "UTC")
    original = page()
    rows = tuple(
        replace(
            original.rows[0],
            date=(start + timedelta(days=i)).isoformat(),
            evidence=evidence_for((evidence_id(i, "apple"),)),
        )
        for i in range(count)
    )
    coverage = replace(
        original.coverage,
        requested_days=count,
        closed_days=count,
        closed_with_value=count,
        missing_days=(),
    )
    book = ledger(window)
    data = book.issue(
        replace(
            original,
            window=window,
            cutoff_at="2042-02-01T00:00:00.000000Z",
            rows=rows,
            coverage=coverage,
        )
    )
    result = resolve(book, (data.ref,))
    assert result.inputs.count == count
    assert len(result.inputs.members) == 16
    assert result.inputs.complete == (count == 16)
    assert (
        result.inputs.digest
        == {
            16: "2345bba2114cd7da00388da855bf5f8f93e0d24c52275d5204011f748481d0d4",
            17: "ab1d7f28ea43a10c51bf4ee57275a5e98bfb2bdab8efe4b2207ebd39abe3c980",
        }[count]
    )


def test_providers_and_hrv_definitions_are_separate_and_numeric_empty_is_rejected():
    book = ledger()
    original = page()
    response_a = book.issue(original)
    rmssd = replace(
        original.rows[0],
        selected=Selection("HEALTH_KIT", "GOOGLE"),
        definition="RMSSD",
        method_version="google/hrv_ms/fixture/1",
    )
    response_b = book.issue(replace(original, rows=(rmssd, original.rows[1])))
    both = (response_a.ref, response_b.ref)
    assert (
        resolve(book, (response_a.ref,)).input_digest
        != resolve(book, (response_b.ref,)).input_digest
    )
    with pytest.raises(MetricHistoryError, match="^mixed_definition$"):
        resolve(book, both)
    assert resolve(book, both, value=None, missing_reason="mixed_definition").value is None
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        resolve(book, (response_a.rows[1].ref,))
    assert (
        resolve(
            book, (response_a.rows[1].ref,), value=None, missing_reason="insufficient_input"
        ).evidence.count
        == 0
    )


def test_receipts_cannot_cross_invocation_owner_or_generation_or_survive_close():
    book = ledger()
    data = book.issue(page())
    raw = prepare_result(value=0, inputs=(data.ref,), parameters={})
    for invocation in (
        replace(book.invocation, owner="example.other"),
        replace(book.invocation, generation=2),
        replace(book.invocation, invocation_id="other"),
        replace(book.invocation, context="job"),
    ):
        with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
            resolve_result(raw, ledger=book, invocation=invocation, identity=identity(book))
    with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
        resolve(ledger(), (data.ref,))
    with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
        resolve(book, ("3" * 32,))
    book.close()
    with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
        resolve(book, (data.ref,))


def test_ref_and_parameter_boundaries_and_deep_copy():
    book = ledger()
    data = book.issue(page())
    refs = [data.ref] * 64
    params = {f"flag{i}": bool(i % 2) for i in range(16)}
    result = prepare_result(value=0, inputs=refs, parameters=params)
    refs.append(data.ref)
    params["overflow"] = True
    assert (
        resolve_result(
            result, ledger=book, invocation=book.invocation, identity=identity(book)
        ).value
        == 0
    )
    with pytest.raises(TypeError):
        result.parameters["flag0"] = True
    with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
        prepare_result(value=0, inputs=tuple(refs), parameters={})
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        prepare_result(value=0, inputs=(), parameters=params)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 2**53 + 1, -(2**53 + 1), True])
def test_invalid_measured_values(value):
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        prepare_result(value=value, inputs=(), parameters={})


@pytest.mark.parametrize(
    "value",
    [{"label": "sentinel"}, {"key": []}, {"a": 2**53}, {"bad\0": 1}, {"A": 1}, {"a": float("inf")}],
)
def test_invalid_params(value):
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        prepare_result(value=0, inputs=(), parameters=value)


@pytest.mark.parametrize(
    "malformed",
    [
        b'{"schema":1,"schema":1}',
        b'{"schema":true,"value":0,"inputs":[],"parameters":{},"missing_reason":null,"uncertainty":null}',
        b'{"schema":1,"value":NaN,"inputs":[],"parameters":{},"missing_reason":null,"uncertainty":null}',
        b'{"schema":1,"value":0,"inputs":[],"parameters":{},"missing_reason":"\\ud800","uncertainty":null}',
        b'{"schema":1,"value":0,"inputs":[],"parameters":{},"missing_reason":"\\u0000","uncertainty":null}',
        b'{"schema":1,"value":0,"inputs":[],"parameters":{},"missing_reason":null,"uncertainty":null,"unit":"sentinel"}',
        b'{"schema":1,"value":0,"inputs":[],"parameters":{},"missing_reason":"sentinel","uncertainty":null}',
    ],
)
def test_prepared_wire_rejects_malformed_or_extra_fields(malformed):
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        decode_prepared(malformed)


def _history(book, result, *, id=1):
    key = identity(book)
    return HistoryItem(
        id=id,
        plugin_id=key.plugin_id,
        local_id=key.local_id,
        owner_key=key.owner_key,
        owner_kind="development",
        result_version=id,
        format_version=1,
        read_contract=1,
        plugin_version=key.plugin_version,
        release_kind=key.release_kind,
        release_digest=key.release_digest,
        method_version=key.method_version,
        unit=key.unit,
        parameters=result.parameters,
        window_start_us=key.window_start_us,
        window_stop_us=key.window_stop_us,
        timezone=key.timezone,
        window_key=window_key(key.window_start_us, key.window_stop_us, key.timezone),
        provenance="host_read",
        cutoff_basis="read_snapshot",
        cutoff_us=result.cutoff_us,
        produced_us=result.cutoff_us + 1,
        inputs=result.inputs,
        evidence=result.evidence,
        coverage=result.coverage,
        selection=result.selection,
        input_digest=result.input_digest,
        result_digest=result.result_digest,
        value=result.value,
        missing_reason=result.missing_reason,
        uncertainty=result.uncertainty,
    )


@pytest.mark.parametrize("value", [0, 0.0, -0.0, 2**53, 0.125, 5e-324, 1.7976931348623157e308])
def test_prepared_and_persisted_binary64_round_trip(value):
    book = ledger()
    data = book.issue(page(cutoff=CUTOFF))
    envelope = prepare_result(value=value, inputs=(data.ref,), parameters={"tiny": -0.0})
    assert decode_prepared(encode_prepared(envelope)) == envelope
    result = resolve(book, envelope.inputs, value=value, parameters=envelope.parameters)
    original = HistoryPage(1, (_history(book, result),), "1")
    wire = encode_history(original)
    decoded = decode_history(wire)
    assert decoded == original
    assert type(decoded.items[0].value) is float
    assert math.copysign(1, decoded.items[0].value) == 1
    assert not {"value_repr", "owner_seq", "entry_bytes"} & json.loads(wire)["items"][0].keys()
    summarized = replace(
        original.items[0], inputs=replace(result.inputs, members=(), complete=False)
    )
    assert (
        decode_history(
            encode_history(replace(original, items=(summarized,)), detail="summary"),
            detail="summary",
        )
        .items[0]
        .inputs.count
        == 2
    )
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        encode_history(original, detail="summary")


@pytest.mark.parametrize("cursor", ["", "0", "01", "-1", "+1", "１", "1\n", "9" * 20, "1" * 21, 1])
def test_history_cursor_uses_canonical_bigint_id_text(cursor):
    assert parse_history_cursor(None) is None
    assert parse_history_cursor("9223372036854775807") == 2**63 - 1
    with pytest.raises(MetricHistoryError, match="^invalid_cursor$"):
        parse_history_cursor(cursor)


def test_legacy_declared_evidence_uses_only_digests_and_invocation():
    value = "sentinel private fixture"
    evidence = declared_evidence((value, value))
    assert evidence.ids == ("declared." + canonical_digest("raw", value),)
    assert declared_input_digest("first", evidence) != declared_input_digest("second", evidence)
    assert reported_code(value) == "plugin_reported_missing"
    assert reported_code(value, uncertainty=True) == "plugin_reported_uncertainty"
    assert result_digest(-0.0, "ms", "method/1", None, None) == result_digest(
        0,
        "ms",
        "method/1",
        None,
        None,
    )


def test_history_round_trips_missing_declared_values_and_ignores_no_extra_fields():
    book = ledger()
    response = book.issue(page())
    selected = resolve(book, (response.rows[1].ref,), value=None, missing_reason="unavailable")
    proof = declared_evidence(())
    declared = replace(
        _history(book, selected),
        read_contract=None,
        parameters=None,
        provenance="declared",
        cutoff_basis="invocation_start",
        inputs=replace(
            selected.inputs,
            state="declared",
            members=(),
            count=0,
            digest=canonical_digest("set", ()),
        ),
        evidence=proof,
        coverage=UnknownCoverage(),
        selection=None,
        missing_reason=reported_code("sentinel private reason"),
        input_digest=declared_input_digest("fixture", proof),
    )
    result = HistoryPage(1, (declared,), None)
    data = encode_history(result)
    assert decode_history(data) == result
    assert json.loads(data)["items"][0]["value"] is None
    assert b"sentinel" not in data
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        decode_history(data.replace(b'"items":', b'"as_of_owner_seq":1,"items":'))
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        encode_history(replace(result, next_cursor="2"))


def test_garmin_validation_branch_is_private_and_changes_input_identity():
    original = page(metric="resting_bpm", rows=())
    proof = evidence_for(
        ("projection.garmin.resting-heart-rate.00000000-0000-4000-8000-000000000000." + "e" * 64,)
    )
    measured, missing = page().rows
    observed = replace(
        measured,
        selected=Selection("GARMIN", "GARMIN"),
        unit="bpm",
        definition="resting_heart_rate",
        method_version="garmin/resting_bpm/legacy_normalized/1",
        evidence=proof,
    )
    original = replace(original, rows=(observed, replace(missing, unit="bpm")))
    book = ledger()
    a = book.issue(original, validation_branches=("daily-summaries.heartRate.restingValue", None))
    b = book.issue(original, validation_branches=("heart-rate.restingHeartRate", None))
    assert not hasattr(a.rows[0], "validation_branch")
    first, second = resolve(book, (a.ref,)), resolve(book, (b.ref,))
    assert first.evidence == second.evidence
    assert first.input_digest != second.input_digest
    assert {member.validation_branch for member in first.inputs.members} == {
        "daily-summaries.heartRate.restingValue",
        None,
    }
    history = HistoryPage(1, (_history(book, first),), None)
    wire = encode_history(history)
    item = json.loads(wire)["items"][0]
    assert item["coverage"] == {"reads": [item["selection"][0]["coverage"]]}
    assert decode_history(wire) == history
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        book.issue(original, validation_branches=("unlisted", None))


def test_spo2_definitions_use_complete_members_for_every_receipt_selection():
    apple = measured_day("spo2")
    google = measured_day("spo2", "2042-01-07", provider="GOOGLE")
    response = daily_page("spo2", apple)
    response = replace(
        response,
        rows=(apple, google),
        coverage=replace(response.coverage, closed_with_value=2, missing_days=()),
    )
    coverage = CoverageRead(
        contract_version=1,
        metric="spo2",
        window=response.window,
        cutoff_at=response.cutoff_at,
        scope=response.scope,
        policy=response.policy,
        coverage=response.coverage,
        ref=response.ref,
        selections=coverage_groups(response.rows),
        evidence=evidence_for(apple.evidence.ids + google.evidence.ids),
    )
    book = ledger()
    both = book.issue(response)
    all_days = book.issue(coverage, rows=response.rows)
    first = book.issue(daily_page("spo2", apple))
    second = book.issue(daily_page("spo2", replace(google, date=WINDOW.first)))
    for refs in ((both.ref,), (all_days.ref,), (first.ref, second.ref)):
        with pytest.raises(MetricHistoryError, match="^mixed_definition$"):
            resolve(book, refs)
        with pytest.raises(MetricHistoryError, match="^mixed_definition$"):
            resolve(book, refs, value=None, missing_reason="insufficient_input")
        result = resolve(book, refs, value=None, missing_reason="mixed_definition")
        item = _history(book, result)
        history = HistoryPage(1, (item,), None)
        assert decode_history(encode_history(history)) == history
        summarized = HistoryPage(
            1, (replace(item, inputs=replace(item.inputs, members=(), complete=False)),), None
        )
        assert (
            decode_history(encode_history(summarized, detail="summary"), detail="summary")
            == summarized
        )

    result = resolve(book, (both.rows[0].ref,))
    assert result.value == 0 and result.inputs.members[0].definition == apple.definition
    item = _history(book, result)
    [member] = item.inputs.members
    for forged in (
        replace(member, unit="bpm"),
        replace(member, definition="SDNN"),
        replace(member, validation_branch="spo2.averageSpO2"),
    ):
        assert member_digest(forged) != member_digest(member)
        invalid = replace(item, inputs=input_manifest((forged,)))
        with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
            encode_history(HistoryPage(1, (invalid,), None))


def test_step_methods_share_one_definition():
    book = ledger()
    apple = book.issue(daily_page("steps", measured_day("steps")))
    garmin = book.issue(
        daily_page("steps", measured_day("steps", provider="GARMIN")),
        validation_branches=("steps.totalSteps", None),
    )
    resolved = resolve(book, (apple.rows[0].ref, garmin.rows[0].ref), value=24.75)
    assert resolved.value == 24.75
    assert {row.definition for row in resolved.inputs.members} == {"daily_step_total"}
    assert len({row.method_version for row in resolved.inputs.members}) == 2


@pytest.mark.parametrize("metric", ["steps", "spo2"])
@pytest.mark.parametrize("detail", ["full", "summary"])
@pytest.mark.parametrize("target", ["groups", "selections"])
def test_history_checks_group_measure_and_provider_definition(metric, detail, target):
    book = ledger()
    daily = daily_page(metric, measured_day(metric))
    response = book.issue(as_coverage(daily), rows=daily.rows)
    item = _history(book, resolve(book, (response.ref,)))
    if detail == "summary":
        item = replace(item, inputs=replace(item.inputs, members=(), complete=False))
    original = HistoryPage(1, (item,), None)
    assert decode_history(encode_history(original, detail=detail), detail=detail) == original

    [read] = item.selection
    groups = getattr(read, target)
    wrong = {
        "steps": {"unit": "percent", "definition": "daily_average"},
        "spo2": {"definition": "daily_average"},
    }[metric]
    forged = tuple(replace(group, **wrong) if group.selected else group for group in groups)
    read = replace(read, **{target: forged})
    invalid = HistoryPage(1, (replace(item, selection=(read,)),), None)
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        decode_history(encode_json(invalid), detail=detail)


@pytest.mark.parametrize(
    "metric,altered",
    [
        ("hrv_ms", {"unit": "count", "definition": "daily_step_total"}),
        ("hrv_ms", {"definition": "mean_distinct_timestamps"}),
        ("spo2", {"definition": "daily_average"}),
    ],
)
def test_history_each_sample_member_uses_its_own_measure(metric, altered):
    book = ledger()
    response = page() if metric == "hrv_ms" else daily_page(metric, measured_day(metric))
    response = book.issue(response)
    item = _history(book, resolve(book, (response.rows[0].ref,)))
    [member] = item.inputs.members
    inputs = input_manifest((replace(member, **altered),))
    invalid = HistoryPage(1, (replace(item, inputs=inputs),), None)
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        decode_history(encode_json(invalid))


@pytest.mark.parametrize("target", ["member", "member_policy", "groups", "selections", "policy"])
def test_history_rejects_source_codes_outside_wire_vocabulary(target):
    book = ledger()
    daily = daily_page("steps", measured_day("steps"))
    response = book.issue(as_coverage(daily), rows=daily.rows)
    item = _history(book, resolve(book, (response.ref,)))
    [read] = item.selection
    code = "Synthetic label"
    if target in ("member", "member_policy"):
        members = []
        for member in item.inputs.members:
            if target == "member" and member.selected is not None:
                member = replace(member, selected=replace(member.selected, source=code))
            if target == "member_policy":
                member = replace(member, policy=replace(member.policy, order=(code,)))
            members.append(member)
        item = replace(item, inputs=input_manifest(members))
    elif target == "policy":
        item = replace(item, selection=(replace(read, policy=replace(read.policy, order=(code,))),))
    else:
        groups = tuple(
            replace(group, selected=replace(group.selected, source=code))
            if group.selected
            else group
            for group in getattr(read, target)
        )
        item = replace(item, selection=(replace(read, **{target: groups}),))
    with pytest.raises(MetricHistoryError, match="^invalid_metric_result$"):
        decode_history(encode_json(HistoryPage(1, (item,), None)))
