"""Callback value and reader codecs: round trips and each rejection of malformed wire data."""

import dataclasses
import json
from datetime import UTC, date, datetime, timedelta
from types import MappingProxyType

import pytest

from app.core import plugin_callback_readers as readers
from app.core import plugin_callback_values as values
from app.core.plugin_byte_stream import StreamFailure
from app.core.plugin_evidence_codec import WireError as EvidenceWireError
from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    ArchiveBounds,
    CandidateKey,
    DailyRead,
    DailyValue,
    DeviceCandidate,
    DeviceMerge,
    HeartRead,
    MetricResult,
    ReadWindow,
    SourceAvailability,
    SourceCandidate,
    SourceSelection,
    SyncEvent,
)
from app.core.plugin_validation import PluginValidationError
from app.core.plugin_wire_values import WireError

T0 = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
T1 = T0 + timedelta(hours=1)


# ---- plugin_callback_values -----------------------------------------------------------------


def test_json_reply_normalizes_tuples_and_mapping_proxies():
    reply = values.json_reply({"a": (1, 2), "b": MappingProxyType({"c": None})})
    assert reply == {"a": [1, 2], "b": {"c": None}}


@pytest.mark.parametrize("bad", [object(), {1: 2}, {"a": {1, 2}}, b"x"])
def test_json_reply_rejects_non_json_values(bad):
    with pytest.raises(WireError):
        values.json_reply(bad)


def test_json_reply_rejects_nul_text_and_oversize_documents(monkeypatch):
    with pytest.raises(PluginValidationError, match="projection_string"):
        values.json_reply("a\0b")
    monkeypatch.setattr(values, "CALLBACK_JSON_LIMIT", 4)
    with pytest.raises(WireError):
        values.json_reply("abcdef")


def test_public_json_applies_the_bounds_before_normalizing():
    assert values.public_json({"a": [1, "x"]}) == {"a": [1, "x"]}
    with pytest.raises(PluginValidationError, match="non_json_value"):
        values.public_json({"a": (1, 2)})


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("plain", False),
        ("nul\0", True),
        ({"k\0": 1}, True),
        ({"k": ["fine", ("deep\0",)]}, True),
        ({"k": ["fine", ("deep",)]}, False),
        (7, False),
    ],
)
def test_http_json_needs_escape(value, expected):
    assert values.http_json_needs_escape(value) is expected


def test_http_json_out_limits_depend_on_direction(monkeypatch):
    monkeypatch.setattr(values, "CALLBACK_JSON_LIMIT", 4)
    monkeypatch.setattr(
        values, "DEFAULT_BUDGETS", dataclasses.replace(DEFAULT_BUDGETS, json_input_bytes=100)
    )
    long_text = "x" * 10
    with pytest.raises(WireError):
        values.http_json_out(long_text)
    assert values.http_json_out(long_text, request=True) == f'"{long_text}"'
    with pytest.raises(WireError):
        values.http_json_in(f'"{long_text}"')
    assert values.http_json_in(f'"{long_text}"', request=True) == long_text


def test_http_json_out_rejects_oversize_output_and_non_finite():
    big = "x" * (values.CALLBACK_JSON_LIMIT + 1)
    with pytest.raises(PluginValidationError, match="string_limit"):
        values.http_json_out(big)
    with pytest.raises(PluginValidationError, match="non_finite_number"):
        values.http_json_out(float("nan"))


def test_http_json_in_parses_bounded_text_and_rejects_malformed_forms():
    assert values.http_json_in('{"a": [1, 2]}') == {"a": [1, 2]}
    for bad in ('{"a": 1, "a": 2}', "{oops", "[" * 5000 + "]" * 5000):
        with pytest.raises((WireError, PluginValidationError)):
            values.http_json_in(bad)
    with pytest.raises(WireError):
        values.http_json_in(5)


def test_http_json_in_enforces_request_and_response_size_limits(monkeypatch):
    monkeypatch.setattr(values, "CALLBACK_JSON_LIMIT", 6)
    assert values.http_json_in('"ab"') == "ab"
    with pytest.raises(WireError):
        values.http_json_in('"abcdef"')


def test_http_result_round_trip_for_ordinary_documents():
    document = {"a": [1, 2, {"b": None}]}
    assert values.http_result_out(document) == document
    assert values.http_result_in(document) == document


def test_http_result_tags_documents_that_collide_with_the_wrapper_or_hold_nul():
    tag = values._HTTP_RESULT_FIELD
    for document in ({tag: "user data"}, {"a": "x\0y"}):
        wrapped = values.http_result_out(document)
        assert wrapped.keys() == {tag}
        assert values.http_result_in(wrapped) == document


def test_http_result_in_rejects_a_wrapper_with_non_text_payload():
    with pytest.raises(WireError):
        values.http_result_in({values._HTTP_RESULT_FIELD: 3})


def test_selection_in_converts_lists_to_tuples_and_is_read_only():
    selected = values.selection_in({"metrics": ["steps"], "sources": [], "other": 1})
    assert selected["metrics"] == ("steps",)
    assert selected["sources"] == ()
    with pytest.raises(TypeError):
        selected["x"] = 1  # type: ignore[index]
    with pytest.raises(WireError):
        values.selection_in({"metrics": ["steps", 3]})
    with pytest.raises(WireError):
        values.selection_in([])  # type: ignore[arg-type]


def metric(**overrides):
    fields = {
        "value": 1.5,
        "unit": "bpm",
        "method_version": "m1",
        "evidence": ("e1",),
        "uncertainty": None,
        "missing_reason": None,
    }
    return MetricResult(**{**fields, **overrides})


def test_metric_result_round_trip_keeps_tuple_evidence():
    result = metric(uncertainty="low")
    wired = values.metric_out(result)
    assert wired["kind"] == "metric"
    assert values.metric_in(json.loads(json.dumps(wired))) == result


def test_metric_dict_round_trip_restores_tuple_fields():
    original = {"value": 1, "evidence": ("a",), "inputs": ("b",), "extra": [1]}
    wired = values.metric_out(original)
    assert sorted(wired["tuples"]) == ["evidence", "inputs"]
    assert values.metric_in(json.loads(json.dumps(wired))) == original


def test_metric_out_rejects_non_dict_values_and_non_text_keys():
    with pytest.raises(WireError):
        values.metric_out(7)
    with pytest.raises(WireError):
        values.metric_out({1: 2})


def test_metric_out_enforces_output_budget(monkeypatch):
    monkeypatch.setattr(
        values, "DEFAULT_BUDGETS", dataclasses.replace(DEFAULT_BUDGETS, json_output_bytes=8)
    )
    with pytest.raises(StreamFailure):
        values.metric_out({"value": "x" * 50})


@pytest.mark.parametrize(
    "message",
    [
        [],
        {"kind": "metric"},
        {"kind": "dict", "data": "{}"},
        {"kind": "metric", "data": 3},
        {"kind": "mystery", "data": "{}"},
        {"kind": "metric", "data": "[]"},
        {"kind": "metric", "data": '{"value": 1}'},
        {"kind": "dict", "data": "{}", "tuples": ["bogus"]},
        {"kind": "dict", "data": "{}", "tuples": ["inputs"]},
        {"kind": "dict", "data": '{"inputs": 3}', "tuples": ["inputs"]},
    ],
)
def test_metric_in_rejects_malformed_messages(message):
    with pytest.raises(WireError):
        values.metric_in(message)


def test_metric_in_rejects_non_binary64_values_and_wrong_field_types():
    wire = values.metric_out(metric())
    body = json.loads(wire["data"])
    body["value"] = "high"
    with pytest.raises(EvidenceWireError):
        values.metric_in({"kind": "metric", "data": json.dumps(body)})
    body = json.loads(wire["data"])
    body["unit"] = 4
    with pytest.raises(WireError):
        values.metric_in({"kind": "metric", "data": json.dumps(body)})


def test_metric_in_enforces_output_budget_on_incoming_text(monkeypatch):
    monkeypatch.setattr(
        values, "DEFAULT_BUDGETS", dataclasses.replace(DEFAULT_BUDGETS, json_output_bytes=4)
    )
    with pytest.raises(StreamFailure):
        values.metric_in({"kind": "metric", "data": '{"value": 1}'})


def test_metric_in_accepts_missing_value_with_reason():
    result = metric(value=None, evidence=(), missing_reason="no data")
    assert values.metric_in(values.metric_out(result)) == result


GOOD_SUMMARY = {
    "status": "complete",
    "records": 1,
    "new": 1,
    "rows": 2,
    "skipped": 0,
    "invalid": 0,
}


def test_summary_in_accepts_the_declared_shape():
    assert values.summary_in(GOOD_SUMMARY) == GOOD_SUMMARY
    assert values.summary_in({**GOOD_SUMMARY, "status": "partial", "rows": (1 << 63) - 1})


@pytest.mark.parametrize(
    "bad",
    [
        "text",
        {**GOOD_SUMMARY, "status": "done"},
        {**GOOD_SUMMARY, "rows": -1},
        {**GOOD_SUMMARY, "rows": 1 << 63},
        {**GOOD_SUMMARY, "rows": True},
        {**GOOD_SUMMARY, "rows": 1.0},
        {k: v for k, v in GOOD_SUMMARY.items() if k != "invalid"},
        {**GOOD_SUMMARY, "extra": 1},
    ],
)
def test_summary_in_rejections(bad):
    with pytest.raises(WireError):
        values.summary_in(bad)


@pytest.mark.parametrize(
    ("raw", "ok"), [(0, True), (9, True), (-1, False), (True, False), ("1", False)]
)
def test_count(raw, ok):
    if ok:
        assert values.count(raw) == raw
    else:
        with pytest.raises(WireError):
            values.count(raw)


# ---- plugin_callback_readers ----------------------------------------------------------------


def key(n: int) -> CandidateKey:
    return CandidateKey(f"src{n}", f"prov{n}", f"rec{n}")


def wire(value):
    """Force a real JSON round trip, as the process boundary does."""
    return json.loads(json.dumps(value))


def test_sync_event_round_trip_and_rejections():
    event = SyncEvent("e1", "garmin", ReadWindow(T0, T1, "UTC", ("steps",), ("a",)), {"x": 2})
    out = readers.event_out(event)
    assert readers.event_in(wire(out)) == SyncEvent(
        "e1", "garmin", ReadWindow(T0, T1, "UTC", ("steps",), ("a",)), MappingProxyType({"x": 2})
    )
    for bad_counts in ({"x": -1}, {"x": True}, {"x": "1"}, [1]):
        with pytest.raises(WireError):
            readers.event_in({**out, "counts": bad_counts})
    with pytest.raises(WireError):
        readers.event_in({**out, "id": 4})
    with pytest.raises(WireError):
        readers.event_in({"id": "e"})
    with pytest.raises(WireError):
        readers.event_in("event")


def make_device(n: int = 1, **overrides) -> DeviceCandidate:
    fields = {
        "identity": key(n),
        "name": f"Watch {n}",
        "previous_names": ("Old",),
        "model": "M1",
        "form_factor": "watch",
        "first_import": T0,
        "last_import": T1,
        "last_data": None,
        "channels": ("hr", "steps"),
        "record_counts": {"hr": 4},
    }
    return DeviceCandidate(**{**fields, **overrides})


def test_device_candidates_round_trip_list_and_tuple_shapes():
    devices = [make_device(1), make_device(2, model=None, form_factor="phone")]
    as_list = readers.device_candidates_out(devices)
    assert isinstance(as_list, list)
    assert readers.device_candidates_in(wire(as_list)) == devices
    as_tuple = readers.device_candidates_out(tuple(devices))
    assert set(as_tuple) == {"items"}
    decoded = readers.device_candidates_in(wire(as_tuple))
    assert isinstance(decoded, tuple)
    assert list(decoded) == devices


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("form_factor", "laptop"),
        ("model", 4),
        ("name", None),
        ("previous_names", "Old"),
        ("channels", [3]),
        ("record_counts", {"hr": -1}),
        ("first_import", "yesterday"),
        ("identity", {"source": "s"}),
    ],
)
def test_device_candidate_field_rejections(field, bad):
    wired = wire(readers.device_candidates_out([make_device()]))
    wired[0][field] = bad
    with pytest.raises(WireError):
        readers.device_candidates_in(wired)


def test_sequence_decoding_rejects_non_sequences_and_bad_tuple_wrappers():
    for bad in ("text", 3, None):
        with pytest.raises(WireError):
            readers.device_candidates_in(bad)
    with pytest.raises(WireError):
        readers.device_candidates_in({"items": []} | {"more": 1})
    assert readers.device_candidates_in({"items": []}) == ()


def test_sequence_budgets_reject_oversized_results(monkeypatch):
    monkeypatch.setitem(readers.READER_RESULT_ITEMS, "merge_devices", 1)
    with pytest.raises(StreamFailure):
        readers.device_candidates_out([make_device(1), make_device(2)])
    with pytest.raises(StreamFailure):
        readers.device_candidates_in([wire(readers._wire_device(make_device()))] * 2)
    with pytest.raises(StreamFailure):
        readers.device_candidates_in({"items": [None, None]})
    with pytest.raises(WireError):
        readers.device_candidates_out("text")  # type: ignore[arg-type]


def test_items_budget_stops_at_the_limit_for_lazy_sequences(monkeypatch):
    monkeypatch.setitem(readers.READER_RESULT_ITEMS, "devices", 2)

    class Lazy:
        def __len__(self):
            return 1

        def __getitem__(self, index):
            return index

        def __iter__(self):
            return iter(range(100))

    from collections.abc import Sequence

    Sequence.register(Lazy)
    with pytest.raises(StreamFailure):
        readers._items(Lazy(), "devices")


def test_source_candidates_round_trip_and_rejections():
    candidates = [
        SourceCandidate("id1", "prov", "src", {"steps": 3, "nested": {"a": [1]}}, T0, T1),
        SourceCandidate("id2", "prov", "src", {}),
    ]
    wired = wire(readers.source_candidates_out(candidates))
    decoded = readers.source_candidates_in(wired)
    assert decoded == candidates
    wired[0]["values"] = [1]
    with pytest.raises(WireError):
        readers.source_candidates_in(wired)
    wired[0]["values"] = {}
    wired[0]["identity"] = 1
    with pytest.raises(WireError):
        readers.source_candidates_in(wired)


def selection() -> SourceSelection:
    return SourceSelection((key(1),), (key(2),), ((key(3), key(1)),))


@pytest.mark.parametrize("slot", ["duplicate_policy", "source_match"])
def test_selection_round_trip_and_rejections(slot):
    wired = wire(readers.reader_out(slot, selection()))
    assert readers.reader_in(slot, wired) == selection()
    bad = {**wired, "holders": [[wired["selected"][0]]]}
    with pytest.raises(WireError):
        readers.reader_in(slot, bad)
    with pytest.raises(WireError):
        readers.reader_in(slot, {**wired, "selected": "x"})
    with pytest.raises(WireError):
        readers.reader_in(slot, {"selected": []})
    with pytest.raises(WireError):
        readers.reader_out(slot, {"selected": []})


def test_selection_budget_counts_every_group(monkeypatch):
    monkeypatch.setitem(readers.READER_RESULT_ITEMS, "source_match", 2)
    with pytest.raises(StreamFailure):
        readers.reader_out("source_match", selection())
    wired = wire(readers._selection(selection(), "duplicate_policy"))
    with pytest.raises(StreamFailure):
        readers.reader_in("source_match", wired)


def test_device_merge_round_trip_and_rejections():
    merges = [
        DeviceMerge(key(1), (key(2), key(3)), ("p", "q"), T0),
        DeviceMerge(key(4), (), (), None),
    ]
    wired = wire(readers.reader_out("merge_devices", merges))
    assert readers.reader_in("merge_devices", wired) == merges
    wired[0]["providers"] = [1]
    with pytest.raises(WireError):
        readers.reader_in("merge_devices", wired)
    with pytest.raises(WireError):
        readers.reader_out("merge_devices", [object()])


def test_archive_bounds_and_availability_round_trip_and_rejections():
    bounds = ArchiveBounds(date(2026, 1, 2), None)
    wired = wire(readers.reader_out("archive_bounds", bounds))
    assert wired == {"earliest": "2026-01-02", "latest": None}
    assert readers.reader_in("archive_bounds", wired) == bounds
    assert readers.reader_out("archive_bounds", ArchiveBounds()) == {
        "earliest": None,
        "latest": None,
    }
    with pytest.raises(WireError):
        readers.reader_in("archive_bounds", {"earliest": "2026-1-2", "latest": None})
    with pytest.raises(WireError):
        readers.reader_out("archive_bounds", (date(2026, 1, 2), None))

    availability = SourceAvailability("src", "prov", False, bounds, "disabled")
    wired = wire(readers.reader_out("availability", availability))
    assert readers.reader_in("availability", wired) == availability
    with pytest.raises(WireError):
        readers.reader_in("availability", {**wired, "reason": "tired"})
    with pytest.raises(WireError):
        readers.reader_in("availability", {**wired, "available": 1})
    with pytest.raises(WireError):
        readers.reader_out("availability", "x")


def workout(**overrides):
    base = {
        "id": "w1",
        "exercise_type": None,
        "start_time": T0,
        "end_time": T1,
        "duration_seconds": 3600,
        "calories_kcal": None,
        "distance_meters": 1500.5,
        "source_code": "src",
        "provider": "prov",
    }
    return {**base, **overrides}


def test_workouts_round_trip_with_and_without_track_flag():
    items = [workout(), workout(id="w2", has_track=True)]
    wired = wire(readers.reader_out("workouts", items))
    assert wired[0]["start_time"] == "2026-03-04T05:06:07.000000Z"
    assert readers.reader_in("workouts", wired) == items
    as_tuple = readers.reader_out("workouts", tuple(items))
    assert isinstance(readers.reader_in("workouts", wire(as_tuple)), tuple)


@pytest.mark.parametrize(
    "mutation",
    [
        {"id": 3},
        {"duration_seconds": "long"},
        {"duration_seconds": float("1e999")},
        {"has_track": "yes"},
        {"start_time": "noon"},
        {"unexpected": 1},
        {"exercise_type": 2},
    ],
)
def test_workout_decoder_rejections(mutation):
    wired = wire(readers.reader_out("workouts", [workout()]))
    wired[0].update(mutation)
    with pytest.raises((WireError, EvidenceWireError)):
        readers.reader_in("workouts", wired)


def test_workout_encoder_rejections():
    with pytest.raises(WireError):
        readers.reader_out("workouts", [{"id": "only"}])
    with pytest.raises(WireError):
        readers.reader_out("workouts", [("not", "a", "dict")])


def test_heart_rate_round_trip_and_row_rejections():
    heart = HeartRead([(T0, 61.5, "garmin"), (T1, 70, "apple")], "garmin", True, [(T0, T1)], None)
    wired = wire(readers.reader_out("heart_rate", heart))
    assert readers.reader_in("heart_rate", wired) == heart
    for field, bad in (
        ("samples", [["x", 1, "s"]]),
        ("samples", [[wired["samples"][0][0], 1]]),
        ("samples", [[wired["samples"][0][0], "fast", "s"]]),
        ("activity_windows", [[wired["samples"][0][0]]]),
        ("resolve_minutes", 1),
        ("summary_source", 4),
        ("samples", "x"),
    ):
        with pytest.raises((WireError, EvidenceWireError)):
            readers.reader_in("heart_rate", {**wired, field: bad})
    with pytest.raises(WireError):
        readers.reader_out("heart_rate", {"samples": []})


def test_heart_rate_budget_counts_samples_and_windows(monkeypatch):
    monkeypatch.setitem(readers.READER_RESULT_ITEMS, "heart_rate", 2)
    heart = HeartRead([(T0, 60, "s"), (T1, 61, "s")], None, False, [(T0, T1)], None)
    with pytest.raises(StreamFailure):
        readers.reader_out("heart_rate", heart)
    wired = {
        "samples": [["2026-03-04T05:06:07.000000Z", 1, "s"]] * 2,
        "summary_source": None,
        "resolve_minutes": False,
        "activity_windows": [["2026-03-04T05:06:07.000000Z"] * 2],
        "activity_source": None,
    }
    with pytest.raises(StreamFailure):
        readers.reader_in("heart_rate", wired)


def test_daily_round_trip_preserves_raw_numeric_types_and_hours():
    daily = DailyRead(
        {
            date(2026, 3, 4): {
                "steps": DailyValue(8000, "src", "prov"),
                "resting_bpm": DailyValue(None, "src", "prov"),
            }
        },
        [None, 12],
    )
    wired = wire(readers.reader_out("daily", [daily]))
    decoded = readers.reader_in("daily", wired)
    assert decoded[0].days[date(2026, 3, 4)]["steps"].value == 8000
    assert type(decoded[0].days[date(2026, 3, 4)]["steps"].value) is int
    assert decoded[0].days[date(2026, 3, 4)]["resting_bpm"].value is None
    assert decoded[0].step_hours == [None, 12]
    with pytest.raises(WireError):
        readers.reader_out("daily", ["not a daily read"])
    with pytest.raises(WireError):
        readers.reader_in("daily", [{"days": 3, "step_hours": None}])


def test_reader_out_and_in_reject_unknown_slots():
    with pytest.raises(KeyError):
        readers.reader_out("telepathy", [])
    with pytest.raises(KeyError):
        readers.reader_in("telepathy", [])
