"""Health read DTOs and call-scoped receipts with synthetic evidence only."""

import json
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, date, datetime, timedelta
from inspect import signature
from typing import get_type_hints

import pytest

from app.core import plugin_sdk as sdk
from app.core.plugin_evidence_codec import (
    MAX_TREE_BYTES,
    WireError,
    canonical_digest,
    encode_json,
    window_key,
)
from app.core.plugin_health_contract import (
    HEALTH_RESPONSE_BYTES,
    CivilWindow,
    Coverage,
    CoverageRead,
    Day,
    HealthReadError,
    Invocation,
    Page,
    Policy,
    ReceiptLedger,
    Scope,
    Selection,
    SelectionGroup,
    SkippedArchive,
    Sleep,
    coverage_groups,
    decode_health,
    encode_health,
    evidence_for,
    instant_us,
    session_id,
    window_bounds,
)

WINDOW = CivilWindow("2042-01-06", "2042-01-08", "UTC")
CUTOFF = "2042-01-09T00:00:00.000000Z"
EMPTY = evidence_for(())
REF = "f" * 32


def evidence_id(index, archive="demo"):
    return f"projection.{archive}.fixture.{index:08x}-0000-4000-8000-000000000000." + "e" * 64


def page(*, window=WINDOW, metric="hrv_ms", cutoff=CUTOFF, rows=None):
    if rows is None:
        rows = (
            Day(
                window.first,
                Selection("HEALTH_KIT", "APPLE"),
                0,
                "ms",
                "SDNN",
                "apple/hrv_ms/mean_distinct_timestamps/1",
                None,
                evidence_for((evidence_id(1, "apple"),)),
                REF,
            ),
            Day("2042-01-07", None, None, "ms", None, None, "no_selected_measurement", EMPTY, REF),
        )
    return Page(
        contract_version=1,
        metric=metric,
        window=window,
        cutoff_at=cutoff,
        rows=rows,
        ref=REF,
        scope=Scope(
            "dashboard_sleep_sessions" if metric == "sleep_sessions" else "dashboard_daily",
            ("google", "demo", "apple"),
            (SkippedArchive("fit", "no_daily_reader"),),
        ),
        policy=Policy("source_precedence/1", "health", ("FITBIT", "HEALTH_KIT"), "reader_order"),
        coverage=Coverage(
            "selected_value_presence",
            2,
            2,
            1,
            False,
            None,
            ("2042-01-07",),
        ),
    )


def ledger(window=WINDOW, *, context="metric", byte_limit=16 * 1024 * 1024):
    invocation = Invocation("example.synthetic", 1, "fixture", context, window_bounds(window))
    return ReceiptLedger(invocation, byte_limit=byte_limit)


def test_civil_windows_and_domain_separation():
    spring = CivilWindow("2042-03-09", "2042-03-10", "America/New_York")
    fall = CivilWindow("2042-11-02", "2042-11-03", "America/New_York")
    start, stop = window_bounds(spring)
    assert stop - start == timedelta(hours=23)
    assert window_bounds(fall)[1] - window_bounds(fall)[0] == timedelta(hours=25)
    window_digest = window_key(instant_us(start), instant_us(stop), spring.timezone)
    assert window_digest == "6d6660f4abd61efc35125688bcabb8f6fd6e8f052ad7c769e73cc63ee7633dfc"
    assert window_digest != window_key(instant_us(start), instant_us(stop), "UTC")
    assert canonical_digest("set", ("ç", "c\u0327")) != canonical_digest("member", ("ç", "c\u0327"))
    assert encode_json({"ş": "e\u0301", "c": "ç"}) == '{"c":"ç","ş":"é"}'.encode()


@pytest.mark.parametrize(
    "window",
    [
        CivilWindow("2042-02-30", "2042-03-02", "UTC"),
        CivilWindow("2042-01-06", "2042-01-05", "UTC"),
        CivilWindow("2042-01-01", "2042-02-02", "UTC"),
        CivilWindow("2042-01-01", "2042-01-02", "Synthetic/Unknown"),
        CivilWindow("0001-01-01", "0001-01-02", "Asia/Tokyo"),
        CivilWindow("2011-12-29", "2012-01-01", "Pacific/Apia"),
        CivilWindow("2043-01-01", "2043-01-02", "UTC"),
    ],
)
def test_invalid_unrepresentable_and_future_windows(window):
    with pytest.raises(HealthReadError, match="^invalid_window$"):
        window_bounds(window, now=datetime(2042, 4, 1, tzinfo=UTC))


def test_page_keeps_measured_zero_and_missing_distinct_and_copies_collections():
    original = page()
    order = ["FITBIT", "HEALTH_KIT"]
    rows = list(original.rows)
    ids = list(rows[0].evidence.ids)
    rows[0] = replace(rows[0], evidence=replace(rows[0].evidence, ids=ids))
    value = replace(original, policy=replace(original.policy, order=order), rows=rows)
    order.reverse()
    ids.clear()
    rows.clear()
    assert value == original
    decoded = decode_health(encode_health(value))
    assert decoded == original
    assert type(decoded.rows[0].value) is float and decoded.rows[0].value == 0
    assert decoded.rows[1].value is None
    assert "next_cursor" not in json.loads(encode_health(value))
    with pytest.raises(FrozenInstanceError):
        decoded.rows[0].selected.provider = "GARMIN"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body.replace(b'"metric":', b'"metric":"hrv_ms","metric":'),
        lambda body: body.replace(b'"ref":', b'"next_cursor":null,"ref":', 1),
        lambda body: body.replace(b'"value":0', b'"value":NaN'),
        lambda body: body.replace(b'"value":0', b'"value":1e999'),
        lambda body: body.replace(b'"APPLE"', b'"\\ud800"'),
        lambda body: body.replace(b'"APPLE"', b'"\\u0000"'),
        lambda body: body.replace(b'"APPLE"', b'"\xff"'),
        lambda body: body.replace(b'"contract_version":1', b'"contract_version":true'),
        lambda body: body.replace(b'"scope":', b'"unlisted":"sentinel","scope":'),
        lambda body: body.replace(b'"ref":', b'"r\\u0065f":"duplicated","ref":', 1),
    ],
)
def test_health_codec_rejects_bad_wire_without_echoing_input(mutate):
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        decode_health(mutate(encode_health(page())))


def test_sleep_preceding_search_day_and_coverage_round_trip():
    start, end = "2042-01-05T23:20:00.000000Z", "2042-01-06T01:20:00.000000Z"
    sleep = Sleep(
        "",
        start,
        end,
        WINDOW.first,
        Selection("HEALTH_KIT", "APPLE"),
        3600.0,
        "s",
        "estimated_asleep_duration",
        "apple/sleep/stages/1",
        (),
        None,
        evidence_for((evidence_id(3, "apple"),)),
        REF,
    )
    sleep = replace(sleep, session_id=session_id(sleep))
    response = page(metric="sleep_sessions", rows=(sleep,))
    assert decode_health(encode_health(response)).rows == (sleep,)
    covering = CoverageRead(
        contract_version=1,
        metric=response.metric,
        window=WINDOW,
        cutoff_at=CUTOFF,
        scope=response.scope,
        policy=response.policy,
        coverage=response.coverage,
        ref=REF,
        selections=(
            SelectionGroup(sleep.selected, sleep.definition, sleep.method_version, "s", 1),
        ),
        evidence=sleep.evidence,
    )
    book = ledger()
    issued = book.issue(covering, rows=(sleep,))
    assert decode_health(encode_health(issued)) == issued
    assert book.lookup(issued.ref, invocation=book.invocation)[0].members[0].start == start


def test_current_day_is_partial_and_zero_can_be_present():
    response = page(cutoff="2042-01-07T02:00:00.000000Z")
    partial = replace(
        response.coverage,
        closed_days=1,
        partial_today=True,
        today_with_value=False,
        missing_days=(),
    )
    assert decode_health(encode_health(replace(response, coverage=partial))).coverage == partial


@pytest.mark.parametrize("count", [64, 65])
def test_evidence_sample_and_complete_digest(count):
    values = [evidence_id(index) for index in range(count)]
    evidence = evidence_for([*reversed(values), values[0]])
    assert evidence.ids == tuple(values[:64])
    assert evidence.count == count
    assert evidence.complete == (count == 64)
    assert (
        evidence.digest
        == {
            64: "f13a3c288ba90affa6efca86261d3981167deb88bb7e742030e8a5525d4ecd66",
            65: "ed36471599b7064a76afb45ef8192348af9638ea5f8feda63cd8dc9d9f41ff44",
        }[count]
    )


def test_bounds_are_atomic_and_job_refs_are_not_publication_refs():
    response = page()
    book = ledger()
    refs = [book.issue(response).ref for _ in range(32)]
    assert len(set(refs)) == 32
    with pytest.raises(HealthReadError, match="^metric_input_budget$"):
        book.issue(response)
    assert book.exhausted
    restricted = ledger(CivilWindow(WINDOW.first, "2042-01-07", "UTC"))
    with pytest.raises(HealthReadError, match="^window_outside_metric$"):
        restricted.issue(response)
    job = ledger(CivilWindow(WINDOW.first, "2042-01-07", "UTC"), context="job")
    assert job.lookup(job.issue(response).ref, invocation=job.invocation) is None


def test_budget_breach_and_bad_tree_do_not_leave_publishable_receipts():
    book = ledger(byte_limit=64)
    with pytest.raises(HealthReadError, match="^metric_input_budget$"):
        book.issue(page())
    assert book.exhausted
    with pytest.raises(HealthReadError, match="^metric_output_budget$"):
        encode_health(replace(page(), policy=replace(page().policy, order=("ç" * (128 * 1024),))))
    with pytest.raises(HealthReadError, match="^metric_output_budget$"):
        decode_health(b"[" * 25 + b"null" + b"]" * 25)
    cyclic = []
    cyclic.append(cyclic)
    with pytest.raises(WireError, match="^metric_output_budget$"):
        encode_json(cyclic)


def test_sleep_limit_accepts_256_rows_and_rejects_257_atomically():
    original = Sleep(
        "",
        "2042-01-06T08:00:00.000000Z",
        "2042-01-06T09:00:00.000000Z",
        WINDOW.first,
        Selection("DEMO", "DEMO"),
        0,
        "s",
        "estimated_asleep_duration",
        "demo/sleep/normalized/1",
        (),
        None,
        EMPTY,
        REF,
    )
    rows = []
    for index in range(257):
        row = replace(original, evidence=evidence_for((evidence_id(index),)))
        rows.append(replace(row, session_id=session_id(row)))
    rows.sort(key=lambda row: row.session_id)
    book = ledger()
    assert len(book.issue(page(metric="sleep_sessions", rows=tuple(rows[:256]))).rows) == 256
    with pytest.raises(HealthReadError, match="^metric_output_budget$"):
        book.issue(page(metric="sleep_sessions", rows=tuple(rows)))
    assert book.failure == "metric_output_budget"


def test_health_call_protocol_adds_full_window_reads_and_preserves_legacy_refresh():
    assert tuple(signature(sdk.Metrics.refresh).parameters) == ("self", "local_id")
    assert tuple(signature(sdk.HealthMetrics.refresh).parameters) == ("self", "local_id", "window")
    assert tuple(signature(sdk.Health.daily).parameters) == (
        "self",
        "metric",
        "window",
        "contract_version",
    )
    assert tuple(signature(sdk.Health.sleep_sessions).parameters) == (
        "self",
        "window",
        "contract_version",
        "include_roles",
    )
    assert tuple(signature(sdk.Health.coverage).parameters) == (
        "self",
        "metric",
        "window",
        "contract_version",
    )
    assert get_type_hints(sdk.HealthCallContext)["health"] is sdk.Health
    assert get_type_hints(sdk.HealthCallContext)["metrics"] is sdk.HealthMetrics


@pytest.mark.parametrize("boundary", ["encode", "decode", "receipt"])
@pytest.mark.parametrize("partial", [False, True])
def test_sleep_coverage_rejects_claims_without_measured_wake_days(boundary, partial):
    response = page(metric="sleep_sessions", rows=())
    if partial:
        response = replace(
            response,
            cutoff_at="2042-01-07T02:00:00.000000Z",
            coverage=replace(
                response.coverage,
                closed_days=1,
                closed_with_value=0,
                missing_days=(WINDOW.first,),
                partial_today=True,
                today_with_value=True,
            ),
        )
    operations = {
        "encode": lambda: encode_health(response),
        "decode": lambda: decode_health(encode_json(response)),
        "receipt": lambda: ledger().issue(response),
    }
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        operations[boundary]()


def measured_day(metric, day=WINDOW.first, *, provider="APPLE", keys=None):
    """A synthetic daily DTO that uses the same origin formats as the host."""
    unit, definition, method = {
        ("steps", "APPLE"): ("count", "daily_step_total", "device_channel_selection"),
        ("steps", "GARMIN"): ("count", "daily_step_total", "published_normalized"),
        ("spo2", "APPLE"): ("percent", "mean_distinct_timestamps", "mean_distinct_timestamps"),
        ("spo2", "GOOGLE"): ("percent", "daily_average", "averagePercentage"),
        ("spo2", "GARMIN"): ("percent", "daily_average", "published_normalized"),
        ("spo2", "DEMO"): ("percent", "daily_average", "normalized"),
    }[metric, provider]
    source = {"APPLE": "HEALTH_KIT", "GARMIN": "GARMIN", "GOOGLE": "FITBIT", "DEMO": "DEMO"}[
        provider
    ]
    if keys is None:
        identifier = "00000000-0000-4000-8000-000000000001" if provider == "GOOGLE" else "1"
        keys = (f"raw.{provider.lower()}.{identifier}." + "f" * 64,)
        if provider == "DEMO":
            keys = ("projection.demo.spo2.00000000-0000-4000-8000-000000000001." + "f" * 64,)
    return Day(
        day,
        Selection(source, provider),
        12.375,
        unit,
        definition,
        f"{provider.lower()}/{metric}/{method}/1",
        None,
        evidence_for(keys),
        REF,
    )


def daily_page(metric, row):
    missing = replace(page().rows[1], unit=row.unit)
    return replace(page(), metric=metric, rows=(row, missing))


def as_coverage(response):
    return CoverageRead(
        contract_version=response.contract_version,
        metric=response.metric,
        window=response.window,
        cutoff_at=response.cutoff_at,
        scope=response.scope,
        policy=response.policy,
        coverage=response.coverage,
        ref=response.ref,
        selections=coverage_groups(response.rows),
        evidence=evidence_for(key for row in response.rows for key in row.evidence.ids),
    )


@pytest.mark.parametrize(
    "provider,false_definition",
    [
        ("APPLE", "daily_average"),
        ("GOOGLE", "mean_distinct_timestamps"),
        ("GARMIN", "mean_distinct_timestamps"),
        ("DEMO", "mean_distinct_timestamps"),
    ],
)
@pytest.mark.parametrize("coverage", [False, True])
def test_spo2_daily_and_coverage_require_provider_definition(provider, false_definition, coverage):
    row = measured_day("spo2", provider=provider)
    if provider == "GOOGLE":
        row = replace(row, selected=Selection("HEALTH_KIT", "GOOGLE"))
    valid = daily_page("spo2", row)
    wrong = daily_page("spo2", replace(row, definition=false_definition))
    if coverage:
        valid, wrong = as_coverage(valid), as_coverage(wrong)
    assert decode_health(encode_health(valid)) == valid
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        decode_health(encode_json(wrong))


def test_private_coverage_rows_exceed_ledger_balance():
    first = date.fromisoformat(WINDOW.first)
    row = page().rows[0]
    response = replace(
        page(),
        window=replace(WINDOW, until="2042-01-13"),
        cutoff_at="2042-01-14T00:00:00.000000Z",
        rows=tuple(replace(row, date=str(first + timedelta(days=i))) for i in range(7)),
        coverage=Coverage("selected_value_presence", 7, 7, 7, False, None, ()),
    )
    coverage = as_coverage(response)
    public_size = len(encode_health(coverage))
    private_size = len(encode_json(response.rows))
    assert public_size < private_size - 1
    book = ledger(response.window, byte_limit=private_size - 1)
    with pytest.raises(HealthReadError, match="^metric_input_budget$"):
        book.issue(coverage, rows=response.rows)
    assert book.failure == "metric_input_budget"


def test_private_coverage_rows_keep_independent_tree_limit():
    response = page()
    rows = (replace(response.rows[0], method_version="M" * MAX_TREE_BYTES), response.rows[1])
    book = ledger(byte_limit=1)
    with pytest.raises(HealthReadError, match="^metric_output_budget$"):
        book.issue(as_coverage(response), rows=rows)
    assert book.failure == "metric_output_budget"


@pytest.mark.parametrize("target", ["day", "group", "policy"])
@pytest.mark.parametrize("code", ["Synthetic label", "OTHER." + "A" * 16, "OTHER." + "a" * 15])
def test_health_wire_rejects_invalid_source_codes(target, code):
    row = measured_day("steps")
    if target == "policy":
        valid = daily_page("steps", row)
        valid = replace(valid, policy=replace(valid.policy, order=("FIT", "OTHER." + "a" * 16)))
        wrong = replace(valid, policy=replace(valid.policy, order=(code,)))
    else:
        valid = daily_page(
            "steps", replace(row, selected=replace(row.selected, source="OTHER." + "a" * 16))
        )
        wrong = daily_page("steps", replace(row, selected=replace(row.selected, source=code)))
        if target == "group":
            valid, wrong = as_coverage(valid), as_coverage(wrong)
    assert decode_health(encode_health(valid)) == valid
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        decode_health(encode_json(wrong))


@pytest.mark.parametrize("metric", ["resting_bpm", "hrv_ms", "steps", "spo2"])
@pytest.mark.parametrize("today", [False, True])
@pytest.mark.parametrize("defect", ["group_days", "evidence"])
def test_daily_coverage_requires_group_days_and_evidence(metric, today, defect):
    row = (
        replace(page().rows[0], unit="bpm", definition="resting_heart_rate")
        if metric == "resting_bpm"
        else page().rows[0]
        if metric == "hrv_ms"
        else measured_day(metric)
    )
    response = daily_page(metric, row)
    if today:
        response = replace(
            response,
            rows=(row, replace(row, date=response.rows[1].date)),
            cutoff_at="2042-01-07T12:00:00.000000Z",
            coverage=Coverage("selected_value_presence", 2, 1, 1, True, True, ()),
        )
    coverage = as_coverage(response)
    assert decode_health(encode_health(coverage)) == coverage
    if defect == "group_days":
        [group] = coverage.selections
        wrong = replace(coverage, selections=(replace(group, days=1),) if today else ())
    else:
        wrong = replace(coverage, evidence=EMPTY)
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        decode_health(encode_json(wrong))


@pytest.mark.parametrize("metric", ["steps", "spo2"])
@pytest.mark.parametrize("count", [64, 65])
def test_new_daily_receipts_validate_the_complete_origin_set(metric, count):
    ids = tuple(f"raw.apple.{index + 1}." + "f" * 64 for index in range(count))
    row = measured_day(metric, keys=ids)
    response = daily_page(metric, row)
    book = ledger()
    issued = book.issue(response, evidence_ids=(ids, ()))
    assert issued.rows[0].evidence == evidence_for(ids)
    assert len(issued.rows[0].evidence.ids) == 64
    assert issued.rows[0].evidence.complete == (count == 64)
    read, _ = book.lookup(issued.ref, invocation=book.invocation)
    assert set(read.evidence_ids[0]) == set(ids)

    bad_ids = ids[:-1] + ("raw.garmin.1." + "f" * 64,)
    forged = replace(row, evidence=evidence_for(bad_ids))
    if count == 65:
        assert "garmin" not in "".join(forged.evidence.ids)
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        book.issue(daily_page(metric, forged), evidence_ids=(bad_ids, ()))


@pytest.mark.parametrize("metric", ["steps", "spo2"])
def test_new_daily_exact_response_limit_includes_receipts(metric):
    first = date(2041, 12, 1)
    window = CivilWindow(first.isoformat(), (first + timedelta(days=31)).isoformat(), "UTC")
    days = tuple(
        measured_day(
            metric,
            (first + timedelta(days=day)).isoformat(),
            keys=tuple(f"raw.apple.{day * 65 + i + 1}." + "f" * 64 for i in range(65)),
        )
        for day in range(31)
    )
    response = replace(
        page(),
        metric=metric,
        window=window,
        rows=days,
        coverage=Coverage("selected_value_presence", 31, 31, 31, False, None, ()),
    )
    supplied = tuple(
        tuple(f"raw.apple.{day * 65 + i + 1}." + "f" * 64 for i in range(65)) for day in range(31)
    )
    response = replace(response, policy=replace(response.policy, order=("FIT",)))
    available = HEALTH_RESPONSE_BYTES - len(encode_health(response))
    # Each extra FIT costs six bytes; each DEMO costs seven.
    count, longer = divmod(available, 6)
    order = ("FIT",) * (1 + count - longer) + ("DEMO",) * longer
    padded = replace(response, policy=replace(response.policy, order=order))
    book = ledger(window)
    delivery = book.issue(padded, evidence_ids=supplied)
    assert len(encode_health(delivery)) == HEALTH_RESPONSE_BYTES
    over = replace(padded, policy=replace(padded.policy, order=("DEMO", *order[1:])))
    with pytest.raises(HealthReadError, match="^metric_output_budget$"):
        book.issue(over, evidence_ids=supplied)


@pytest.mark.parametrize("metric", ["steps", "spo2"])
def test_new_daily_values_reject_crossed_units_definitions_and_missing_evidence(metric):
    row = measured_day(metric)
    original = daily_page(metric, row)
    assert decode_health(encode_health(original)) == original
    for forged in (
        replace(row, unit="bpm"),
        replace(row, definition="SDNN"),
        replace(row, evidence=EMPTY),
    ):
        with pytest.raises(HealthReadError, match="^unsupported_contract$"):
            encode_health(replace(original, rows=(forged, original.rows[1])))
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        encode_health(replace(original, rows=(row, replace(original.rows[1], unit="bpm"))))


def test_new_garmin_branches_are_metric_specific():
    response = daily_page("steps", measured_day("steps", provider="GARMIN"))
    assert ledger().issue(response, validation_branches=("steps.totalSteps", None)).rows
    for branch in ("spo2.averageSpO2", "hrv-summaries.lastNightAvg"):
        with pytest.raises(HealthReadError, match="^unsupported_contract$"):
            ledger().issue(response, validation_branches=(branch, None))
    with pytest.raises(HealthReadError, match="^unsupported_contract$"):
        ledger().issue(page(), validation_branches=("steps.totalSteps", None))
