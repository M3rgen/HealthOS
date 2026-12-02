"""Rejection codes and boundaries of the plugin projection and schema validators."""

import io
import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from app.core import plugin_validation as pv
from app.core.plugin_types import ProjectionOutput
from app.core.plugin_validation import PluginValidationError

T0 = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=5)


def output(kind: str, values: dict[str, Any], key: str = "k1", record: str = "r1"):
    return ProjectionOutput(kind, key, record, values)  # type: ignore[arg-type]


def code_of(call, *args, **kwargs) -> str:
    with pytest.raises(PluginValidationError) as caught:
        call(*args, **kwargs)
    return str(caught.value)


def test_receiver_headers_keep_only_descriptive_names_and_first_value():
    headers = [
        ("Authorization", "Bearer secret"),
        ("Session-Id", "abc"),
        ("session-id", "second"),
        ("User-Agent", "x" * 400),
    ]
    result = pv.receiver_headers(headers)
    assert set(result) == {"session-id", "user-agent"}
    assert result["session-id"] == "abc"
    assert len(result["user-agent"]) == 255


@pytest.mark.parametrize(
    ("value", "limit", "expected"),
    [
        ("abc", 3, True),
        ("abcd", 3, False),
        ("", 3, False),
        (5, 3, False),
        ("a\x00b", 9, False),
        ("a\ud800b", 9, False),
    ],
)
def test_projection_text_bounds(value, limit, expected):
    assert pv.projection_text(value, limit) is expected


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"key": ""}, "projection_identity"),
        ({"record": "x" * 513}, "projection_identity"),
        ({"kind": "bogus"}, "projection_fields"),
        ({"kind": 7}, "projection_fields"),
    ],
)
def test_projection_identity_and_kind_rejections(kwargs, code):
    values = {"start_time": T0, "value": 1, "unit": "count"}
    built = output(
        kwargs.get("kind", "steps"),
        values,
        key=kwargs.get("key", "k"),
        record=kwargs.get("record", "r"),
    )
    assert code_of(pv.validate_projection_output, built) == code


def test_projection_values_must_be_a_dictionary():
    assert code_of(pv.validate_projection_output, output("steps", [])) == "projection_fields"


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("steps", {"stage": "deep"}),
        ("steps", {"metric_type": "x"}),
        ("heart_rate", {"metrics": {}}),
        ("sleep_sessions", {"value": 1}),
        ("exercise_sessions", {"unit": "x"}),
        ("scalar_metrics", {"stage": "deep"}),
        ("not_a_field_at_all", {}),
    ],
)
def test_projection_fields_outside_the_kind_vocabulary_are_rejected(kind, extra):
    values = {"start_time": T0, "end_time": T1, "value": 1, "unit": "count", **extra}
    if kind == "not_a_field_at_all":
        values["surprise"] = 1
        kind = "steps"
    assert code_of(pv.validate_projection_output, output(kind, values)) == "projection_fields"


def test_projection_rejects_more_values_than_the_vocabulary_holds():
    values = dict.fromkeys(pv.ProjectionValues.__annotations__, 1)
    values["extra"] = 1
    assert code_of(pv.validate_projection_output, output("steps", values)) == "projection_fields"


def test_valid_step_projection_passes():
    pv.validate_projection_output(
        output("steps", {"start_time": T0, "end_time": T1, "value": 120, "unit": "count"})
    )


@pytest.mark.parametrize(
    ("kind", "values"),
    [
        ("steps", {"start_time": T0, "value": 1, "unit": "count"}),
        ("heart_rate", {"start_time": T0, "unit": "bpm"}),
        ("scalar_metrics", {"start_time": T0, "value": 1, "unit": "x"}),
        ("sleep_sessions", {"start_time": T0}),
        ("exercise_sessions", {"end_time": T1}),
        ("heart_rate_variability", {"start_time": T0, "metrics": {"sdnn_ms": 4}, "unit": "ms"}),
    ],
)
def test_projection_missing_required_fields(kind, values):
    if kind == "heart_rate_variability":
        # sdnn present: the variability path is valid without a plain value.
        pv.validate_projection_output(output(kind, {"start_time": T0, "metrics": {"sdnn_ms": 4}}))
        return
    assert code_of(pv.validate_projection_output, output(kind, values)) == "projection_required"


def test_variability_without_value_needs_dictionary_metrics():
    built = output("heart_rate_variability", {"start_time": T0, "metrics": [1]})
    assert code_of(pv.validate_projection_output, built) == "projection_summary"
    built = output("heart_rate_variability", {"start_time": T0, "metrics": {"sdnn_ms": "x"}})
    assert code_of(pv.validate_projection_output, built) == "projection_number"


def test_variability_with_value_still_checks_attached_metrics():
    built = output(
        "heart_rate_variability",
        {"start_time": T0, "value": 40, "unit": "ms", "metrics": {"sdnn_ms": float("inf")}},
    )
    assert code_of(pv.validate_projection_output, built) == "non_finite_number"


def test_projection_interval_must_not_end_before_it_starts():
    built = output("steps", {"start_time": T1, "end_time": T0, "value": 1, "unit": "count"})
    assert code_of(pv.validate_projection_output, built) == "projection_interval"


def test_projection_interval_compares_across_time_zones():
    plus_two = timezone(timedelta(hours=2))
    start = datetime(2026, 1, 1, 10, 0, tzinfo=plus_two)  # 08:00 UTC
    ok = output("steps", {"start_time": start, "end_time": T0, "value": 1, "unit": "count"})
    pv.validate_projection_output(ok)


def test_projection_unit_must_match_kind():
    built = output("steps", {"start_time": T0, "end_time": T1, "value": 1, "unit": "m"})
    assert code_of(pv.validate_projection_output, built) == "projection_unit"


@pytest.mark.parametrize(("value", "ok"), [(0, True), (100, True), (-1, False), (100.5, False)])
def test_oxygen_saturation_range(value, ok):
    built = output("oxygen_saturation", {"start_time": T0, "value": value, "unit": "percent"})
    if ok:
        pv.validate_projection_output(built)
    else:
        assert code_of(pv.validate_projection_output, built) == "projection_range"


@pytest.mark.parametrize(
    ("stage", "ok"), [("deep", True), ("night", True), ("dreaming", False), ("", False)]
)
def test_sleep_stage_vocabulary(stage, ok):
    values: dict[str, Any] = {"start_time": T0, "end_time": T1, "stage": stage}
    built = output("sleep_sessions", values)
    if ok:
        pv.validate_projection_output(built)
    else:
        assert code_of(pv.validate_projection_output, built) in {
            "projection_stage",
            "projection_string",
        }


def test_sleep_nullable_numbers_accept_none_and_others_are_range_checked():
    base = {"start_time": T0, "end_time": T1, "stage": "core"}
    pv.validate_projection_output(
        output("sleep_sessions", {**base, "duration_seconds": None, "efficiency": None})
    )
    too_big = output("sleep_sessions", {**base, "efficiency": 100000})
    assert code_of(pv.validate_projection_output, too_big) == "projection_range"


def test_exercise_session_validation_paths():
    base = {"start_time": T0, "end_time": T1, "exercise_type": "run"}
    pv.validate_projection_output(
        output(
            "exercise_sessions",
            {**base, "calories_kcal": None, "distance_meters": None, "metrics": {"a": 1}},
        )
    )
    bad_summary = output("exercise_sessions", {**base, "scalar_summary": []})
    assert code_of(pv.validate_projection_output, bad_summary) == "projection_summary"
    long_type = output("exercise_sessions", {**base, "exercise_type": "x" * 129})
    assert code_of(pv.validate_projection_output, long_type) == "projection_string"


def test_scalar_metric_nullable_value_and_unit_and_attributes():
    values = {
        "start_time": T0,
        "metric_type": "mood",
        "value": None,
        "unit": None,
        "attributes": {"tag": "a"},
    }
    pv.validate_projection_output(output("scalar_metrics", values))
    values["attributes"] = "text"
    assert code_of(pv.validate_projection_output, output("scalar_metrics", values)) == (
        "projection_summary"
    )


@pytest.mark.parametrize(
    "bad_time", [T0.replace(tzinfo=None), "2026-01-01T00:00:00Z", 12], ids=["naive", "text", "int"]
)
def test_projection_times_must_be_aware_datetimes(bad_time):
    built = output("heart_rate", {"start_time": bad_time, "value": 60, "unit": "bpm"})
    assert code_of(pv.validate_projection_output, built) == "projection_time"


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (True, "projection_number"),
        ("5", "projection_number"),
        (float("nan"), "projection_number"),
        (2**300, "projection_range"),
        (1000, "projection_range"),  # heart_rate column is (10, 3): max 9999999.999
    ],
)
def test_projection_numbers(value, code):
    if value == 1000:
        value = 10_000_000
    built = output("heart_rate", {"start_time": T0, "value": value, "unit": "bpm"})
    assert code_of(pv.validate_projection_output, built) == code


def test_projection_number_column_limit_is_inclusive_for_floats_and_ints():
    column = (6, 2)  # max 9999.99
    pv.validate_projection_number(9999.99, column)
    pv.validate_projection_number(-9999, column)
    assert code_of(pv.validate_projection_number, 10000, column) == "projection_range"
    assert code_of(pv.validate_projection_number, -10000.01, column) == "projection_range"


def test_projection_string_field_with_nul_is_rejected():
    built = output(
        "temperature", {"start_time": T0, "value": 36, "unit": "degC", "metric_type": "\x00"}
    )
    assert code_of(pv.validate_projection_output, built) == "projection_string"


def test_projection_text_width_is_per_kind_and_field():
    base = {"start_time": T0, "value": 1.5, "unit": "ml/kg/min"}
    pv.validate_projection_output(output("vo2_max", {**base, "metric_type": "x" * 64}))
    built = output("vo2_max", {**base, "metric_type": "x" * 65})
    assert code_of(pv.validate_projection_output, built) == "projection_string"


def test_projection_payload_node_budget_is_enforced():
    wide = list(range(pv.PROJECTION_NODES - 1000))
    built = output(
        "heart_rate_variability",
        {"start_time": T0, "metrics": {"sdnn_ms": 1, "a": wide, "b": wide}},
    )
    assert code_of(pv.validate_projection_output, built) == "node_limit"


def test_projection_string_with_nul_rejected_by_postgres_budget():
    built = output(
        "heart_rate_variability",
        {"start_time": T0, "metrics": {"sdnn_ms": 1, "note": "a\x00"}},
    )
    assert code_of(pv.validate_projection_output, built) == "projection_string"


# ---- bounded values -------------------------------------------------------------------------


def test_utc_timestamp_accepts_exact_form_and_rejects_everything_else():
    assert pv.utc_timestamp("2026-02-03T04:05:06Z") == datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
    for bad in ("2026-02-03T04:05:06+00:00", "2026-02-03 04:05:06Z", "2026-13-03T04:05:06Z"):
        assert code_of(pv.utc_timestamp, bad) == "invalid_utc_timestamp"


def test_value_budget_reports_node_and_byte_exhaustion_distinctly():
    with pytest.raises(PluginValidationError, match="node_limit"):
        pv.ValueBudget(nodes=1).charge(0, nodes=2)
    with pytest.raises(PluginValidationError, match="value_bytes_limit"):
        pv.ValueBudget(bytes=3).charge(4)


def test_bounded_value_depth_limit():
    value: Any = []
    for _ in range(pv.MAX_DEPTH + 1):
        value = [value]
    assert code_of(pv.bounded_value, value) == "depth_limit"
    shallow: Any = 1
    for _ in range(pv.MAX_DEPTH):
        shallow = [shallow]
    assert pv.bounded_value(shallow) == shallow


def test_bounded_value_rejects_non_string_keys_and_oversize_collections():
    assert code_of(pv.bounded_value, {1: 2}) == "invalid_json_key"
    assert code_of(pv.bounded_value, [0] * (pv.MAX_COLLECTION + 1)) == "collection_limit"


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("x" * (pv.MAX_STRING_BYTES + 1), "string_limit"),
        ("é" * (pv.MAX_STRING_BYTES // 2 + 1), "string_limit"),
        ("a\ud800", "invalid_utf8"),
        (2**300, "integer_limit"),
        (float("inf"), "non_finite_number"),
        (Decimal("NaN"), "non_finite_number"),
        (b"bytes", "non_json_value"),
        (object(), "non_json_value"),
    ],
)
def test_bounded_value_scalar_rejections(value, code):
    assert code_of(pv.bounded_value, value) == code


def test_bounded_value_allows_decimal_only_when_not_postgres_and_none_bool():
    assert pv.bounded_value([Decimal("1.5"), None, True]) == [Decimal("1.5"), None, True]
    assert code_of(pv.bounded_value, Decimal("1.5"), postgres=True) == "non_json_value"


def test_bounded_value_normalizes_decimals_in_place():
    tree = {"a": [Decimal("3"), Decimal("2.5")]}
    result = pv.bounded_value(tree, normalize_numbers=True)
    assert result == {"a": [3, Decimal("2.5")]}
    assert type(result["a"][0]) is int


def test_bounded_value_total_byte_budget():
    budget = pv.ValueBudget(nodes=100, bytes=20)
    assert code_of(pv.bounded_value, ["abcdefghij", "klmnopqrst"], budget=budget) == (
        "value_bytes_limit"
    )


def test_finite_float_rejects_overflow_and_non_finite():
    assert pv.finite_float(Decimal("1.5")) == 1.5
    assert code_of(pv.finite_float, Decimal("Infinity")) == "non_finite_number"
    assert code_of(pv.finite_float, Decimal("1e999")) == "non_finite_number"


def test_bounded_integer_and_decimal_tokens():
    assert pv.bounded_integer("-12") == -12
    assert code_of(pv.bounded_integer, "9" * 79) == "integer_limit"
    assert code_of(pv.bounded_integer, "9" * 78) == "integer_limit"  # more than 256 bits
    assert pv.bounded_decimal("1.25") == Decimal("1.25")
    assert code_of(pv.bounded_decimal, "1." + "0" * 130) == "number_token_limit"


def test_json_number_collapses_integral_decimals_but_keeps_fractions():
    assert pv.json_number(Decimal("10.0")) == 10
    assert pv.json_number(Decimal("0")) == 0
    assert pv.json_number(Decimal("0.5")) == Decimal("0.5")
    assert code_of(pv.json_number, Decimal("1e80")) == "integer_limit"
    assert code_of(pv.json_number, Decimal("Infinity")) == "non_finite_number"


def test_settings_json_values_convert_exact_decimals_and_refuse_lossy_ones():
    assert pv.settings_json_values({"a": [Decimal("0.5"), "x", 3]}) == {"a": [0.5, "x", 3]}
    assert code_of(pv.settings_json_values, Decimal("0.1000000000000000055511151231257827")) == (
        "setting_number_precision"
    )


def test_decimal_wire_round_trip_and_unrelated_objects_pass_through():
    wired = pv.encode_decimal(Decimal("1.50"))
    assert pv.decode_decimal(wired) == Decimal("1.50")
    assert pv.decode_decimal({"a": 1}) == {"a": 1}
    assert pv.decode_decimal({pv.DECIMAL_WIRE_KEY: "1", "x": 2}) == {
        pv.DECIMAL_WIRE_KEY: "1",
        "x": 2,
    }


def test_unique_object_rejects_duplicate_keys():
    assert pv.unique_object([("a", 1), ("b", 2)]) == {"a": 1, "b": 2}
    assert code_of(pv.unique_object, [("a", 1), ("a", 2)]) == "duplicate_json_key"


def test_reject_constant_blocks_nan_tokens():
    assert code_of(pv.reject_constant, "NaN") == "non_finite_number"


# ---- decode_tree (in-process decoding used by the worker) -----------------------------------


def test_decode_tree_json_numbers_and_toml_floats_are_normalized():
    assert pv.decode_tree(b'{"a": 1.0, "b": [2, 1.5]}', "json") == {
        "a": 1,
        "b": [2, Decimal("1.5")],
    }
    assert pv.decode_tree(b"x = 2.0\ny = 0.25\n", "toml") == {"x": 2, "y": Decimal("0.25")}


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b'{"a": 1, "a": 2}', "duplicate_json_key"),
        (b'{"a": NaN}', "non_finite_number"),
        (b'{"a": Infinity}', "non_finite_number"),
        (b'{"a": ' + b"9" * 90 + b"}", "integer_limit"),
        (b'{"a": 1.' + b"0" * 140 + b"}", "number_token_limit"),
    ],
)
def test_decode_tree_json_rejections(raw, code):
    assert code_of(pv.decode_tree, raw, "json") == code


# ---- decode_document (worker process) -------------------------------------------------------


def test_decode_document_round_trips_through_the_worker_including_decimals():
    value = pv.decode_document(b'{"n": 0.5, "i": 7, "s": "x"}')
    assert value == {"n": Decimal("0.5"), "i": 7, "s": "x"}
    assert pv.decode_document(b"a = 1\n", format="toml") == {"a": 1}


@pytest.mark.parametrize(
    ("raw", "kwargs", "code"),
    [
        (b"x" * 11, {"limit": 10}, "document_limit"),
        (b"{}", {"format": "yaml"}, "unsupported_format"),
        (b'{"a": 1, "a": 2}', {}, "duplicate_json_key"),
        (b"{not json", {}, "invalid_document"),
        (b"\xff\xfe", {}, "invalid_utf8"),
        (b'{"a": NaN}', {}, "non_finite_number"),
        (b"[" * 40 + b"]" * 40, {}, "depth_limit"),
    ],
)
def test_decode_document_rejections_map_to_fixed_codes(raw, kwargs, code):
    assert code_of(pv.decode_document, raw, **kwargs) == code


def test_decode_document_with_elapsed_deadline_fails_before_spawning():
    assert code_of(pv.decode_document, b"{}", deadline=0.0) == "document_deadline"


def test_decode_document_translates_worker_oserror(monkeypatch):
    def boom(*_args):
        raise OSError("no fork")

    monkeypatch.setattr(pv, "run_document_worker", boom)
    assert code_of(pv.decode_document, b"{}") == "document_worker_failed"


def test_decode_document_translates_worker_timeout(monkeypatch):
    import subprocess

    def slow(*_args):
        raise subprocess.TimeoutExpired("worker", 1)

    monkeypatch.setattr(pv, "run_document_worker", slow)
    assert code_of(pv.decode_document, b"{}") == "document_deadline"


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        ([False, "node_limit"], "node_limit"),
        ([False, "made_up_code"], "document_worker_failed"),
        ([False, 5], "document_worker_failed"),
        (["maybe", 1], "document_worker_failed"),
    ],
)
def test_decode_document_only_surfaces_known_worker_error_codes(monkeypatch, reply, code):
    monkeypatch.setattr(pv, "run_document_worker", lambda *_args: reply)
    assert code_of(pv.decode_document, b"{}") == code


def test_decode_document_fails_when_deadline_passes_after_the_worker(monkeypatch):
    monkeypatch.setattr(pv, "run_document_worker", lambda *_args: [True, {}])
    clock = iter([0.0, 0.0, 99.0])
    monkeypatch.setattr(pv.time, "monotonic", lambda: next(clock))
    assert code_of(pv.decode_document, b"{}") == "document_deadline"


def test_run_document_worker_reports_nonzero_exit(monkeypatch):
    import shutil

    failing = shutil.which("false")
    assert failing is not None
    monkeypatch.setattr(pv.sys, "executable", failing)
    with pytest.raises(PluginValidationError, match="document_worker_failed"):
        pv.run_document_worker(b"{}", "json", pv.time.monotonic() + 5)


# ---- schema vocabulary ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "kind", "expected"),
    [
        ({}, "object", True),
        ([], "array", True),
        ("s", "string", True),
        (3, "integer", True),
        (3.0, "integer", True),
        (3.5, "integer", False),
        (True, "integer", False),
        (Decimal("1"), "number", True),
        (True, "number", False),
        (False, "boolean", True),
        (None, "null", True),
        (1, "unknown-kind", False),
    ],
)
def test_matches_type(value, kind, expected):
    assert pv.matches_type(value, kind) is expected


def test_json_equality_keeps_booleans_and_numbers_apart():
    assert not pv.json_equal(True, 1)
    assert pv.json_equal(1, 1.0)
    assert pv.json_equal({"a": [1, "x"]}, {"a": [1.0, "x"]})
    assert not pv.json_equal([1], [1, 1])
    assert pv.json_equal(Decimal("1.5"), 1.5)


@pytest.mark.parametrize(
    ("schema", "value", "code"),
    [
        ({"bogus": 1}, 1, "unsupported_schema_keyword"),
        ({"$ref": "http://elsewhere/x"}, 1, "unsupported_schema_reference"),
        ({"type": "string"}, 1, "schema_type"),
        ({"type": ["string", "null"]}, 1, "schema_type"),
        ({"const": "a"}, "b", "schema_const"),
        ({"enum": ["a", "b"]}, "c", "schema_enum"),
        ({"minLength": 2}, "a", "schema_string_length"),
        ({"maxLength": 1}, "ab", "schema_string_length"),
        ({"pattern": "^[a-z]+$"}, "ab1", "schema_pattern"),
        ({"pattern": "^[a-z]+$"}, "ab\n", "schema_pattern"),
        ({"format": "date-time"}, "yesterday", "invalid_utc_timestamp"),
        ({"minimum": 3}, 2, "schema_numeric_bounds"),
        ({"maximum": 3}, 3.5, "schema_numeric_bounds"),
        ({"required": ["a"]}, {}, "schema_required"),
        ({"additionalProperties": False}, {"a": 1}, "schema_unknown_field"),
        ({"properties": {"a": {"type": "integer"}}}, {"a": "x"}, "schema_type"),
        ({"propertyNames": {"maxLength": 1}}, {"abc": 1}, "schema_string_length"),
        ({"minItems": 2}, [1], "schema_array_length"),
        ({"maxItems": 1}, [1, 2], "schema_array_length"),
        ({"uniqueItems": True}, [1, 1.0], "schema_duplicate_item"),
        ({"items": {"type": "string"}}, ["a", 1], "schema_type"),
        ({"contains": {"const": 9}}, [1, 2], "schema_contains"),
        ({"allOf": [{"type": "integer"}, {"minimum": 5}]}, 3, "schema_numeric_bounds"),
        ({"not": {"type": "integer"}}, 3, "schema_not"),
        ({"if": {"type": "integer"}, "then": {"minimum": 5}}, 3, "schema_numeric_bounds"),
        ({"if": {"type": "integer"}, "else": {"maxLength": 1}}, "ab", "schema_string_length"),
        ({"type": "number", "maximum": 1}, float("nan"), "non_finite_number"),
        ({"type": "number"}, Decimal("Infinity"), "non_finite_number"),
    ],
)
def test_schema_rejection_codes(schema, value, code):
    assert code_of(pv.validate_schema, value, schema) == code


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        ({}, object()),
        ({"type": "integer"}, 4.0),
        ({"pattern": "^[a-z]+$"}, "abc"),
        ({"pattern": "[0-9]"}, "ab1"),
        ({"format": "date-time"}, "2026-01-01T00:00:00Z"),
        ({"minimum": 0.1, "maximum": 0.3}, 0.2),
        ({"uniqueItems": True}, [True, 1]),
        ({"if": {"type": "integer"}, "then": {"minimum": 5}}, "text"),
        ({"not": {"type": "integer"}}, "x"),
        ({"contains": {"const": 2}}, [1, 2]),
        ({"additionalProperties": {"type": "integer"}}, {"a": 1}),
        ({"required": ["a"], "properties": {"a": {"enum": [1, None]}}}, {"a": None}),
    ],
)
def test_schema_accepts_valid_values(schema, value):
    pv.validate_schema(value, schema)


def test_schema_local_refs_resolve_against_the_root_definitions():
    root = {
        "$defs": {"small": {"type": "integer", "maximum": 5}},
        "properties": {"n": {"$ref": "#/$defs/small"}},
    }
    pv.validate_schema({"n": 4}, root)
    assert code_of(pv.validate_schema, {"n": 6}, root) == "schema_numeric_bounds"


def test_schema_matches_reports_boolean_without_raising():
    assert pv.schema_matches(1, {"type": "integer"}, {}) is True
    assert pv.schema_matches("x", {"type": "integer"}, {}) is False


def test_decimal_comparable_converts_floats_through_text():
    assert pv.decimal_comparable(0.1) == Decimal("0.1")
    assert pv.decimal_comparable(3) == 3


# ---- worker internals, driven in-process with the process limits neutralised ------------------


class FakeStdin:
    def __init__(self, raw: bytes):
        self.buffer = io.BytesIO(raw)


@pytest.fixture
def worker_io(monkeypatch):
    monkeypatch.setattr(pv.resource, "setrlimit", lambda *_args: None)
    monkeypatch.setattr(pv, "enforce_worker_memory_limit", lambda _limit: None)
    monkeypatch.setattr(pv, "_document_peak_bytes", lambda: 1)
    out = io.StringIO()

    def run(raw: bytes, format: str = "json"):
        monkeypatch.setattr(pv.sys, "stdin", FakeStdin(raw))
        monkeypatch.setattr(pv.sys, "argv", ["-c", "root", format])
        monkeypatch.setattr(pv.sys, "stdout", out)
        out.seek(0)
        out.truncate()
        pv.document_worker()
        return json.loads(out.getvalue(), object_hook=pv.decode_decimal)

    return run


def test_document_worker_replies_with_decoded_value_and_exact_decimals(worker_io):
    assert worker_io(b'{"a": 0.1}') == [True, {"a": Decimal("0.1")}]


@pytest.mark.parametrize(
    ("raw", "format", "reply"),
    [
        (b'{"a": 1, "a": 2}', "json", "duplicate_json_key"),
        (b"\xff", "json", "invalid_utf8"),
        (b"{bad", "json", "invalid_document"),
        (b"a = [", "toml", "invalid_document"),
        (b"x" * (pv.INDEX_BYTES + 1), "json", "document_limit"),
    ],
)
def test_document_worker_reports_each_failure_as_a_fixed_code(worker_io, raw, format, reply):
    assert worker_io(raw, format) == [False, reply]


def test_document_worker_maps_memory_and_recursion_errors(worker_io, monkeypatch):
    for error in (MemoryError, RecursionError):

        def explode(_raw, _format, error=error):
            raise error

        monkeypatch.setattr(pv, "decode_tree", explode)
        assert worker_io(b"{}") == [False, "document_worker_limit"]


def test_document_worker_rejects_a_peak_above_the_memory_budget(worker_io, monkeypatch):
    monkeypatch.setattr(pv, "_document_peak_bytes", lambda: pv.DOCUMENT_MEMORY_BYTES + 1)
    assert worker_io(b"{}") == [False, "document_worker_limit"]


def test_document_worker_stops_when_no_memory_ceiling_can_be_set(monkeypatch):
    monkeypatch.setattr(pv.resource, "setrlimit", lambda *_args: None)

    def refuse(_limit):
        raise ValueError("worker_memory_limit_unavailable")

    monkeypatch.setattr(pv, "enforce_worker_memory_limit", refuse)
    out = io.StringIO()
    monkeypatch.setattr(pv.sys, "stdout", out)
    pv.document_worker()
    assert json.loads(out.getvalue()) == [False, "document_worker_limit"]


def test_memory_ceiling_is_the_smaller_of_existing_soft_limit_and_request(monkeypatch):
    applied: list[tuple[int, int]] = []
    state = {"limit": (500, 900)}

    def get(_which):
        return state["limit"]

    def put(_which, pair):
        applied.append(pair)
        state["limit"] = pair

    monkeypatch.setattr(pv.resource, "getrlimit", get)
    monkeypatch.setattr(pv.resource, "setrlimit", put)
    pv._set_memory_ceiling(pv.resource.RLIMIT_DATA, 1000)
    assert applied == [(500, 500)]
    state["limit"] = (pv.resource.RLIM_INFINITY, pv.resource.RLIM_INFINITY)
    pv._set_memory_ceiling(pv.resource.RLIMIT_DATA, 1000)
    assert applied[-1] == (1000, 1000)


def test_memory_ceiling_reports_when_the_kernel_ignores_the_request(monkeypatch):
    monkeypatch.setattr(pv.resource, "getrlimit", lambda _which: (900, 900))
    monkeypatch.setattr(pv.resource, "setrlimit", lambda *_args: None)
    with pytest.raises(ValueError, match="worker_memory_limit_unavailable"):
        pv._set_memory_ceiling(pv.resource.RLIMIT_DATA, 100)


def test_enforce_memory_limit_falls_back_to_data_ceiling_on_macos_only(monkeypatch):
    calls: list[int] = []

    def ceiling(which, _max):
        calls.append(which)
        if which == pv.resource.RLIMIT_AS:
            raise OSError("refused")

    monkeypatch.setattr(pv, "_set_memory_ceiling", ceiling)
    monkeypatch.setattr(pv.sys, "platform", "darwin")
    pv.enforce_worker_memory_limit(10)
    assert calls == [pv.resource.RLIMIT_AS, pv.resource.RLIMIT_DATA]

    monkeypatch.setattr(pv.sys, "platform", "linux")
    with pytest.raises(OSError, match="refused"):
        pv.enforce_worker_memory_limit(10)


def test_enforce_memory_limit_tolerates_both_ceilings_being_refused_on_macos(monkeypatch):
    def refuse(*_args):
        raise ValueError("no")

    monkeypatch.setattr(pv, "_set_memory_ceiling", refuse)
    monkeypatch.setattr(pv.sys, "platform", "darwin")
    pv.enforce_worker_memory_limit(10)


def test_peak_memory_reads_linux_status_and_falls_back_to_rusage(monkeypatch, tmp_path):
    status = tmp_path / "status"
    status.write_bytes(b"Name: x\nVmHWM:\t 2048 kB\n")
    real_open = open

    def fake_open(path, *args, **kwargs):
        return real_open(status if path == "/proc/self/status" else path, *args, **kwargs)

    monkeypatch.setattr(pv.sys, "platform", "linux")
    monkeypatch.setattr("builtins.open", fake_open)
    assert pv._document_peak_bytes() == 2048 * 1024

    status.write_bytes(b"VmHWM: 5 pages\n")
    monkeypatch.setattr(
        pv.resource, "getrusage", lambda _who: type("Usage", (), {"ru_maxrss": 7})()
    )
    assert pv._document_peak_bytes() == 7 * 1024

    def missing(path, *args, **kwargs):
        raise OSError("no procfs")

    monkeypatch.setattr("builtins.open", missing)
    assert pv._document_peak_bytes() == 7 * 1024
    monkeypatch.setattr(pv.sys, "platform", "darwin")
    assert pv._document_peak_bytes() == 7


def test_run_document_worker_rejects_oversize_replies(monkeypatch):
    monkeypatch.setattr(pv, "DOCUMENT_OUTPUT_BYTES", 4)
    with pytest.raises(PluginValidationError, match="document_worker_limit"):
        pv.run_document_worker(b'{"a": "long enough"}', "json", pv.time.monotonic() + 5)
