"""Canonical evidence JSON: civil windows, instants, numbers, budgets and the closed schemas."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from types import MappingProxyType
from typing import Literal

import pytest

from app.core import plugin_evidence_codec as codec
from app.core.plugin_evidence_codec import (
    CivilWindow,
    Evidence,
    WireError,
    WireValue,
)

HEX = "ab" * 32


def refused(call, *args, **kwargs) -> str:
    with pytest.raises(WireError) as caught:
        call(*args, **kwargs)
    return str(caught.value)


@pytest.mark.parametrize("text", ["2026-01-02", "2024-02-29"])
def test_parse_date_accepts_calendar_dates(text):
    assert codec.parse_date(text) == date.fromisoformat(text)


@pytest.mark.parametrize("text", ["2026-1-2", "2026-02-30", "20260102", "", 5, None])
def test_parse_date_rejections(text):
    assert refused(codec.parse_date, text) == "invalid_wire"


def window(first="2026-03-01", until="2026-03-04", tz="UTC") -> CivilWindow:
    return CivilWindow(first, until, tz)


def test_civil_interval_returns_first_and_last_midnight_in_utc():
    start, stop = codec.civil_interval(window(tz="Europe/Brussels"), days=31)
    assert start == datetime(2026, 2, 28, 23, tzinfo=UTC)
    assert stop == datetime(2026, 3, 3, 23, tzinfo=UTC)


def test_civil_interval_handles_dst_transitions_by_local_midnight():
    start, stop = codec.civil_interval(
        window("2026-03-28", "2026-03-30", "Europe/Brussels"), days=5
    )
    assert (stop - start) == timedelta(hours=47)


@pytest.mark.parametrize(
    ("first", "until", "tz", "days"),
    [
        ("2026-03-04", "2026-03-04", "UTC", 5),  # empty
        ("2026-03-05", "2026-03-04", "UTC", 5),  # reversed
        ("2026-03-01", "2026-03-09", "UTC", 5),  # too long
        ("2026-03-01", "2026-03-02", "", 5),
        ("2026-03-01", "2026-03-02", "x" * 256, 5),
        ("2026-03-01", "2026-03-02", "Mars/Olympus", 5),
        ("2026-3-1", "2026-03-02", "UTC", 5),
    ],
)
def test_civil_interval_rejections(first, until, tz, days):
    assert refused(codec.civil_interval, window(first, until, tz), days=days) == "invalid_wire"


def test_civil_interval_refuses_non_windows_and_non_text_zones():
    assert refused(codec.civil_interval, ("a", "b", "UTC"), days=3) == "invalid_wire"
    assert refused(codec.civil_interval, window(tz=5), days=3) == "invalid_wire"  # type: ignore[arg-type]


def test_civil_interval_rejects_days_that_have_not_started_in_the_zone():
    now = datetime(2026, 3, 2, 12, tzinfo=UTC)
    codec.civil_interval(window("2026-03-01", "2026-03-03"), days=5, now=now)
    assert (
        refused(codec.civil_interval, window("2026-03-01", "2026-03-05"), days=5, now=now)
        == "invalid_wire"
    )
    assert (
        refused(
            codec.civil_interval,
            window("2026-03-01", "2026-03-03"),
            days=5,
            now=datetime(2026, 3, 2, 12),
        )
        == "invalid_wire"
    )


def test_civil_interval_uses_the_utc_offset_valid_at_each_local_midnight():
    start, _stop = codec.civil_interval(
        window("2018-11-03", "2018-11-05", "America/Sao_Paulo"), days=5
    )
    assert start == datetime(2018, 11, 3, 3, tzinfo=UTC)


def test_instants_parse_and_format_in_utc_with_microseconds():
    text = "2026-03-04T05:06:07.123456Z"
    parsed = codec.parse_instant(text)
    assert parsed == datetime(2026, 3, 4, 5, 6, 7, 123456, tzinfo=UTC)
    assert codec.instant_text(parsed) == text
    plus_two = parsed.astimezone(timezone(timedelta(hours=2)))
    assert codec.instant_text(plus_two) == text
    assert codec.instant_us(plus_two) == codec.instant_us(parsed)
    assert codec.instant_us(datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)) == 1_000_000


@pytest.mark.parametrize(
    "bad", ["2026-03-04T05:06:07Z", "2026-03-04 05:06:07.123456Z", "2026-13-04T05:06:07.000000Z", 5]
)
def test_parse_instant_rejections(bad):
    assert refused(codec.parse_instant, bad) == "invalid_wire"


def test_naive_datetimes_are_refused():
    naive = datetime(2026, 1, 1)
    assert refused(codec.instant_text, naive) == "invalid_wire"
    assert refused(codec.instant_us, naive) == "invalid_wire"


def test_utf8_refuses_nul_and_unpaired_surrogates():
    assert codec.utf8("é") == b"\xc3\xa9"
    assert refused(codec.utf8, "a\0") == "invalid_wire"
    assert refused(codec.utf8, "\ud800") == "invalid_wire"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(3, 3.0), (-0.0, 0.0), (2**53, float(2**53)), (1.5, 1.5)],
)
def test_binary64_normalizes_exact_numbers(value, expected):
    assert codec.binary64(value) == expected


def test_binary64_keeps_signed_zero_only_on_request():
    import math

    assert math.copysign(1, codec.binary64(-0.0)) == 1
    assert math.copysign(1, codec.binary64(-0.0, signed_zero=True)) == -1


@pytest.mark.parametrize("value", [2**53 + 1, float("nan"), float("inf"), True, "1", None, 10**30])
def test_binary64_rejections(value):
    assert refused(codec.binary64, value) == "invalid_wire"


def test_number_atom_is_a_big_endian_hex_of_the_double():
    assert codec.number_atom(None) is None
    assert codec.number_atom(1) == ("f", "3ff0000000000000")
    assert codec.number_atom(1) == codec.number_atom(1.0)
    assert codec.number_atom(0) == codec.number_atom(-0.0)


# ---- tree walking and canonical JSON --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Leaf(WireValue):
    name: str
    tags: tuple[str, ...]
    extra: object = None


def test_wire_data_converts_dtos_tuples_and_mappings_to_plain_json():
    leaf = Leaf("n", ["a", "b"], MappingProxyType({"k": (1, 2.5, None, True, False)}))
    assert codec.wire_data(leaf) == {
        "name": "n",
        "tags": ["a", "b"],
        "extra": {"k": [1, 2.5, None, True, False]},
    }
    assert isinstance(leaf.tags, tuple)
    assert isinstance(leaf.extra, MappingProxyType)


@pytest.mark.parametrize(
    "bad",
    [{1: "x"}, {"k": b"bytes"}, [object()], float("nan"), 2**70, {"a\0": 1}, "x\0", {"k": {1, 2}}],
)
def test_wire_data_rejects_unrepresentable_values(bad):
    assert refused(codec.wire_data, bad) in {"invalid_wire", "metric_output_budget"}


def test_wire_data_budgets_for_depth_nodes_and_bytes():
    deep = []
    for _ in range(codec.MAX_DEPTH + 2):
        deep = [deep]
    assert refused(codec.wire_data, deep) == "metric_output_budget"
    assert refused(codec.wire_data, [0] * 100, limit=50) == "metric_output_budget"
    assert refused(codec.wire_data, "x" * 100, limit=50) == "metric_output_budget"
    assert refused(codec.wire_data, {"k": "v"}, limit=3) == "metric_output_budget"
    assert refused(codec.wire_data, [True, False, None], limit=6) == "metric_output_budget"
    assert refused(codec.wire_data, 123456, limit=3) == "metric_output_budget"
    assert refused(codec.wire_data, 1.2345678, limit=3) == "metric_output_budget"
    assert refused(codec.wire_data, {"key": 1}, limit=5) == "metric_output_budget"


def test_node_budget_is_enforced(monkeypatch):
    monkeypatch.setattr(codec, "MAX_NODES", 5)
    assert refused(codec.wire_data, [1] * 10) == "metric_output_budget"


def test_encode_json_is_canonical_and_bounded():
    assert (
        codec.encode_json({"b": 1, "a": [True, None, "é"]})
        == '{"a":[true,null,"é"],"b":1}'.encode()
    )
    assert codec.encode_json({"a": 1, "b": 2}) == codec.encode_json({"b": 2, "a": 1})
    assert refused(codec.encode_json, {"a": "x" * 40}, limit=20) == "metric_output_budget"


def test_decode_json_round_trips_text_and_bytes():
    data = {"a": [1, 2, {"b": "c"}], "n": None, "t": True, "f": 1.5}
    encoded = codec.encode_json(data)
    assert codec.decode_json(encoded) == data
    assert codec.decode_json(encoded.decode()) == data


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b'{"a":1,"a":2}', "invalid_wire"),
        (b"NaN", "invalid_wire"),
        (b"[1e999]", "invalid_wire"),
        (b"1" * 22, "invalid_wire"),
        (b"\xff", "invalid_wire"),
        (b"{bad", "invalid_wire"),
        (b"[" * 100000, "invalid_wire"),
        ("nul\0", "invalid_wire"),
        (b'"too long for the limit"', "metric_output_budget"),
        ("too long for the limit", "metric_output_budget"),
    ],
)
def test_decode_json_rejections(raw, code):
    assert (
        refused(codec.decode_json, raw, limit=20 if "limit" in str(raw) else codec.MAX_TREE_BYTES)
        == code
    )


def test_decode_json_limit_is_checked_on_encoded_bytes_after_text_conversion():
    # "é" is one character but two bytes: the text length check alone would let it through.
    assert refused(codec.decode_json, '"éé"', limit=4) == "metric_output_budget"


def test_digests_are_domain_separated_and_order_insensitive_for_objects():
    a = codec.canonical_digest("set", {"x": 1, "y": 2})
    assert a == codec.canonical_digest("set", {"y": 2, "x": 1})
    assert a != codec.canonical_digest("raw", {"x": 1, "y": 2})
    assert len(a) == 64
    assert codec.window_key(1, 2, "UTC") != codec.window_key(1, 2, "Europe/Brussels")
    assert codec.window_key(1, 2, "UTC") == codec.canonical_digest("window", (1, 2, "UTC"))


def test_sorted_unique_orders_by_utf8_bytes():
    assert codec.sorted_unique(["b", "a", "b", "é", "z"]) == ("a", "b", "z", "é")


# ---- evidence -------------------------------------------------------------------------------


def evidence_id(n: int, family: str = "raw.garmin.hr") -> str:
    return f"{family}.{n:064x}"


def test_evidence_for_sorts_deduplicates_and_summarizes():
    ids = [evidence_id(2), evidence_id(1), evidence_id(2)]
    evidence = codec.evidence_for(ids)
    assert evidence.ids == (evidence_id(1), evidence_id(2))
    assert (evidence.count, evidence.complete) == (2, True)
    assert evidence.digest == codec.canonical_digest("set", evidence.ids)


def test_evidence_for_samples_beyond_the_id_cap():
    evidence = codec.evidence_for(evidence_id(n) for n in range(codec.MAX_EVIDENCE_IDS + 5))
    assert len(evidence.ids) == codec.MAX_EVIDENCE_IDS
    assert evidence.count == codec.MAX_EVIDENCE_IDS + 5
    assert evidence.complete is False
    codec.check_evidence(evidence)


@pytest.mark.parametrize(
    "bad",
    [
        "raw.garmin.hr." + "g" * 64,
        "raw.fitbit.hr." + "a" * 64,
        "raw.garmin.hr." + "a" * 63,
        "reader." + "a" * 64 + "x",
        "x" * 256,
        5,
    ],
)
def test_evidence_for_rejects_malformed_ids(bad):
    assert refused(codec.evidence_for, [bad]) == "invalid_wire"


def test_evidence_for_accepts_each_documented_family():
    for family in ("projection.garmin.heart_rate.hr", "declared", "reader", "raw.apple.x-y"):
        codec.evidence_for([f"{family}.{HEX}"])


def test_evidence_for_budget(monkeypatch):
    monkeypatch.setattr(codec, "MAX_TREE_BYTES", 10)
    assert refused(codec.evidence_for, [evidence_id(1)]) == "metric_output_budget"


def test_check_evidence_detects_every_inconsistency():
    good = codec.evidence_for([evidence_id(1), evidence_id(2)])
    codec.check_evidence(good)
    for broken in (
        Evidence(good.ids, good.count, "z" * 64, True),
        Evidence(good.ids, good.count + 1, good.digest, True),
        Evidence(good.ids, good.count, good.digest, False),
        Evidence(tuple(reversed(good.ids)), good.count, good.digest, True),
        Evidence(good.ids, good.count, "0" * 64, True),
    ):
        assert refused(codec.check_evidence, broken) == "invalid_wire"


# ---- schema reader --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Pair[T](WireValue):
    left: T
    right: int


@dataclass(frozen=True, slots=True)
class Holder(WireValue):
    mode: Literal["a", "b"]
    amount: float
    names: tuple[str, ...]
    fixed: tuple[int, str]
    index: "dict[str, int] | None"
    pair: Pair[str]
    choice: int | str


GOOD = {
    "mode": "a",
    "amount": 3,
    "names": ["x", "y"],
    "fixed": [1, "z"],
    "index": None,
    "pair": {"left": "l", "right": 4},
    "choice": "text",
}


def test_read_schema_builds_nested_dtos_and_normalizes_numbers():
    holder = codec.read_schema(Holder, GOOD)
    assert holder.amount == 3.0 and type(holder.amount) is float
    assert holder.names == ("x", "y") and holder.fixed == (1, "z")
    assert holder.pair == Pair("l", 4)
    assert holder.choice == "text"


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "c"},
        {"amount": "3"},
        {"names": "xy"},
        {"names": [1]},
        {"fixed": [1]},
        {"fixed": ["1", 1]},
        {"pair": {"left": 5, "right": 4}},
        {"pair": {"left": "l"}},
        {"pair": {"left": "l", "right": True}},
        {"choice": 1.5},
        {"extra": 1},
    ],
)
def test_read_schema_rejections(change):
    assert refused(codec.read_schema, Holder, {**GOOD, **change}) == "invalid_wire"


def test_read_schema_requires_exact_field_sets_and_dict_inputs():
    missing = {key: value for key, value in GOOD.items() if key != "choice"}
    assert refused(codec.read_schema, Holder, missing) == "invalid_wire"
    assert refused(codec.read_schema, Holder, [GOOD]) == "invalid_wire"


def test_read_schema_handles_mappings_and_union_with_none():
    from collections.abc import Mapping

    result = codec.read_schema(Mapping[str, int], {"a": 1})
    assert isinstance(result, MappingProxyType) and result["a"] == 1
    assert refused(codec.read_schema, Mapping[str, int], {"a": "x"}) == "invalid_wire"
    assert codec.read_schema(int | None, None) is None
    assert codec.read_schema(int | None, 4) == 4
    assert refused(codec.read_schema, int | None, "4") == "invalid_wire"


def test_read_schema_primitives_are_exact_types():
    assert codec.read_schema(str, "x") == "x"
    assert refused(codec.read_schema, int, True) == "invalid_wire"
    assert refused(codec.read_schema, str, 1) == "invalid_wire"
    assert codec.read_schema(Literal[1], 1) == 1
    assert refused(codec.read_schema, Literal[1], True) == "invalid_wire"
    assert codec.read_schema(float, 2**52) == float(2**52)
    assert codec.read_schema(tuple[int, ...], [1, 2]) == (1, 2)
    assert refused(codec.read_schema, tuple[int, ...], (1, 2)) == "invalid_wire"


def test_wire_value_copies_mutable_containers_on_construction():
    source = {"k": 1}
    names = ["a"]
    leaf = Leaf("n", names, source)
    names.append("b")
    source["k"] = 2
    assert leaf.tags == ("a",)
    assert leaf.extra["k"] == 1
