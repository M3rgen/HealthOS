"""Plain API-1 SQL results and their bounded wire representation."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from types import MappingProxyType
from typing import cast
from uuid import UUID

from app.core.plugin_wire import Json, Payload
from app.core.plugin_wire_values import (
    MAX_CHUNK,
    WireError,
    decode_bytes,
    decode_date,
    decode_decimal,
    decode_instant,
    encode_bytes,
    encode_date,
    encode_decimal,
    encode_instant,
)

SQL_ROWS = 500
SQL_COLUMNS = 32
SQL_BYTES = 1024 * 1024
type SqlCell = (
    None
    | bool
    | int
    | float
    | str
    | bytes
    | date
    | datetime
    | Decimal
    | UUID
    | tuple[SqlCell, ...]
    | Mapping[str, SqlCell]
)


class SqlError(ValueError):
    """Stable diagnostics for plugin SQL."""


@dataclass(frozen=True, slots=True)
class SqlResult:
    columns: tuple[str, ...]
    rows: tuple[tuple[SqlCell, ...], ...] = field(repr=False)
    rowcount: int | None

    def scalar_one(self) -> SqlCell:
        if len(self.rows) != 1 or len(self.columns) != 1:
            raise SqlError("sql_expected_one_scalar")
        return self.rows[0][0]

    def all(self) -> list[tuple[SqlCell, ...]]:
        return list(self.rows)


def cell_to_wire(value: object) -> Json:
    return _encode_cell(value, 0, None)


@dataclass
class _CellBudget:
    remaining: int = MAX_CHUNK

    def charge(self, amount: int) -> None:
        self.remaining -= amount
        if self.remaining < 0:
            raise SqlError("sql_result_budget")

    def value(self, value: Json) -> Json:
        self.charge(len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()))
        return value


def _encode_cell(value: object, depth: int, budget: _CellBudget | None) -> Json:
    if depth >= 12:
        raise SqlError("sql_result_budget")
    if isinstance(value, (list, tuple)):
        limit = budget or _CellBudget()
        limit.charge(len('["array",[]]') + max(0, len(value) - 1))
        return ["array", [_encode_cell(item, depth + 1, limit) for item in value]]
    if isinstance(value, Mapping):
        return _encode_object(value, depth, budget or _CellBudget())
    encoded = _encode_scalar(value)
    return encoded if budget is None else budget.value(encoded)


def _encode_object(value: Mapping, depth: int, budget: _CellBudget) -> Json:
    budget.charge(len('["object",{}]') + len(value) + max(0, len(value) - 1))
    result: Payload = {}
    for key, item in value.items():
        if not isinstance(key, str) or "\0" in key:
            raise SqlError("sql_result_type")
        if len(key) > MAX_CHUNK:
            raise SqlError("sql_result_budget")
        budget.value(key)
        result[key] = _encode_cell(item, depth + 1, budget)
    return ["object", result]


def _encode_scalar(value: object) -> Json:
    if value is None or type(value) is bool:
        return cast(Json, value)
    if type(value) is int and cast(int, value).bit_length() <= 256:
        return cast(int, value)
    if type(value) is float and isfinite(cast(float, value)):
        return cast(float, value)
    if isinstance(value, str):
        if len(value) > MAX_CHUNK or len(value.encode("utf-8")) > MAX_CHUNK:
            raise SqlError("sql_result_budget")
        if "\0" not in value:
            return value
    if isinstance(value, bytes):
        if len(value) > MAX_CHUNK:
            raise SqlError("sql_result_budget")
        return ["bytes", cast(Json, encode_bytes(value))]
    if isinstance(value, datetime):
        return ["instant", encode_instant(value)]
    if isinstance(value, date):
        return ["date", encode_date(value)]
    if isinstance(value, Decimal):
        return ["decimal", encode_decimal(value)]
    if isinstance(value, UUID):
        return ["uuid", str(value)]
    raise SqlError("sql_result_type")


def cell_from_wire(value: Json) -> SqlCell:
    if value is None or type(value) in (bool, int, float, str):
        return cast(SqlCell, value)
    match value:
        case ["bytes", encoded]:
            return decode_bytes(encoded)
        case ["instant", encoded]:
            return decode_instant(encoded)
        case ["date", encoded]:
            return decode_date(encoded)
        case ["decimal", encoded]:
            return decode_decimal(encoded)
        case ["uuid", str(encoded)]:
            try:
                identifier = UUID(encoded)
            except ValueError:
                raise WireError() from None
            if str(identifier) != encoded:
                raise WireError()
            return identifier
        case ["array", list(items)]:
            return tuple(cell_from_wire(item) for item in items)
        case ["object", dict(items)]:
            return MappingProxyType({key: cell_from_wire(item) for key, item in items.items()})
        case _:
            raise WireError()


def sql_to_wire(result: SqlResult) -> Payload:
    return {
        "columns": list(result.columns),
        "rows": [[cell_to_wire(value) for value in row] for row in result.rows],
        "rowcount": result.rowcount,
    }


def sql_from_wire(value: Json) -> SqlResult:
    match value:
        case {"columns": list(columns), "rows": list(rows), "rowcount": count} if len(value) == 3:
            if (
                len(columns) > SQL_COLUMNS
                or any(type(column) is not str for column in columns)
                or len(rows) > SQL_ROWS
                or any(not isinstance(row, list) or len(row) != len(columns) for row in rows)
                or (count is not None and (type(count) is not int or count < 0))
            ):
                raise WireError()
            return SqlResult(
                tuple(cast(list[str], columns)),
                tuple(
                    tuple(cell_from_wire(cell) for cell in row)
                    for row in cast(list[list[Json]], rows)
                ),
                count,
            )
        case _:
            raise WireError()
