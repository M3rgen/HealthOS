"""Field codecs shared by the host broker and the worker SDK."""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from itertools import islice
from types import MappingProxyType
from typing import Any, cast

from app.core import plugin_evidence_codec as evidence
from app.core.plugin_http_types import Response
from app.core.plugin_types import (
    DAILY_READER_METRICS,
    ArchivedRecord,
    DailyRead,
    DailyReaderMetric,
    DailyValue,
    DailyValueDefinition,
    PayloadReceipt,
    ProjectionValues,
    RawRecord,
    ReadWindow,
    RecordReceipt,
)
from app.core.plugin_wire import Json, Payload
from app.core.plugin_wire_values import (
    MAX_CHUNK,
    WireError,
    decode_bytes,
    decode_date,
    decode_instant,
    encode_bytes,
    encode_date,
    encode_instant,
)


def daily_reader_metrics(value: object) -> tuple[DailyReaderMetric, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise WireError()
    maximum = len(DAILY_READER_METRICS)
    result = tuple(islice(value, maximum + 1))
    if not 1 <= len(result) <= maximum or any(
        type(item) is not str or item not in DAILY_READER_METRICS for item in result
    ):
        raise WireError()
    if len(set(result)) != len(result):
        raise WireError()
    return result


def fields(value: object, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> Payload:
    if not isinstance(value, dict) or set(value) - set(optional) != set(required):
        raise WireError()
    return value


def exact[T](schema: type[T], value: object) -> T:
    if type(value) is not schema:
        raise WireError()
    return value


def array[T](decode: Callable[[Any], T], value: object) -> list[T]:
    return [decode(item) for item in exact(list, value)]


def nullable[T](decode: Callable[[Any], T], value: object) -> T | None:
    return None if value is None else decode(value)


def plain(value: Any) -> Json:
    if isinstance(value, Mapping):
        return {exact(str, key): plain(child) for key, child in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(item) for item in value]
    if value is None or type(value) in (str, int, float, bool):
        return value
    raise WireError()


def frozen(value: Json) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: frozen(child) for key, child in value.items()})
    if isinstance(value, list):
        return tuple(frozen(item) for item in value)
    return value


def strings(raw: object) -> dict[str, str]:
    return {exact(str, key): exact(str, value) for key, value in exact(dict, raw).items()}


def bytes_out(body: bytes) -> list[Json]:
    return [
        cast(Json, encode_bytes(body[start : start + MAX_CHUNK]))
        for start in range(0, len(body), MAX_CHUNK)
    ]


def bytes_in(raw: object) -> bytes:
    chunks = array(decode_bytes, raw)
    if any(len(chunk) != MAX_CHUNK for chunk in chunks[:-1]) or chunks and not chunks[-1]:
        raise WireError()
    return b"".join(chunks)


def window_out(window: ReadWindow) -> Payload:
    return {
        "start": encode_instant(window.start),
        "stop": encode_instant(window.stop),
        "timezone": window.timezone,
        "metrics": list(window.metrics),
        "sources": list(window.sources),
    }


def window_in(value: object) -> ReadWindow:
    data = fields(value, ("start", "stop", "timezone", "metrics", "sources"))
    return ReadWindow(
        decode_instant(data["start"]),
        decode_instant(data["stop"]),
        exact(str, data["timezone"]),
        tuple(array(lambda item: exact(str, item), data["metrics"])),
        tuple(array(lambda item: exact(str, item), data["sources"])),
    )


def limit_daily_reads(
    rows: Sequence[DailyRead], metrics: tuple[DailyReaderMetric, ...]
) -> list[DailyRead]:
    allowed = frozenset(metrics)
    allow_hours = "steps" in allowed
    return [
        row
        if (allow_hours or row.step_hours is None)
        and all(cells.keys() <= allowed for cells in row.days.values())
        else DailyRead(
            {
                day: {key: cell for key, cell in cells.items() if key in allowed}
                for day, cells in row.days.items()
            },
            row.step_hours if allow_hours else None,
        )
        for row in rows
    ]


_DAILY_VALUE_DEFINITIONS: dict[str, tuple[DailyValueDefinition, ...]] = {
    "hrv_ms": ("RMSSD", "SDNN"),
    "spo2": ("daily_average", "mean_distinct_timestamps"),
}


def daily_value_definition(metric: str, value: object) -> DailyValueDefinition:
    if type(value) is not str or value not in _DAILY_VALUE_DEFINITIONS.get(metric, ()):
        raise WireError()
    return cast(DailyValueDefinition, value)


def _daily_value_out(metric: str, item: DailyValue) -> Payload:
    result: Payload = {
        "value": item.value,
        "source": item.source,
        "provider": item.provider,
        "sleep_assumptions": list(item.sleep_assumptions),
    }
    if item.definition is not None:
        result["definition"] = daily_value_definition(metric, item.definition)
    return result


def daily_out(value: DailyRead) -> Payload:
    return {
        "days": {
            encode_date(day): {key: _daily_value_out(key, item) for key, item in items.items()}
            for day, items in value.days.items()
        },
        "step_hours": plain(value.step_hours),
    }


def daily_value_in(metric: str, value: object) -> DailyValue:
    raw = fields(value, ("value", "source", "provider", "sleep_assumptions"), ("definition",))
    return DailyValue(
        nullable(evidence.binary64, raw["value"]),
        exact(str, raw["source"]),
        exact(str, raw["provider"]),
        tuple(array(lambda item: exact(str, item), raw["sleep_assumptions"])),
        daily_value_definition(metric, raw["definition"]) if "definition" in raw else None,
    )


def daily_in(value: object) -> DailyRead:
    raw = fields(value, ("days", "step_hours"))
    days = {
        decode_date(day): {
            key: daily_value_in(key, item) for key, item in exact(dict, values).items()
        }
        for day, values in exact(dict, raw["days"]).items()
    }
    return DailyRead(
        days,
        nullable(
            lambda items: array(lambda n: nullable(evidence.binary64, n), items), raw["step_hours"]
        ),
    )


def record_receipt_in(value: object) -> RecordReceipt:
    raw = fields(value, ("id", "content_hash", "duplicate"))
    return RecordReceipt(
        exact(str, raw["id"]), exact(str, raw["content_hash"]), exact(bool, raw["duplicate"])
    )


def record_receipts_out(value: Sequence[RecordReceipt]) -> list[Json]:
    return [
        {"id": row.id, "content_hash": row.content_hash, "duplicate": row.duplicate}
        for row in value
    ]


def payload_receipt_in(value: object) -> PayloadReceipt:
    raw = fields(value, ("id", "sha256", "size_bytes", "complete"))
    return PayloadReceipt(
        exact(str, raw["id"]),
        exact(str, raw["sha256"]),
        exact(int, raw["size_bytes"]),
        exact(bool, raw["complete"]),
    )


def payload_receipt_out(value: PayloadReceipt) -> Payload:
    return {
        "id": value.id,
        "sha256": value.sha256,
        "size_bytes": value.size_bytes,
        "complete": value.complete,
    }


def http_in(value: object) -> Response:
    raw = fields(value, ("status", "headers", "body"))
    return Response(
        exact(int, raw["status"]), MappingProxyType(strings(raw["headers"])), bytes_in(raw["body"])
    )


def raw_record_in(value: object, *, archived: bool = False) -> RawRecord:
    extra = ("record_id", "provider", "source", "content_hash") if archived else ()
    optional = (
        "payload_id",
        "channel",
        "source_name",
        "device",
        "start_time",
        "end_time",
        "source_timezone",
    )
    data = fields(value, ("key", "kind", "body", *extra), optional)
    for name in ("key", "kind", *extra, *optional):
        if name in data:
            exact(dict if name == "device" else str, data[name])
    return cast(RawRecord, data)


def archived_in(value: object) -> ArchivedRecord:
    return cast(ArchivedRecord, raw_record_in(value, archived=True))


def projection_out(value: ProjectionValues) -> Payload:
    return {
        key: encode_instant(exact(datetime, item))
        if key in ("start_time", "end_time")
        else plain(item)
        for key, item in value.items()
    }


def projection_in(value: object) -> ProjectionValues:
    # The projection writer owns the exact shape and value rules for each kind.
    raw = exact(dict, value)
    return cast(
        ProjectionValues,
        {
            key: decode_instant(item) if key in ("start_time", "end_time") else item
            for key, item in raw.items()
        },
    )
