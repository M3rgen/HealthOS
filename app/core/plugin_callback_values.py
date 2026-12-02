"""Closed callback value codecs shared across the process boundary."""

import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, cast

from app.core.plugin_byte_stream import StreamFailure
from app.core.plugin_evidence_codec import binary64
from app.core.plugin_metric_contract import PreparedResult, decode_prepared, encode_prepared
from app.core.plugin_sdk_schema import CALLBACK_OBJECTS
from app.core.plugin_sdk_values import array, exact, nullable
from app.core.plugin_types import DEFAULT_BUDGETS, ImportSummary, MetricResult
from app.core.plugin_validation import bounded_value
from app.core.plugin_wire import Json, ReplyCode
from app.core.plugin_wire_values import WireError

CALLBACK_JSON_LIMIT = DEFAULT_BUDGETS.json_output_bytes
CALL_VALUE_LIMIT = 32 * 1024 * 1024
SUMMARY_FIELDS = CALLBACK_OBJECTS["import_summary"].keys() - {"status"}


def _json(value: Any) -> Json:
    if type(value) in (dict, MappingProxyType):
        return {exact(str, key): _json(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return [_json(item) for item in value]
    if value is None or type(value) in (bool, int, float, str):
        return value
    raise WireError()


def json_reply(value: object) -> Json:
    data = bounded_value(_json(value), postgres=True)
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > CALLBACK_JSON_LIMIT:
        raise WireError()
    return data


def public_json(value: object) -> Json:
    bounded_value(value, postgres=True)
    return json_reply(value)


def http_json_needs_escape(value: object) -> bool:
    if isinstance(value, str):
        return "\0" in value
    if isinstance(value, Mapping):
        return any(
            http_json_needs_escape(key) or http_json_needs_escape(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(map(http_json_needs_escape, value))
    return False


def http_json_out(value: object, *, request: bool = False) -> str:
    bounded_value(value)
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    limit = DEFAULT_BUDGETS.json_input_bytes if request else CALLBACK_JSON_LIMIT
    if len(encoded.encode()) > limit:
        raise WireError()
    return encoded


def _unique(pairs: list[tuple[str, Json]]) -> dict[str, Json]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise WireError()
    return data


def _parse_json(text: str) -> Json:
    try:
        return json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise WireError() from None


def http_json_in(value: object, *, request: bool = False) -> Json:
    text = exact(str, value)
    limit = DEFAULT_BUDGETS.json_input_bytes if request else CALLBACK_JSON_LIMIT
    if len(text.encode()) > limit:
        raise WireError()
    return cast(Json, bounded_value(_parse_json(text)))


_HTTP_RESULT_FIELD = next(iter(CALLBACK_OBJECTS["http_json_result"]))


def http_result_out(value: object) -> Json:
    text = http_json_out(value)
    document = _parse_json(text)
    # Reserve the outer tag even when the application returns a dictionary with the same key.
    if "\\u0000" in text or isinstance(document, dict) and document.keys() == {_HTTP_RESULT_FIELD}:
        return {_HTTP_RESULT_FIELD: text}
    return document


def http_result_in(value: Json) -> Json:
    if isinstance(value, dict) and value.keys() == {_HTTP_RESULT_FIELD}:
        return http_json_in(value[_HTTP_RESULT_FIELD])
    http_json_out(value)
    return value


def selection_in(value: Json) -> Mapping[str, Json]:
    selected = dict(exact(dict, value))
    for key in ("metrics", "sources"):
        if key in selected:
            selected[key] = tuple(array(lambda item: exact(str, item), selected[key]))
    return MappingProxyType(selected)


def _metric_text(value: dict) -> str:
    spare = DEFAULT_BUDGETS.json_output_bytes
    parts = []
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    for part in encoder.iterencode(value):
        spare -= len(part.encode())
        if spare < 0:
            raise StreamFailure(ReplyCode.METRIC_OUTPUT_BUDGET)
        parts.append(part)
    return "".join(parts)


def metric_out(value: object) -> Json:
    if type(value) is PreparedResult:
        return {"kind": "prepared", "data": encode_prepared(value).decode()}
    if type(value) is MetricResult:
        raw = {name: getattr(value, name) for name in METRIC_FIELDS}
        return {"kind": "metric", "data": _metric_text(raw)}
    if not isinstance(value, dict) or any(type(key) is not str for key in value):
        raise WireError()
    tuple_fields: list[Json] = [
        name for name in ("evidence", "inputs") if type(value.get(name)) is tuple
    ]
    return {"kind": "dict", "data": _metric_text(value), "tuples": tuple_fields}


METRIC_FIELDS = CALLBACK_OBJECTS["metric_result"].keys()


def metric_in(value: Json) -> PreparedResult | MetricResult | dict:
    message = exact(dict, value)
    kind = message.get("kind")
    required = {"kind", "data", "tuples"} if kind == "dict" else {"kind", "data"}
    if message.keys() != required:
        raise WireError()
    data = exact(str, message["data"])
    if kind == "prepared":
        return decode_prepared(data)
    if len(data.encode()) > DEFAULT_BUDGETS.json_output_bytes:
        raise StreamFailure(ReplyCode.METRIC_OUTPUT_BUDGET)
    metric = exact(dict, _parse_json(data))
    if kind == "dict":
        for name in array(lambda item: exact(str, item), message["tuples"]):
            if name not in ("inputs", "evidence") or name not in metric:
                raise WireError()
            metric[name] = tuple(exact(list, metric[name]))
        return metric
    if kind != "metric" or metric.keys() != set(METRIC_FIELDS):
        raise WireError()

    def text(value: Json) -> str:
        return exact(str, value)

    numeric = metric["value"]
    if numeric is not None:
        binary64(numeric)
    return MetricResult(
        cast(int | float | None, numeric),
        text(metric["unit"]),
        text(metric["method_version"]),
        tuple(array(text, metric["evidence"])),
        nullable(text, metric["uncertainty"]),
        nullable(text, metric["missing_reason"]),
    )


def summary_in(value: object) -> ImportSummary:
    if (
        not isinstance(value, dict)
        or value.keys() != CALLBACK_OBJECTS["import_summary"].keys()
        or value["status"] not in ("complete", "partial")
        or any(
            type(value[key]) is not int or not 0 <= value[key] < (1 << 63) for key in SUMMARY_FIELDS
        )
    ):
        raise WireError()
    return cast(ImportSummary, dict(value))


def count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise WireError()
    return value
