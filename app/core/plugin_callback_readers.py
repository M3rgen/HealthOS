"""Shared callback schemas for health readers, their policies and sync events."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from itertools import islice
from types import MappingProxyType
from typing import Any, cast

from app.core.plugin_byte_stream import StreamFailure
from app.core.plugin_evidence_codec import binary64
from app.core.plugin_sdk_schema import CALLBACK_OBJECTS, READER_RESULT_ITEMS
from app.core.plugin_sdk_values import (
    daily_in,
    daily_out,
    exact,
    nullable,
    plain,
    window_in,
    window_out,
)
from app.core.plugin_types import (
    ArchiveBounds,
    CandidateKey,
    DailyRead,
    DeviceCandidate,
    DeviceMerge,
    HeartRead,
    SourceAvailability,
    SourceCandidate,
    SourceSelection,
    SyncEvent,
    WorkoutRecord,
)
from app.core.plugin_wire import Json, ReplyCode
from app.core.plugin_wire_values import (
    WireError,
    decode_date,
    decode_instant,
    encode_date,
    encode_instant,
)


def _object(value: Json, schema: str) -> dict[str, Json]:
    if not isinstance(value, dict) or value.keys() != CALLBACK_OBJECTS[schema].keys():
        raise WireError()
    return value


def _sequence(value: object) -> Sequence[Json]:
    if not isinstance(value, (list, tuple)):
        raise WireError()
    return value


def _text(value: Json) -> str:
    if not isinstance(value, str):
        raise WireError()
    return value


def _texts(value: Json) -> tuple[str, ...]:
    return tuple(map(_text, _sequence(value)))


def _instant(value: Json):
    return None if value is None else decode_instant(value)


def _counts(value: Json) -> Mapping[str, int]:
    if not isinstance(value, dict) or any(
        type(item) is not int or item < 0 for item in value.values()
    ):
        raise WireError()
    return MappingProxyType(cast(dict[str, int], value))


def event_in(value: Json) -> SyncEvent:
    item = _object(value, "sync_event")
    return SyncEvent(
        _text(item["id"]), _text(item["source"]), window_in(item["window"]), _counts(item["counts"])
    )


def _key(value: Json) -> CandidateKey:
    item = _object(value, "candidate_key")
    return CandidateKey(_text(item["source"]), _text(item["provider"]), _text(item["record_id"]))


def _source(value: Json) -> SourceCandidate:
    item = _object(value, "source_candidate")
    values = item["values"]
    if not isinstance(values, dict):
        raise WireError()
    return SourceCandidate(
        _text(item["identity"]),
        _text(item["provider"]),
        _text(item["source"]),
        cast(dict, values),
        _instant(item["start_time"]),
        _instant(item["end_time"]),
    )


def _device(value: Json) -> DeviceCandidate:
    item = _object(value, "device_candidate")
    form = item["form_factor"]
    if form not in ("watch", "phone", "tablet", "other"):
        raise WireError()
    model = None if item["model"] is None else _text(item["model"])
    return DeviceCandidate(
        _key(item["identity"]),
        _text(item["name"]),
        _texts(item["previous_names"]),
        model,
        cast(Any, form),
        _instant(item["first_import"]),
        _instant(item["last_import"]),
        _instant(item["last_data"]),
        _texts(item["channels"]),
        dict(_counts(item["record_counts"])),
    )


def _as[T](value: object, kind: type[T]) -> T:
    if type(value) is not kind:
        raise WireError()
    return value


def _budget(size: int, slot: str) -> None:
    if size > READER_RESULT_ITEMS[slot]:
        raise StreamFailure(ReplyCode.SDK_PAYLOAD_BUDGET)


def _items(value: object, slot: str) -> Sequence:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray, memoryview)):
        raise WireError()
    _budget(len(value), slot)
    items = tuple(islice(value, READER_RESULT_ITEMS[slot] + 1))
    _budget(len(items), slot)
    return items


def _sequence_out(value: object, slot: str, encode: Callable[[Any], Json]) -> Json:
    items = [encode(item) for item in _items(value, slot)]
    return {"items": items} if isinstance(value, tuple) else items


def _sequence_in(value: Json, slot: str, decode: Callable[[Json], Any]) -> Any:
    if isinstance(value, dict):
        items = _sequence(_object(value, "reader_tuple")["items"])
        _budget(len(items), slot)
        return tuple(map(decode, items))
    items = _sequence(value)
    _budget(len(items), slot)
    constructor = tuple if isinstance(items, tuple) else list
    return constructor(map(decode, items))


def _number(value: Json) -> int | float:
    binary64(value)
    return cast(int | float, value)


def _daily(value: object) -> Json:
    return daily_out(_as(value, DailyRead))


def _daily_in(value: Json) -> DailyRead:
    result = daily_in(value)
    # The SDK's other daily codecs normalize to binary64. Callback results retain the input type.
    raw = _object(value, "daily")
    for day, measures in _as(raw["days"], dict).items():
        decoded = result.days[decode_date(day)]
        for metric, fields in _as(measures, dict).items():
            decoded[metric] = replace(decoded[metric], value=fields["value"])
    hours = raw["step_hours"]
    return replace(result, step_hours=hours)


def _heart(value: HeartRead) -> Json:
    _as(value, HeartRead)
    _budget(len(value.samples) + len(value.activity_windows), "heart_rate")
    return dict(
        samples=[[encode_instant(at), bpm, source] for at, bpm, source in value.samples],
        summary_source=value.summary_source,
        resolve_minutes=value.resolve_minutes,
        activity_windows=[
            [encode_instant(start), encode_instant(stop)] for start, stop in value.activity_windows
        ],
        activity_source=value.activity_source,
    )


def _workout(value: object) -> Json:
    fields = CALLBACK_OBJECTS["workout"].keys() - {"has_track?"}
    if type(value) is not dict or not fields <= value.keys() <= fields | {"has_track"}:
        raise WireError()
    return {
        **value,
        "start_time": encode_instant(value["start_time"]),
        "end_time": encode_instant(value["end_time"]),
    }


def _bounds(value: ArchiveBounds) -> Json:
    _as(value, ArchiveBounds)
    return dict(
        earliest=None if value.earliest is None else encode_date(value.earliest),
        latest=None if value.latest is None else encode_date(value.latest),
    )


def _availability(value: SourceAvailability) -> Json:
    _as(value, SourceAvailability)
    return dict(
        source=value.source,
        provider=value.provider,
        available=value.available,
        bounds=_bounds(value.bounds),
        reason=value.reason,
    )


def _wire_key(value: CandidateKey) -> Json:
    _as(value, CandidateKey)
    return dict(source=value.source, provider=value.provider, record_id=value.record_id)


def _wire_instant(value: datetime | None) -> str | None:
    return None if value is None else encode_instant(value)


def _wire_device(value: DeviceCandidate) -> Json:
    _as(value, DeviceCandidate)
    return dict(
        identity=_wire_key(value.identity),
        name=value.name,
        previous_names=list(value.previous_names),
        model=value.model,
        form_factor=value.form_factor,
        first_import=_wire_instant(value.first_import),
        last_import=_wire_instant(value.last_import),
        last_data=_wire_instant(value.last_data),
        channels=list(value.channels),
        record_counts=dict(value.record_counts),
    )


def _merge(value: DeviceMerge) -> Json:
    _as(value, DeviceMerge)
    return dict(
        primary=_wire_key(value.primary),
        members=list(map(_wire_key, value.members)),
        providers=list(value.providers),
        last_data=_wire_instant(value.last_data),
    )


def _selection(value: SourceSelection, slot: str) -> Json:
    _as(value, SourceSelection)
    _budget(len(value.selected) + len(value.secondary) + len(value.holders), slot)
    return dict(
        selected=list(map(_wire_key, value.selected)),
        secondary=list(map(_wire_key, value.secondary)),
        holders=[[_wire_key(child), _wire_key(holder)] for child, holder in value.holders],
    )


_READER_ENCODERS: dict[str, Callable[[Any], Json]] = {
    "daily": lambda value: _sequence_out(value, "daily", _daily),
    "heart_rate": _heart,
    "workouts": lambda value: _sequence_out(value, "workouts", _workout),
    "archive_bounds": _bounds,
    "devices": lambda value: _sequence_out(value, "devices", _wire_device),
    "availability": _availability,
    "merge_devices": lambda value: _sequence_out(value, "merge_devices", _merge),
    "duplicate_policy": lambda value: _selection(value, "duplicate_policy"),
    "source_match": lambda value: _selection(value, "source_match"),
}


def device_candidates_in(value: Json) -> Sequence[DeviceCandidate]:
    return _sequence_in(value, "merge_devices", _device)


def source_candidates_in(value: Json) -> Sequence[SourceCandidate]:
    return _sequence_in(value, "source_match", _source)


def device_candidates_out(value: Sequence[DeviceCandidate]) -> Json:
    return _sequence_out(value, "merge_devices", _wire_device)


def _wire_source(item: SourceCandidate) -> Json:
    return dict(
        identity=item.identity,
        provider=item.provider,
        source=item.source,
        values=plain(item.values),
        start_time=_wire_instant(item.start_time),
        end_time=_wire_instant(item.end_time),
    )


def source_candidates_out(value: Sequence[SourceCandidate]) -> Json:
    return _sequence_out(value, "source_match", _wire_source)


def event_out(value: SyncEvent) -> Json:
    return dict(
        id=value.id, source=value.source, window=window_out(value.window), counts=dict(value.counts)
    )


def _source_name(value: Json) -> str | None:
    return nullable(_text, value)


def _heart_in(value: Json) -> HeartRead:
    fields = _object(value, "heart_rate")
    _budget(
        len(_sequence(fields["samples"])) + len(_sequence(fields["activity_windows"])),
        "heart_rate",
    )
    samples = []
    for row in _sequence(fields["samples"]):
        at, bpm, source = _row(row, 3)
        samples.append((decode_instant(at), _number(bpm), _text(source)))
    windows = []
    for row in _sequence(fields["activity_windows"]):
        start, stop = _row(row, 2)
        windows.append((decode_instant(start), decode_instant(stop)))
    return HeartRead(
        samples,
        _source_name(fields["summary_source"]),
        exact(bool, fields["resolve_minutes"]),
        windows,
        _source_name(fields["activity_source"]),
    )


def _row(value: Json, size: int) -> Sequence[Json]:
    row = _sequence(value)
    if len(row) != size:
        raise WireError()
    return row


def _workout_in(value: Json) -> WorkoutRecord:
    fields = CALLBACK_OBJECTS["workout"].keys() - {"has_track?"}
    if not isinstance(value, dict) or not fields <= value.keys() <= fields | {"has_track"}:
        raise WireError()
    workout: WorkoutRecord = {
        "id": _text(value["id"]),
        "exercise_type": _source_name(value["exercise_type"]),
        "start_time": decode_instant(value["start_time"]),
        "end_time": decode_instant(value["end_time"]),
        "duration_seconds": nullable(_number, value["duration_seconds"]),
        "calories_kcal": nullable(_number, value["calories_kcal"]),
        "distance_meters": nullable(_number, value["distance_meters"]),
        "source_code": _text(value["source_code"]),
        "provider": _text(value["provider"]),
    }
    if "has_track" in value:
        workout["has_track"] = exact(bool, value["has_track"])
    return workout


def _bounds_in(value: Json) -> ArchiveBounds:
    fields = _object(value, "archive_bounds")
    return ArchiveBounds(
        nullable(decode_date, fields["earliest"]), nullable(decode_date, fields["latest"])
    )


def _availability_in(value: Json) -> SourceAvailability:
    fields = _object(value, "availability")
    reason = fields["reason"]
    if reason not in (None, "empty", "disabled", "unavailable"):
        raise WireError()
    return SourceAvailability(
        _text(fields["source"]),
        _text(fields["provider"]),
        exact(bool, fields["available"]),
        _bounds_in(fields["bounds"]),
        cast(Any, reason),
    )


def _selection_in(value: Json, slot: str) -> SourceSelection:
    fields = _object(value, "workout_selection")
    _budget(sum(len(_sequence(items)) for items in fields.values()), slot)
    holders = tuple(tuple(map(_key, _row(pair, 2))) for pair in _sequence(fields["holders"]))
    return SourceSelection(
        tuple(map(_key, _sequence(fields["selected"]))),
        tuple(map(_key, _sequence(fields["secondary"]))),
        cast(Any, holders),
    )


def _merge_in(value: Json) -> DeviceMerge:
    fields = _object(value, "device_merge")
    return DeviceMerge(
        _key(fields["primary"]),
        tuple(map(_key, _sequence(fields["members"]))),
        _texts(fields["providers"]),
        _instant(fields["last_data"]),
    )


_READER_DECODERS = {
    "daily": lambda value: _sequence_in(value, "daily", _daily_in),
    "heart_rate": _heart_in,
    "workouts": lambda value: _sequence_in(value, "workouts", _workout_in),
    "archive_bounds": _bounds_in,
    "devices": lambda value: _sequence_in(value, "devices", _device),
    "availability": _availability_in,
    "merge_devices": lambda value: _sequence_in(value, "merge_devices", _merge_in),
    "duplicate_policy": lambda value: _selection_in(value, "duplicate_policy"),
    "source_match": lambda value: _selection_in(value, "source_match"),
}


def reader_out(slot: str, value: object) -> Json:
    return _READER_ENCODERS[slot](value)


def reader_in(slot: str, value: Json) -> Any:
    return _READER_DECODERS[slot](value)
