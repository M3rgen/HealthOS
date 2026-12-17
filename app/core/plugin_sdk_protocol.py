"""Closed SDK operation vocabulary and explicit request and result schemas."""

import json
from collections.abc import Callable, Mapping
from typing import Any, cast, get_args

from app.core import plugin_evidence_codec as evidence
from app.core import plugin_health_contract as health
from app.core import plugin_metric_contract as metrics
from app.core import plugin_sdk_values as values
from app.core.plugin_sdk_schema import (
    PARSE_STATUS_FIELDS,
    SDK_OPTIONAL_REQUEST_SCHEMA,
    SDK_REQUEST_SCHEMA,
    Op,
)
from app.core.plugin_sdk_transfer import is_transfer
from app.core.plugin_sql_result import SQL_BYTES, sql_from_wire, sql_to_wire
from app.core.plugin_types import DEFAULT_BUDGETS, OperationId, ProjectionKind
from app.core.plugin_wire import Json, Payload, is_integer
from app.core.plugin_wire_values import WireError


class SdkError(RuntimeError):
    """A fixed SDK scope, transport or transaction ownership failure."""


class CheckoutUnavailable(SdkError):
    """Host checkout capacity ran out while acquiring a database connection."""

    def __init__(self) -> None:
        super().__init__("transaction_busy")


type Transform = Callable[[Any], Any]


def _string(value: object) -> str:
    return values.exact(str, value)


def _integer(value: object) -> int:
    return values.exact(int, value)


def _flag(value: object) -> bool:
    return values.exact(bool, value)


def _object(value: object) -> Payload:
    return values.exact(dict, value)


def _parse_status(value: object) -> Payload:
    return values.fields(value, tuple(PARSE_STATUS_FIELDS))


def _null(value: object) -> None:
    if value is not None:
        raise WireError()


def _ref(value: object) -> int:
    if not is_integer(value, 1):
        raise WireError()
    return cast(int, value)


def _optional(codec: Transform) -> Transform:
    return lambda value: values.nullable(codec, value)


def _many(codec: Transform) -> Transform:
    return lambda value: values.array(codec, value)


def _civil(value: object) -> health.CivilWindow:
    return evidence.read_schema(health.CivilWindow, value)


def _literal(schema: object) -> Transform:
    options = get_args(schema)
    return lambda value: _choice(value, options)


def _choice(value: object, options: tuple) -> Any:
    if type(value) is not str or value not in options:
        raise WireError()
    return value


def _payload_bytes(value: Json) -> bytes | Payload | None:
    if isinstance(value, dict) and value.keys() == {"call_body"} and value["call_body"] is True:
        return None
    if isinstance(value, dict) and is_transfer(value):
        return value
    return values.bytes_in(value)


_TEXT_MAP = _optional(values.strings)
_CIVIL = _optional(_civil)
_RECORDS = _many(values.raw_record_in)
_CODECS: dict[str, Transform] = {
    "string": _string,
    "integer": _integer,
    "boolean": _flag,
    "object": _object,
    "handle": _ref,
    "optional_handle": _optional(_ref),
    "raw_records": _RECORDS,
    "projection_kind": _literal(ProjectionKind.__value__),
    "projection_values": values.projection_in,
    "payload_body": _payload_bytes,
    "optional_text_map": _TEXT_MAP,
    "read_window": values.window_in,
    "optional_bytes": _optional(values.bytes_in),
    "json": values.plain,
    "optional_string": _optional(_string),
    "optional_civil_window": _CIVIL,
    "civil_window": _civil,
    "history_detail": _literal(metrics.HistoryDetail),
    "optional_integer": _optional(_integer),
}

_WRITE_REQUESTS = {
    (Op.TX_EXECUTE, "parameters"): values.plain,
    (Op.ARCHIVE_PAYLOAD, "body"): lambda body: (
        {"call_body": True} if body is None else values.bytes_out(body)
    ),
    (Op.ARCHIVE_PAYLOAD, "headers"): values.plain,
    (Op.ARCHIVE_RECORDS, "records"): values.plain,
    (Op.BATCH_APPEND, "records"): values.plain,
    (Op.BATCH_PROJECT, "values"): values.projection_out,
    (Op.ARCHIVE_DAILY, "window"): values.window_out,
    (Op.ARCHIVE_QUERY, "window"): values.window_out,
    (Op.HTTP_REQUEST, "body"): _optional(values.bytes_out),
    (Op.HTTP_REQUEST, "headers"): values.plain,
    (Op.HTTP_REQUEST, "json"): values.plain,
    (Op.METRICS_REFRESH, "window"): _optional(evidence.wire_data),
    (Op.METRICS_HISTORY, "window"): _optional(evidence.wire_data),
    (Op.HEALTH_DAILY, "window"): evidence.wire_data,
    (Op.HEALTH_SLEEP, "window"): evidence.wire_data,
    (Op.HEALTH_COVERAGE, "window"): evidence.wire_data,
}


def request_out(op: Op, args: Mapping[str, Any]) -> Payload:
    optional = SDK_OPTIONAL_REQUEST_SCHEMA.get(op, {})
    required = SDK_REQUEST_SCHEMA[op]
    if args.keys() - optional.keys() != required.keys():
        raise WireError()
    schema = required | optional
    return {
        key: _WRITE_REQUESTS.get((op, key), _CODECS[schema[key]])(value)
        for key, value in args.items()
    }


def request_in(op: Op, raw: object) -> dict[str, Any]:
    optional = SDK_OPTIONAL_REQUEST_SCHEMA.get(op, {})
    required = SDK_REQUEST_SCHEMA[op]
    data = values.fields(raw, tuple(required), tuple(optional))
    return {
        key: _CODECS[codec](data[key])
        for key, codec in (required | optional).items()
        if key in data
    }


def _health_write(value: health.HealthResponse) -> Json:
    return evidence.decode_json(health.encode_health(value), limit=health.HEALTH_RESPONSE_BYTES)


def _health_read(value: Json, expected: str | None) -> health.HealthResponse:
    response = health.decode_health(evidence.encode_json(value, limit=health.HEALTH_RESPONSE_BYTES))
    if expected is None and not isinstance(response, health.CoverageRead):
        raise WireError()
    if expected is not None and (
        not isinstance(response, health.Page) or response.metric != expected
    ):
        raise WireError()
    return response


def _http_write(value: Any) -> Payload:
    return {
        "status": value.status_code,
        "headers": values.plain(value.headers),
        "body": values.bytes_out(value.body),
    }


_RESULTS: dict[Op, tuple[Transform, Transform]] = {
    Op.TX_OPEN: (_ref, _ref),
    Op.TX_EXECUTE: (sql_to_wire, sql_from_wire),
    Op.BATCH_OPEN: (_ref, _ref),
    Op.BATCH_APPEND: (values.record_receipts_out, _many(values.record_receipt_in)),
    Op.REPLAY_OPEN: (_ref, _ref),
    Op.REPLAY_NEXT: (_optional(values.plain), _optional(_many(values.archived_in))),
    Op.ARCHIVE_PAYLOAD: (values.payload_receipt_out, values.payload_receipt_in),
    Op.ARCHIVE_STREAM: (values.payload_receipt_out, values.payload_receipt_in),
    Op.OPERATION_PARSE: (_parse_status, _parse_status),
    Op.IMPORT_BODY: (_object, _object),
    Op.ARCHIVE_RECORDS: (values.record_receipts_out, _many(values.record_receipt_in)),
    Op.ARCHIVE_DAILY: (_many(values.daily_out), _many(values.daily_in)),
    Op.ARCHIVE_QUERY: (values.plain, _many(_object)),
    Op.SECRETS_READ: (_optional(_string), _optional(_string)),
    Op.HTTP_REQUEST: (_http_write, values.http_in),
    Op.JOBS_ENQUEUE: (_string, lambda value: OperationId(_string(value))),
    Op.WORK_ACQUIRE: (_ref, _ref),
}


def result_out(op: Op, value: Any, args: Mapping[str, Any]) -> Json:
    if op in (Op.HEALTH_DAILY, Op.HEALTH_SLEEP, Op.HEALTH_COVERAGE):
        return _health_write(value)
    if op is Op.METRICS_HISTORY:
        return evidence.decode_json(
            metrics.encode_history(value, detail=args["detail"]), limit=metrics.HISTORY_BYTES
        )
    return _RESULTS.get(op, (_null, _null))[0](value)


def result_in(op: Op, value: Json, args: Mapping[str, Any]) -> Any:
    match op:
        case Op.HEALTH_DAILY:
            return _health_read(value, args["metric"])
        case Op.HEALTH_SLEEP:
            return _health_read(value, "sleep_sessions")
        case Op.HEALTH_COVERAGE:
            response = _health_read(value, None)
            if response.metric != args["metric"]:
                raise WireError()
            return response
        case Op.METRICS_HISTORY:
            return metrics.decode_history(
                evidence.encode_json(value, limit=metrics.HISTORY_BYTES), detail=args["detail"]
            )
        case _:
            return _RESULTS.get(op, (_null, _null))[1](value)


# Archive IDs allow UUIDs and legacy IDs of up to 128 characters including the prefix.
# A JSON-escaped control character occupies more bytes than any unescaped UTF-8 character.
ARCHIVE_RECORDS_MAX = 2000
_MAX_LEGACY_RECEIPT_ID = "legacy:" + "\x01" * (128 - len("legacy:"))
_RECORD_RECEIPT_BYTES = len(
    json.dumps(
        {"id": _MAX_LEGACY_RECEIPT_ID, "content_hash": "0" * 64, "duplicate": False},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
)
_RECORD_REPLY_BYTES = 1 + ARCHIVE_RECORDS_MAX * (_RECORD_RECEIPT_BYTES + 1)


def transfer_limit(op: Op, *, reply: bool) -> int:
    mib = 1024 * 1024
    match op, reply:
        case ((Op.ARCHIVE_RECORDS | Op.BATCH_APPEND), True):
            return _RECORD_REPLY_BYTES
        case ((Op.ARCHIVE_RECORDS | Op.BATCH_APPEND), False):
            return 17 * mib
        case ((Op.REPLAY_NEXT | Op.ARCHIVE_DAILY | Op.ARCHIVE_QUERY), True):
            return 17 * mib
        case Op.TX_EXECUTE, True:
            return SQL_BYTES
        case Op.HTTP_REQUEST, _:
            return 2 * DEFAULT_BUDGETS.http_response_bytes
        case ((Op.HEALTH_DAILY | Op.HEALTH_SLEEP | Op.HEALTH_COVERAGE | Op.METRICS_HISTORY), True):
            return health.HEALTH_RESPONSE_BYTES
        case _:
            return 256 * 1024
