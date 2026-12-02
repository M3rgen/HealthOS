"""Reader witness and publication acceptance without a dashboard composition."""

import json
from dataclasses import replace
from datetime import date
from hashlib import sha256

import pytest
from test_plugin_health_wire import (
    REF,
    WINDOW,
    as_coverage,
    daily_page,
    evidence_id,
    ledger,
    measured_day,
    page,
)
from test_plugin_metric_wire import resolve

from app.core.plugin_evidence_codec import WireError, encode_json
from app.core.plugin_health_contract import (
    Day,
    HealthReadError,
    ReceiptLedger,
    decode_health,
    encode_health,
    evidence_for,
)
from app.core.plugin_metric_contract import MetricHistoryError
from app.core.plugin_types import LegacySourceBinding

OWNER = "fiction.sensor"
READER = "daily-cell"
RELEASE = sha256(b"fictional-reader-release").hexdigest()
VALUE = 1.0625
METHOD = "plugin/daily/1"


def reader_inputs(metric, *, day=WINDOW.first, definition=None):
    from app.core.plugin_health_contract import ReaderOrigin
    from app.services.readers.health_evidence import ReaderDailyValue, VerifiedDailyReader

    unit, default = {
        "steps": ("count", "daily_step_total"),
        "resting_bpm": ("bpm", "resting_heart_rate"),
        "hrv_ms": ("ms", "RMSSD"),
        "spo2": ("percent", "daily_average"),
    }[metric]
    origin = ReaderOrigin("plugin_reader", OWNER, READER, RELEASE)
    binding = LegacySourceBinding(OWNER, "APPLE", "sample:", "HEALTH_KIT")
    registration = VerifiedDailyReader(binding, READER, RELEASE)
    observation = ReaderDailyValue(
        date.fromisoformat(day), metric, unit, definition or default, VALUE
    )
    return origin, observation, registration


def reader_day(metric="spo2", **options):
    from app.services.readers.health_evidence import build_reader_evidence

    origin, observation, registration = reader_inputs(metric, **options)
    selected, evidence = build_reader_evidence(origin, observation, registration=registration)
    return Day(
        observation.day.isoformat(),
        selected,
        observation.value,
        observation.unit,
        observation.definition,
        METHOD,
        None,
        evidence,
        REF,
    )


def test_reader_witness_uses_host_identity_and_canonical_binary64():
    from app.services.readers.health_evidence import build_reader_evidence

    origin, observation, registration = reader_inputs("spo2")
    row = reader_day()
    expected = (
        b'["reader",1,["fiction.sensor","daily-cell",'
        + json.dumps(RELEASE).encode()
        + b',"2042-01-06","spo2","percent","daily_average","plugin/daily/1",'
        b'["f","3ff1000000000000"]]]'
    )
    assert row.evidence.ids == ("reader." + sha256(expected).hexdigest(),)
    assert (row.selected.source, row.selected.provider, row.selected.origin) == (
        "HEALTH_KIT",
        "APPLE",
        origin,
    )
    for field, altered in (
        ("plugin_id", "fiction.other"),
        ("reader_id", "other-cell"),
        ("release_digest", "b" * 64),
        ("release_digest", "B" * 64),
    ):
        with pytest.raises(WireError, match="^invalid_wire$"):
            build_reader_evidence(
                replace(origin, **{field: altered}), observation, registration=registration
            )

    assert reader_day() == row
    assert reader_day(definition="mean_distinct_timestamps").evidence != row.evidence
    for changed, approved in (
        (
            replace(origin, plugin_id="fiction.other"),
            replace(registration, binding=replace(registration.binding, plugin_id="fiction.other")),
        ),
        (replace(origin, reader_id="other-cell"), replace(registration, reader_id="other-cell")),
        (replace(origin, release_digest="b" * 64), replace(registration, release_digest="b" * 64)),
    ):
        assert build_reader_evidence(changed, observation, registration=approved)[1] != row.evidence
    for field, altered in (("value", 5 / 8), ("day", date(2042, 1, 7))):
        assert (
            build_reader_evidence(
                origin, replace(observation, **{field: altered}), registration=registration
            )[1]
            != row.evidence
        )


def test_reader_selection_redacts_unfamiliar_binding_labels():
    from app.core.plugin_evidence_codec import canonical_digest
    from app.services.readers.health_evidence import build_reader_evidence

    origin, observation, registration = reader_inputs("steps")
    binding = replace(registration.binding, provider="fixture-provider", source_code=OWNER)
    registration = replace(registration, binding=binding)
    selected, evidence = build_reader_evidence(origin, observation, registration=registration)
    assert selected.source == "OTHER." + canonical_digest("source", OWNER)[:16]
    assert selected.provider == "OTHER." + canonical_digest("provider", binding.provider)[:16]
    assert selected.origin == origin and evidence == reader_day("steps").evidence


@pytest.mark.parametrize("metric", ["resting_bpm", "hrv_ms", "steps", "spo2"])
@pytest.mark.parametrize(
    "defect", ["core", "raw", "fake", "malformed", "method", "value", "origin_key"]
)
def test_reader_wire_rejects_forged_or_unbound_witness(metric, defect):
    raw = json.loads(encode_health(daily_page(metric, reader_day(metric))))
    [row, _] = raw["rows"]
    if defect == "core":
        del row["selected"]["origin"]
    elif defect == "raw":
        row["evidence"] = evidence_for(("raw.apple.1." + "c" * 64,))
    elif defect == "fake":
        row["evidence"] = evidence_for(("reader." + "c" * 64,))
    elif defect == "malformed":
        row["evidence"]["ids"] = ["reader." + "c" * 63]
    elif defect == "method":
        row["method_version"] = "plugin/daily/2"
    elif defect == "value":
        row["value"] = 5 / 8
    else:
        row["selected"]["origin"]["claimed"] = False
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        decode_health(encode_json(raw))


@pytest.mark.parametrize("metric", ["hrv_ms", "spo2"])
def test_reader_requires_a_measure_specific_definition(metric):
    from app.services.readers.health_evidence import build_reader_evidence

    origin, observation, registration = reader_inputs(metric)
    for definition in (None, "daily_step_total"):
        with pytest.raises(WireError, match="^invalid_wire$"):
            build_reader_evidence(
                origin, replace(observation, definition=definition), registration=registration
            )
        row = replace(reader_day(metric), definition=definition)
        with pytest.raises(HealthReadError, match="^unsupported_contract$"):
            ledger().issue(daily_page(metric, row))


@pytest.mark.parametrize(
    "metric,second_definition", [("hrv_ms", "SDNN"), ("spo2", "mean_distinct_timestamps")]
)
def test_coverage_and_receipts_carry_reader_selection_and_enforce_mixed_definition(
    metric, second_definition
):
    first = reader_day(metric)
    second = reader_day(metric, day="2042-01-07", definition=second_definition)
    daily = daily_page(metric, first)
    daily = replace(
        daily,
        rows=(first, second),
        coverage=replace(daily.coverage, closed_with_value=2, missing_days=()),
    )
    coverage = as_coverage(daily)
    book = ledger()
    delivered = book.issue(daily)
    grouped = book.issue(coverage, rows=daily.rows)
    assert decode_health(encode_health(grouped)) == grouped
    assert len(grouped.selections) == 2
    assert grouped.evidence == evidence_for((*first.evidence.ids, *second.evidence.ids))
    [member] = resolve(book, (delivered.rows[0].ref,)).inputs.members
    assert member.selected == first.selected
    for refs in ((delivered.ref,), (grouped.ref,), tuple(row.ref for row in delivered.rows)):
        with pytest.raises(MetricHistoryError, match="^mixed_definition$"):
            resolve(book, refs)
        resolved = resolve(book, refs, value=None, missing_reason="mixed_definition")
        assert {m.selected for m in resolved.inputs.members} == {first.selected}
        assert resolved.evidence == grouped.evidence


def test_reader_coverage_groups_do_not_merge_different_registrations():
    from app.services.readers.health_evidence import build_reader_evidence

    first = reader_day("steps")
    origin, observation, registration = reader_inputs("steps", day="2042-01-07")
    origin = replace(origin, reader_id="other-cell")
    registration = replace(registration, reader_id="other-cell")
    selected, evidence = build_reader_evidence(origin, observation, registration=registration)
    second = replace(first, date="2042-01-07", selected=selected, evidence=evidence)
    daily = daily_page("steps", first)
    daily = replace(
        daily,
        rows=(first, second),
        coverage=replace(daily.coverage, closed_with_value=2, missing_days=()),
    )
    coverage = as_coverage(daily)
    assert {g.selected for g in coverage.selections} == {first.selected, second.selected}
    issued = ledger().issue(coverage, rows=daily.rows)
    assert issued.selections == coverage.selections
    group = replace(coverage.selections[0], selected=first.selected)
    wrong = replace(coverage, selections=(replace(group, days=2),))
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        ledger().issue(wrong, rows=daily.rows)


@pytest.mark.parametrize("count", [64, 65])
def test_coverage_union_keeps_reader_witness_after_core_sample_limit(count):
    reader = reader_day("steps")
    ids = tuple(f"raw.apple.{i + 1}." + "c" * 64 for i in range(count - 1))
    core = measured_day("steps", "2042-01-07", keys=ids)
    daily = daily_page("steps", reader)
    daily = replace(
        daily,
        rows=(reader, core),
        coverage=replace(daily.coverage, closed_with_value=2, missing_days=()),
    )
    coverage = as_coverage(daily)
    assert coverage.evidence.count == count
    assert coverage.evidence.complete == (count == 64)
    assert (reader.evidence.ids[0] in coverage.evidence.ids) == (count == 64)
    book = ledger()
    group = book.issue(coverage, rows=daily.rows)
    result = resolve(book, (group.ref,))
    assert result.evidence == coverage.evidence
    assert any(member.selected == reader.selected for member in result.inputs.members)
    wrong = replace(coverage, evidence=evidence_for(("reader." + "c" * 64, *ids)))
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        ledger().issue(wrong, rows=daily.rows)


def test_reader_receipts_expire_and_remain_bound_to_metric_invocation():
    from test_plugin_metric_wire import identity

    from app.core.plugin_metric_contract import prepare_result, resolve_result

    book = ledger()
    daily = daily_page("steps", reader_day("steps"))
    response = book.issue(daily)
    envelope = prepare_result(value=VALUE, inputs=(response.rows[0].ref,), parameters={})
    for caller in (
        replace(book.invocation, owner="fiction.other"),
        replace(book.invocation, invocation_id="different-call"),
        replace(book.invocation, context="job"),
        replace(book.invocation, context="route"),
    ):
        with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
            resolve_result(envelope, ledger=book, invocation=caller, identity=identity(book))
    assert resolve(book, envelope.inputs, value=VALUE).value == VALUE
    book.close()
    with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
        resolve(book, envelope.inputs)
    for context in ("job", "route"):
        other = ledger(context=context)
        non_metric = other.issue(daily)
        with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
            resolve(ledger(), (non_metric.ref,))


def test_reader_witness_stays_stable_across_new_cutoff_and_refs():
    from app.core.plugin_sdk_protocol import Op, result_in, result_out

    first = ledger()
    second = ledger()
    daily = daily_page("spo2", reader_day())
    a = first.issue(daily)
    b = second.issue(replace(daily, cutoff_at="2042-01-10T00:00:00.000000Z"))
    assert a.rows[0].ref != b.rows[0].ref
    args = {"metric": daily.metric}
    assert result_in(Op.HEALTH_DAILY, result_out(Op.HEALTH_DAILY, a, args), args) == a
    one, two = resolve(first, (a.ref,)), resolve(second, (b.ref,))
    assert one.cutoff_us != two.cutoff_us
    assert one.evidence == two.evidence
    assert one.input_digest == two.input_digest


def test_legacy_direct_publication_treats_reader_id_as_a_declaration():
    from app.core.plugin_metric_contract import declared_evidence

    [reader_id] = reader_day().evidence.ids
    [declared] = declared_evidence((reader_id,)).ids
    assert declared.startswith("declared.")
    with pytest.raises(MetricHistoryError, match="^invalid_ref$"):
        resolve(ledger(), (reader_id,))


def test_core_full_evidence_cannot_hide_a_reader_witness_beyond_the_sample():
    row = page().rows[0]
    keys = tuple(evidence_id(i) for i in range(64))
    ids = (*keys, reader_day().evidence.ids[0])
    forged = replace(row, evidence=evidence_for(ids))
    assert forged.evidence.ids == keys
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        ledger().issue(daily_page("hrv_ms", forged), evidence_ids=(ids, ()))


def test_reader_received_with_garmin_validation_branch_is_rejected():
    from app.services.readers.health_evidence import build_reader_evidence

    origin, observation, registration = reader_inputs("spo2")
    registration = replace(
        registration,
        binding=replace(
            registration.binding,
            provider="GARMIN",
            source_code="GARMIN",
        ),
    )
    selected, evidence = build_reader_evidence(origin, observation, registration=registration)
    row = replace(reader_day(), selected=selected, evidence=evidence)
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        ledger().issue(daily_page("spo2", row), validation_branches=("spo2.averageSpO2", None))


def test_reader_delivery_keeps_exact_wire_limit_and_poisoned_budget_blocks_publication():
    from app.core.plugin_health_contract import HEALTH_RESPONSE_BYTES

    response = daily_page("spo2", reader_day())
    response = replace(response, policy=replace(response.policy, order=()))
    # Adding a FIT costs six bytes, except for the first entry, which costs five.
    count, longer = divmod(HEALTH_RESPONSE_BYTES - len(encode_health(response)) + 1, 6)
    order = ("FIT",) * (count - longer) + ("DEMO",) * longer
    padded = replace(response, policy=replace(response.policy, order=order))
    book = ledger()
    delivery = book.issue(padded)
    assert len(encode_health(delivery)) == HEALTH_RESPONSE_BYTES
    over = replace(padded, policy=replace(padded.policy, order=("DEMO", *order[1:])))
    with pytest.raises(HealthReadError, match="^metric_output_budget$"):
        book.issue(over)
    with pytest.raises(MetricHistoryError, match="^metric_output_budget$"):
        resolve(book, (delivery.ref,))


async def test_testkit_reader_day_and_sdk_receipts_use_host_witness():
    from app.core.plugin_sdk_protocol import Op, result_in, result_out
    from plugin_testkit.healthos_plugin_testkit.health import SyntheticHealth

    origin, observation, registration = reader_inputs("steps")
    fixture = SyntheticHealth()
    row = fixture.reader_day(origin, observation, registration=registration)
    assert replace(row, ref=REF) == reader_day("steps")
    daily = daily_page("steps", row)
    coverage = as_coverage(daily)
    fixture.add(daily)
    fixture.add(coverage, rows=daily.rows)
    bound = fixture.bind(ledger().invocation, "read")
    delivered = await bound.daily("steps", window=WINDOW)
    grouped = await bound.coverage("steps", window=WINDOW)
    args = {"metric": "steps"}
    op = Op.HEALTH_COVERAGE
    assert result_in(op, result_out(op, grouped, args), args) == grouped
    actual = resolve(bound.ledger, (delivered.rows[0].ref, grouped.ref), value=VALUE)
    assert actual.evidence == row.evidence
    assert {member.selected for member in actual.inputs.members} == {row.selected, None}
    for read in actual.selection:
        assert any(group.selected == row.selected for group in read.groups)


@pytest.mark.parametrize("excess", [None, "rows", "bytes"])
async def test_reader_response_uses_existing_shared_metric_budget(excess):
    from app.core.plugin_types import DEFAULT_BUDGETS, ReadWindow
    from app.services.interpretation.plugin_metrics import MetricArchive
    from plugin_testkit.healthos_plugin_testkit.archive import SyntheticArchive
    from plugin_testkit.healthos_plugin_testkit.health import SyntheticHealth

    fixture = SyntheticHealth()
    daily = daily_page("steps", reader_day("steps"))
    fixture.add(daily)
    book = ledger()
    bounds = ReadWindow(*book.invocation.metric_bounds)
    budgets = replace(
        DEFAULT_BUDGETS,
        metric_records=len(daily.rows) + 1 - (excess == "rows"),
        metric_input_bytes=len(encode_health(daily)) + 1 - (excess == "bytes"),
    )
    budget = MetricArchive(SyntheticArchive(OWNER), bounds, budgets)
    budget.charge_bytes(1, 1)  # One earlier archive response shares both counters.
    health = fixture.bind(book.invocation, "read", budget=budget)
    if excess is None:
        response = await health.daily("steps", window=WINDOW)
        assert response.rows[0].selected == daily.rows[0].selected
        assert (budget.records, budget.bytes) == (
            budgets.metric_records,
            budgets.metric_input_bytes,
        )
    else:
        with pytest.raises(HealthReadError, match="^metric_input_budget$"):
            await health.daily("steps", window=WINDOW)
        assert budget.exhausted


def reader_publication(*, cutoff=None):
    """Prepare the same synthetic reader-backed history entry for either SQL backend."""
    from support.metric_runtime import KEY, METRIC, OWNER
    from test_plugin_metric_wire import identity

    from app.core.plugin_health_contract import parse_instant
    from app.core.plugin_metric_contract import prepare_result, resolve_result
    from app.services.interpretation.metric_publication import MetricRelease, Publication
    from app.services.operations.metric_history_store import HistoryOwner

    daily = daily_page("spo2", reader_day())
    if cutoff is not None:
        daily = replace(daily, cutoff_at=cutoff)
    invocation = replace(ledger().invocation, owner=OWNER)
    book = ReceiptLedger(invocation)
    delivered = book.issue(daily)
    coverage = book.issue(as_coverage(daily), rows=daily.rows)
    metric = replace(identity(book), owner_key=KEY, local_id=METRIC)
    envelope = prepare_result(
        value=VALUE, inputs=(delivered.rows[0].ref, coverage.ref), parameters={}
    )
    result = resolve_result(envelope, ledger=book, invocation=invocation, identity=metric)
    owner = HistoryOwner(OWNER, KEY)
    release = MetricRelease(
        owner, "installed", metric.plugin_version, metric.release_kind, metric.release_digest, 1
    )
    return Publication(release, metric, parse_instant(daily.cutoff_at), book).prepared(result)
