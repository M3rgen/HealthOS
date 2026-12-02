"""Records of a Health Auto Export (iOS app) REST API request body.

A UTF-8 document contains a data object with metric points and workouts. The parser
returns one raw record per point or workout, counts unsupported sections in skipped,
and counts malformed items in invalid. The caller retains the original request bytes.
Duplicate keys, unpaired Unicode surrogates, non-finite numbers and malformed JSON are refused.

A metric identity includes its type, aggregation header, timestamps, source and text
stage. A running total can change its quantity and body digest while keeping its key.
"""

from __future__ import annotations

import json
import math
import re
from codecs import BOM_UTF8
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .records import (
    HAE,
    HAE_METRIC,
    HAE_WORKOUT,
    AppleRecord,
    identity_key,
    parse_apple_date,
)

AGGREGATION_HEADER = "automation-aggregation"
_START_FIELDS = ("start", "startDate", "sleepStart", "inBedStart", "date")
_END_FIELDS = ("end", "endDate", "sleepEnd", "inBedEnd")


class HaeFormatError(ValueError):
    """The body is not a Health Auto Export JSON payload."""


@dataclass
class HaeResult:
    records: list[AppleRecord]
    counts: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    invalid: int = 0


def _first_date(point: Mapping[str, Any], names: tuple[str, ...]) -> datetime | None:
    """The first of the named fields that holds an Apple timestamp."""
    for name in names:
        parsed = parse_apple_date(point.get(name))
        if parsed is not None:
            return parsed
    return None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _header(headers: Mapping[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


_UNSTORABLE_TEXT = re.compile(r"[\x00\ud800-\udfff]")


def _check_text(value: object) -> None:
    # json.loads combines valid surrogate pairs. A remaining surrogate has no UTF-8
    # encoding for the canonical record hash. PostgreSQL cannot store a decoded NUL.
    # Nested objects already ran their hook.
    if isinstance(value, str) and _UNSTORABLE_TEXT.search(value):
        raise HaeFormatError("Health Auto Export body is not valid JSON (unicode)")
    if isinstance(value, list):
        for item in value:
            _check_text(item)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise HaeFormatError("Health Auto Export body is not valid JSON (duplicate_key)")
        _check_text(key)
        _check_text(value)
        result[key] = value
    return result


def _finite_number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise HaeFormatError("Health Auto Export body is not valid JSON (constant)")
    return value


def _load(body: bytes) -> dict[str, Any]:
    if b"\x00" in body:
        raise HaeFormatError("Health Auto Export body is not UTF-8 JSON")
    # Preserve acceptance of a UTF-8 BOM while decoding the body only once.
    encoded = memoryview(body)[len(BOM_UTF8) :] if body.startswith(BOM_UTF8) else body
    try:
        document = str(encoded, "utf-8")
    except UnicodeDecodeError:
        raise HaeFormatError("Health Auto Export body is not UTF-8 JSON") from None
    try:
        data = json.loads(
            document,
            object_pairs_hook=_unique_object,
            parse_float=_finite_number,
            parse_constant=_finite_number,
        )
    except HaeFormatError:
        raise
    except (ValueError, RecursionError):
        # JSONDecodeError retains the document. Leave the exception handler before
        # raising the sanitized error, so no parser exception is chained to it.
        pass
    else:
        if not isinstance(data, dict):
            raise HaeFormatError("Health Auto Export body is not valid JSON (not_object)")
        return data
    raise HaeFormatError("Health Auto Export body is not valid JSON (invalid)")


def parse_hae(body: bytes, headers: Mapping[str, str] | None = None) -> HaeResult:
    """The records of one request body (see the module docstring)."""
    document = _load(body)
    data = document.get("data")
    if not isinstance(data, dict):
        raise HaeFormatError("Health Auto Export body has no 'data' object")
    aggregation = _header(headers, AGGREGATION_HEADER)
    _check_text(aggregation)
    result = HaeResult(records=[])
    for name, value in data.items():
        if name == "metrics":
            _metrics(value, aggregation, result)
        elif name == "workouts":
            _workouts(value, result)
        else:
            result.skipped[name] = result.skipped.get(name, 0) + (
                len(value) if isinstance(value, list) else 1
            )
    return result


def _add(result: HaeResult, record: AppleRecord) -> None:
    result.records.append(record)
    result.counts[record.kind] = result.counts.get(record.kind, 0) + 1


def _metrics(value: object, aggregation: str | None, result: HaeResult) -> None:
    if not isinstance(value, list):
        result.invalid += 1
        return
    for metric in value:
        if not isinstance(metric, dict):
            result.invalid += 1
            continue
        name = metric.get("name")
        points = metric.get("data")
        if not isinstance(name, str) or not name.strip() or not isinstance(points, list):
            result.invalid += 1
            continue
        units = metric.get("units")
        for point in points:
            if not isinstance(point, dict):
                result.invalid += 1
                continue
            key = identity_key(
                name,
                aggregation,
                point.get("date"),
                point.get("start"),
                point.get("end"),
                point.get("startDate"),
                point.get("endDate"),
                point.get("sleepStart"),
                point.get("inBedStart"),
                point.get("source"),
                _text(point.get("value")),
            )
            _add(
                result,
                AppleRecord(
                    channel=HAE,
                    kind=HAE_METRIC,
                    type=name,
                    key=key,
                    body={
                        "metric": name,
                        "units": units,
                        "aggregation": aggregation,
                        "point": point,
                    },
                    start=_first_date(point, _START_FIELDS),
                    end=_first_date(point, _END_FIELDS),
                    source_name=_text(point.get("source")),
                ),
            )


def _workouts(value: object, result: HaeResult) -> None:
    if not isinstance(value, list):
        result.invalid += 1
        return
    for workout in value:
        if not isinstance(workout, dict):
            result.invalid += 1
            continue
        name = workout.get("name")
        if not isinstance(name, str) or not name.strip():
            result.invalid += 1
            continue
        workout_id = workout.get("id")
        start, end = workout.get("start"), workout.get("end")
        if workout_id is not None and workout_id != "":
            key = identity_key("id", workout_id)
        else:
            key = identity_key(name, start, end)
        source = workout.get("source")
        source_name = _text(source.get("name")) if isinstance(source, dict) else _text(source)
        _add(
            result,
            AppleRecord(
                channel=HAE,
                kind=HAE_WORKOUT,
                type=name,
                key=key,
                body={
                    "workout": workout,
                    "version": "2" if "id" in workout or "duration" in workout else "1",
                },
                start=parse_apple_date(start),
                end=parse_apple_date(end),
                source_name=source_name,
            ),
        )
