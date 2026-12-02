"""SDK request and result codecs: field validation, byte chunking and per-operation limits."""

import json
from datetime import UTC, date, datetime
from types import MappingProxyType

import pytest

from app.core import plugin_sdk_protocol as protocol
from app.core import plugin_sdk_values as values
from app.core.plugin_evidence_codec import WireError as EvidenceWireError
from app.core.plugin_health_contract import HEALTH_RESPONSE_BYTES, HealthReadError
from app.core.plugin_metric_contract import MetricHistoryError
from app.core.plugin_sdk_schema import SDK_REQUEST_SCHEMA, Op
from app.core.plugin_types import (
    DailyRead,
    DailyValue,
    OperationId,
    PayloadReceipt,
    ReadWindow,
    RecordReceipt,
)
from app.core.plugin_wire_values import MAX_CHUNK, WireError, encode_bytes

REJECTIONS = (WireError, EvidenceWireError, HealthReadError, MetricHistoryError)
T0 = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
T1 = datetime(2026, 3, 5, 5, 6, 7, tzinfo=UTC)


def raises_wire(call, *args):
    with pytest.raises(REJECTIONS):
        call(*args)


# ---- value helpers --------------------------------------------------------------------------


def test_exact_array_and_nullable_are_strict_about_types():
    assert values.exact(int, 3) == 3
    for bad in (True, 3.0, "3"):
        raises_wire(values.exact, int, bad)
    assert values.array(str, ["a"]) == ["a"]
    raises_wire(values.array, str, ("a",))
    assert values.nullable(str, None) is None
    assert values.nullable(str, "x") == "x"


def test_fields_requires_the_exact_required_set_plus_listed_optionals():
    assert values.fields({"a": 1}, ("a",)) == {"a": 1}
    assert values.fields({"a": 1, "b": 2}, ("a",), ("b",)) == {"a": 1, "b": 2}
    for bad in ({}, {"b": 1}, {"a": 1, "c": 1}, [1], None):
        raises_wire(values.fields, bad, ("a",), ("b",))


def test_daily_reader_metrics_are_a_unique_nonempty_subset():
    assert values.daily_reader_metrics(["steps", "spo2"]) == ("steps", "spo2")
    for bad in ([], ["steps", "steps"], ["bogus"], [3], "steps", b"steps"):
        raises_wire(values.daily_reader_metrics, bad)
    raises_wire(values.daily_reader_metrics, ["steps"] * 50)


def test_plain_converts_mappings_and_sequences_and_refuses_other_types():
    assert values.plain(MappingProxyType({"a": (1, [2])})) == {"a": [1, [2]]}
    for bad in (b"x", {1: 2}, {"a": {1}}, object(), 1 + 2j):
        raises_wire(values.plain, bad)


def test_strings_requires_a_text_to_text_dictionary():
    assert values.strings({"a": "b"}) == {"a": "b"}
    for bad in ({"a": 1}, {1: "a"}, ["a"]):
        raises_wire(values.strings, bad)


def test_bytes_round_trip_in_full_chunks_with_a_final_short_chunk():
    for size in (0, 1, MAX_CHUNK, MAX_CHUNK + 1, 3 * MAX_CHUNK):
        data = bytes(range(256)) * (size // 256) + bytes(size % 256)
        wired = values.bytes_out(data)
        assert values.bytes_in(json.loads(json.dumps(wired))) == data
    assert values.bytes_out(b"") == []


def test_bytes_in_rejects_short_inner_chunks_empty_tails_and_bad_encodings():
    short = encode_bytes(b"x")
    full = encode_bytes(b"y" * MAX_CHUNK)
    raises_wire(values.bytes_in, [short, full])
    raises_wire(values.bytes_in, [full, encode_bytes(b"")])
    raises_wire(values.bytes_in, "text")
    raises_wire(values.bytes_in, [{"base64": "!!", "raw_len": 1}])


def test_windows_round_trip_and_reject_malformed_shapes():
    window = ReadWindow(T0, T1, "UTC", ("steps",), ("garmin",))
    wired = json.loads(json.dumps(values.window_out(window)))
    assert values.window_in(wired) == window
    for change in ({"timezone": 5}, {"metrics": "steps"}, {"metrics": [1]}, {"start": "x"}):
        raises_wire(values.window_in, {**wired, **change})
    raises_wire(values.window_in, {"start": wired["start"]})


def test_receipts_round_trip_and_validate_types():
    records = [RecordReceipt("a", "h" * 8, True), RecordReceipt("b", "h" * 8)]
    wired = values.record_receipts_out(records)
    assert [values.record_receipt_in(item) for item in wired] == records
    raises_wire(values.record_receipt_in, {"id": "a", "content_hash": "h", "duplicate": 1})
    payload = PayloadReceipt("p", "s" * 64, 12, False)
    assert values.payload_receipt_in(values.payload_receipt_out(payload)) == payload
    raises_wire(
        values.payload_receipt_in, {"id": "p", "sha256": "s", "size_bytes": True, "complete": True}
    )


def test_http_responses_decode_with_read_only_headers_and_chunked_bodies():
    body = values.bytes_out(b"payload")
    response = values.http_in({"status": 200, "headers": {"a": "b"}, "body": body})
    assert (response.status_code, response.body) == (200, b"payload")
    assert isinstance(response.headers, MappingProxyType)
    raises_wire(values.http_in, {"status": "200", "headers": {}, "body": []})
    raises_wire(values.http_in, {"status": 200, "headers": {"a": 1}, "body": []})


def test_raw_records_check_required_optional_and_typed_fields():
    record = {"key": "k", "kind": "hr", "body": "{}"}
    assert values.raw_record_in(record) == record
    with_optionals = {**record, "device": {"id": "d"}, "channel": "c", "start_time": "t"}
    assert values.raw_record_in(with_optionals) == with_optionals
    for bad in (
        {**record, "device": "d"},
        {**record, "channel": 5},
        {"key": "k"},
        {**record, "unknown": 1},
    ):
        raises_wire(values.raw_record_in, bad)
    archived = {**record, "record_id": "r", "provider": "p", "source": "s", "content_hash": "h"}
    assert values.archived_in(archived) == archived
    raises_wire(values.archived_in, record)


def test_projection_values_decode_instants_and_pass_other_fields_through():
    wired = values.projection_out(
        {"start_time": T0, "end_time": T1, "value": 3, "metrics": {"a": (1, 2)}}  # type: ignore[typeddict-item]
    )
    assert wired["metrics"] == {"a": [1, 2]}
    decoded = values.projection_in(json.loads(json.dumps(wired)))
    assert decoded["start_time"] == T0 and decoded["end_time"] == T1 and decoded["value"] == 3
    raises_wire(values.projection_in, [1])
    with pytest.raises(WireError):
        values.projection_out({"start_time": "text"})  # type: ignore[typeddict-item]


def test_daily_values_round_trip_with_definitions_and_reject_unknown_ones():
    day = date(2026, 3, 4)
    read = DailyRead(
        {
            day: {
                "hrv_ms": DailyValue(41.5, "s", "p", ("a",), "RMSSD"),
                "steps": DailyValue(None, "s", "p"),
            }
        },
        [None, 3],
    )
    wired = json.loads(json.dumps(values.daily_out(read)))
    assert values.daily_in(wired) == DailyRead(
        {
            day: {
                "hrv_ms": DailyValue(41.5, "s", "p", ("a",), "RMSSD"),
                "steps": DailyValue(None, "s", "p"),
            }
        },
        [None, 3.0],
    )
    bad_definition = json.loads(json.dumps(wired))
    bad_definition["days"]["2026-03-04"]["hrv_ms"]["definition"] = "MEDIAN"
    raises_wire(values.daily_in, bad_definition)
    wrong_metric = json.loads(json.dumps(wired))
    wrong_metric["days"]["2026-03-04"]["steps"]["definition"] = "RMSSD"
    raises_wire(values.daily_in, wrong_metric)
    raises_wire(values.daily_value_definition, "steps", 5)
    assert values.daily_value_definition("spo2", "daily_average") == "daily_average"
    raises_wire(values.daily_in, {"days": [], "step_hours": None})
    with pytest.raises(WireError):
        values.daily_out(DailyRead({day: {"steps": DailyValue(1, "s", "p", (), "RMSSD")}}))


# ---- request / result codecs ----------------------------------------------------------------


def test_every_operation_has_a_request_schema_with_known_codecs():
    assert set(SDK_REQUEST_SCHEMA) == set(Op)
    assert {codec for schema in SDK_REQUEST_SCHEMA.values() for codec in schema.values()} <= set(
        protocol._CODECS
    )


def test_request_out_and_in_round_trip_for_representative_operations():
    window = ReadWindow(T0, T1, "UTC", (), ())
    cases = [
        (Op.TX_EXECUTE, {"statement": "SELECT 1", "parameters": {"a": (1, 2)}}),
        (Op.SECRETS_READ, {"name": "token"}),
        (Op.JOBS_ENQUEUE, {"local_id": "sync", "dedupe_key": "k"}),
        (Op.ARCHIVE_QUERY, {"kind": "hr", "window": window, "limit": 5}),
        (Op.BATCH_OPEN, {"transaction": None}),
        (Op.OPERATION_PROGRESS, {"stage": "transfer", "completed": 1, "total": None}),
        (
            Op.HTTP_REQUEST,
            {
                "method": "GET",
                "url": "https://x.example",
                "headers": None,
                "body": b"abc",
                "json": None,
                "idempotency_key": None,
            },
        ),
        (
            Op.ARCHIVE_PAYLOAD,
            {"body": b"abc", "media_type": "text/plain", "channel": "c", "headers": {"a": "b"}},
        ),
        (
            Op.ARCHIVE_PAYLOAD,
            {"body": None, "media_type": "text/plain", "channel": "c", "headers": None},
        ),
        (
            Op.METRICS_HISTORY,
            {"local_id": "m", "window": None, "limit": 5, "cursor": None, "detail": "summary"},
        ),
        (Op.REPLAY_OPEN, {"kind": "hr", "since": "2026-01-01", "transaction": 3, "page_size": 10}),
    ]
    for op, args in cases:
        wired = json.loads(json.dumps(protocol.request_out(op, args)))
        decoded = protocol.request_in(op, wired)
        assert decoded.keys() == args.keys()
    payload = protocol.request_in(
        Op.ARCHIVE_PAYLOAD,
        json.loads(json.dumps(protocol.request_out(Op.ARCHIVE_PAYLOAD, cases[8][1]))),
    )
    assert payload["body"] is None


def test_request_out_requires_exactly_the_schema_fields():
    raises_wire(protocol.request_out, Op.SECRETS_READ, {})
    raises_wire(protocol.request_out, Op.SECRETS_READ, {"name": "a", "extra": 1})
    raises_wire(protocol.request_in, Op.SECRETS_READ, {"name": 5})
    raises_wire(protocol.request_in, Op.SECRETS_READ, {"name": "a", "extra": 1})
    raises_wire(protocol.request_in, Op.SECRETS_READ, "name")


@pytest.mark.parametrize(
    ("op", "args"),
    [
        (Op.BATCH_OPEN, {"transaction": 0}),
        (Op.BATCH_OPEN, {"transaction": True}),
        (Op.OPERATION_PROGRESS, {"stage": "s", "completed": True, "total": None}),
        (Op.TX_END, {"ok": 1}),
        (Op.TX_EXECUTE, {"statement": "x", "parameters": []}),
        (Op.HEALTH_DAILY, {"window": {"first": 1}, "contract_version": 1, "metric": "m"}),
        (
            Op.METRICS_HISTORY,
            {"local_id": "m", "window": None, "limit": 1, "cursor": None, "detail": "huge"},
        ),
        (Op.BATCH_PROJECT, {"kind": "nonsense", "values": {}, "record_id": "r", "key": "k"}),
        (Op.ARCHIVE_PAYLOAD, {"body": "text", "media_type": "t", "channel": "c", "headers": None}),
    ],
)
def test_request_in_rejections(op, args):
    raises_wire(protocol.request_in, op, args)


def test_payload_body_may_be_a_transfer_descriptor_or_the_call_body_marker():
    descriptor = {"stream": 1, "encoding": "bytes", "length": 9}
    args = {"body": descriptor, "media_type": "t", "channel": "c", "headers": None}
    assert protocol.request_in(Op.ARCHIVE_PAYLOAD, args)["body"] == descriptor
    marker = {**args, "body": {"call_body": True}}
    assert protocol.request_in(Op.ARCHIVE_PAYLOAD, marker)["body"] is None
    not_marker = {**args, "body": {"call_body": False}}
    raises_wire(protocol.request_in, Op.ARCHIVE_PAYLOAD, not_marker)


def test_simple_results_round_trip_and_null_results_must_be_null():
    for op, value in (
        (Op.TX_OPEN, 4),
        (Op.SECRETS_READ, "secret"),
        (Op.SECRETS_READ, None),
        (Op.JOBS_ENQUEUE, "op-1"),
        (Op.WORK_ACQUIRE, 2),
    ):
        wired = protocol.result_out(op, value, {})
        decoded = protocol.result_in(op, json.loads(json.dumps(wired)), {})
        assert decoded == (OperationId(value) if op is Op.JOBS_ENQUEUE else value)
    assert protocol.result_out(Op.TX_END, None, {}) is None
    assert protocol.result_in(Op.TX_END, None, {}) is None
    raises_wire(protocol.result_in, Op.TX_END, 1, {})
    raises_wire(protocol.result_in, Op.TX_OPEN, 0, {})


def test_record_and_payload_results_round_trip():
    receipts = [RecordReceipt("a", "h" * 8, True)]
    wired = protocol.result_out(Op.ARCHIVE_RECORDS, receipts, {})
    assert protocol.result_in(Op.ARCHIVE_RECORDS, wired, {}) == receipts
    payload = PayloadReceipt("p", "s" * 64, 3, True)
    wired = protocol.result_out(Op.ARCHIVE_PAYLOAD, payload, {})
    assert protocol.result_in(Op.ARCHIVE_PAYLOAD, wired, {}) == payload
    assert protocol.result_in(Op.REPLAY_NEXT, None, {}) is None


def test_parse_status_and_import_body_results_are_checked_objects():
    status = {
        "max_uncompressed_bytes": 1,
        "max_input_bytes": 2,
        "idle_seconds": 3,
        "progress": 0.5,
    }
    assert protocol.result_in(Op.OPERATION_PARSE, status, {}) == status
    raises_wire(protocol.result_in, Op.OPERATION_PARSE, {"max_input_bytes": 1}, {})
    assert protocol.result_in(Op.IMPORT_BODY, {"a": 1}, {}) == {"a": 1}
    raises_wire(protocol.result_in, Op.IMPORT_BODY, [], {})


def test_http_results_carry_status_headers_and_chunked_body():
    class Reply:
        status_code = 201
        headers = {"x": "y"}
        body = b"z" * (MAX_CHUNK + 1)

    wired = protocol.result_out(Op.HTTP_REQUEST, Reply(), {})
    decoded = protocol.result_in(Op.HTTP_REQUEST, json.loads(json.dumps(wired)), {})
    assert (decoded.status_code, decoded.body) == (201, Reply.body)


def test_health_results_reject_responses_for_the_wrong_query():
    raises_wire(protocol.result_in, Op.HEALTH_DAILY, {"bogus": 1}, {"metric": "steps"})
    raises_wire(protocol.result_in, Op.HEALTH_SLEEP, {"bogus": 1}, {})
    raises_wire(protocol.result_in, Op.HEALTH_COVERAGE, {"bogus": 1}, {"metric": "steps"})
    raises_wire(protocol.result_in, Op.METRICS_HISTORY, {"bogus": 1}, {"detail": "full"})


def test_transfer_limits_depend_on_operation_and_direction():
    mib = 1024 * 1024
    assert protocol.transfer_limit(Op.ARCHIVE_RECORDS, reply=False) == 17 * mib
    assert protocol.transfer_limit(Op.BATCH_APPEND, reply=False) == 17 * mib
    reply_limit = protocol.transfer_limit(Op.ARCHIVE_RECORDS, reply=True)
    assert reply_limit == protocol._RECORD_REPLY_BYTES
    assert reply_limit < 17 * mib
    for op in (Op.REPLAY_NEXT, Op.ARCHIVE_DAILY, Op.ARCHIVE_QUERY):
        assert protocol.transfer_limit(op, reply=True) == 17 * mib
        assert protocol.transfer_limit(op, reply=False) == 256 * 1024
    assert protocol.transfer_limit(Op.TX_EXECUTE, reply=True) == protocol.SQL_BYTES
    assert protocol.transfer_limit(Op.TX_EXECUTE, reply=False) == 256 * 1024
    assert protocol.transfer_limit(Op.HTTP_REQUEST, reply=True) == protocol.transfer_limit(
        Op.HTTP_REQUEST, reply=False
    )
    for op in (Op.HEALTH_DAILY, Op.HEALTH_SLEEP, Op.HEALTH_COVERAGE, Op.METRICS_HISTORY):
        assert protocol.transfer_limit(op, reply=True) == HEALTH_RESPONSE_BYTES
        assert protocol.transfer_limit(op, reply=False) == 256 * 1024
    assert protocol.transfer_limit(Op.SECRETS_READ, reply=True) == 256 * 1024


def test_checkout_unavailable_is_an_sdk_error_with_a_fixed_code():
    error = protocol.CheckoutUnavailable()
    assert isinstance(error, protocol.SdkError) and str(error) == "transaction_busy"
