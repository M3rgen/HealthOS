"""Validate Apple candidates before issuing writes to the shared SQL tables."""

import json
import math
from datetime import datetime
from decimal import Context, Decimal, DecimalException, InvalidOperation
from typing import Any

from sqlalchemy.orm import DeclarativeBase

from app.core.jsonb import storable_text
from app.core.normalization import prepare_numeric
from app.models.health import HeartRateVariability, OxygenSaturation, Vo2Max
from app.parsers.text import prepare_optional_text


class RejectedRow(ValueError):
    """A value-free reason for retaining the raw evidence without its projection."""


def _valid_text(value: str, limit: int) -> bool:
    return 0 < len(value) <= limit and storable_text(value)


def _check_attributes(row: dict[str, Any]) -> None:
    """Bound scalar attributes using the standalone Apple projection limits."""
    if not row.get("attributes"):
        return
    nodes_left, bytes_left = 10_000, 1024 * 1024

    def visit(value: Any, depth: int) -> None:
        nonlocal nodes_left, bytes_left
        nodes_left -= 1
        bytes_left -= 2
        if nodes_left < 0 or bytes_left < 0 or depth > 32:
            raise RejectedRow("projection_budget")
        if isinstance(value, dict):
            for key, item in value.items():
                visit(key, depth + 1)
                visit(item, depth + 1)
        elif isinstance(value, list):
            for item in value:
                visit(item, depth + 1)
        else:
            bytes_left -= _value_bytes(value)
            if bytes_left < 0:
                raise RejectedRow("projection_budget")

    visit(row, 0)


def _value_bytes(value: Any) -> int:
    if isinstance(value, datetime):
        value = value.isoformat()
    if isinstance(value, Decimal):
        return len(str(value))
    if isinstance(value, str):
        if value and not _valid_text(value, 8192):
            raise RejectedRow("projection_text")
        if len(value.encode()) > 8192:
            raise RejectedRow("projection_budget")
    if type(value) is int and value.bit_length() > 256:
        raise RejectedRow("projection_range")
    if isinstance(value, float) and not math.isfinite(value):
        raise RejectedRow("projection_range")
    return (
        5
        if value is None or type(value) is bool
        else len(json.dumps(value, ensure_ascii=False).encode())
    )


def _check_text(model: type[DeclarativeBase], row: dict[str, Any]) -> None:
    for name in ("google_data_point_id", "source_record_id"):
        if not _valid_text(row[name], 512):
            raise RejectedRow("projection_identity")
    widths = {
        "metric_type": 64 if model is Vo2Max else 128,
        "exercise_type": 128,
        "unit": 64,
        "data_type": 128,
    }
    for name, width in widths.items():
        value = row.get(name)
        if value is not None and not _valid_text(value, width):
            raise RejectedRow("projection_text")


def prepare_measurements(model: type[DeclarativeBase], row: dict[str, Any]) -> None:
    """Apply the numeric projection rules to the supplied measurement columns."""
    if model is OxygenSaturation and not 0 <= row["spo2"] <= 100:
        raise RejectedRow("projection_range")
    if model is HeartRateVariability and not math.isfinite(row["metrics"]["sdnn_ms"]):
        raise RejectedRow("projection_range")
    try:
        prepare_numeric(model, row)
    except DecimalException:
        raise RejectedRow("projection_range") from None
    context = Context(traps=[InvalidOperation])
    for value in row.values():
        if isinstance(value, Decimal) and value != value.to_integral_value(context=context):
            if Decimal(str(float(value)), context=context) != value:
                raise RejectedRow("projection_precision")


def prepare_row(model: type[DeclarativeBase], values: dict[str, Any]) -> dict[str, Any]:
    """Keep SQL Decimals and apply the released Apple projection acceptance rules."""
    row = dict(values)
    _check_text(model, row)
    prepare_measurements(model, row)
    prepare_optional_text(model, row)
    device = row.get("device")
    if device is not None and not storable_text(device):
        raise RejectedRow("projection_text")
    _check_attributes(row)
    return row
