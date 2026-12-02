"""The durable, owner-scoped store for already validated plugin metric results."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import asdict, dataclass
from time import time_ns
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.contracts import SessionFactory
from app.db.metric_history import open_history_read, open_history_write, retry_history_write
from app.models.plugin_metric_history import PluginMetricResult

OWNER_ROWS = 65_536
OWNER_BYTES = 256 * 1024**2
METRIC_ROWS = 16_384
METRIC_BYTES = 64 * 1024**2
ENTRY_BYTES = 128 * 1024
FULL_PAGE_BYTES = 256 * 1024
SUMMARY_PAGE_BYTES = 64 * 1024
_ENTRY_OVERHEAD = 96
_RETRY_DELAYS = (0.025, 0.075)

_JSON_FIELDS = ("parameters", "inputs", "evidence", "coverage", "selection")
_WINDOW_FIELDS = ("window_start_us", "window_stop_us", "timezone")


class MetricHistoryError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class HistoryOwner:
    plugin_id: str
    owner_key: str


@dataclass(frozen=True, slots=True, repr=False)
class PreparedHistory:
    """Plain output of host validation. The store assigns the time, ID and version."""

    plugin_id: str
    local_id: str
    owner_key: str
    owner_kind: str
    format_version: int
    read_contract: int | None
    plugin_version: str
    release_kind: str
    release_digest: str
    method_version: str
    unit: str
    parameters: dict[str, Any] | None
    window_start_us: int
    window_stop_us: int
    timezone: str
    window_key: str
    provenance: str
    cutoff_basis: str
    cutoff_us: int
    inputs: dict[str, Any]
    evidence: dict[str, Any]
    coverage: dict[str, Any]
    selection: dict[str, Any] | list[Any] | None
    input_digest: str
    result_digest: str
    value: int | float | None
    missing_reason: str | None
    uncertainty: str | None


@dataclass(frozen=True, slots=True, repr=False)
class HistoryItem(PreparedHistory):
    value: float | None
    id: int
    result_version: int
    produced_us: int


@dataclass(frozen=True, slots=True, repr=False)
class HistoryPage:
    format_version: int
    items: tuple[HistoryItem, ...]
    next_cursor: str | None


def _canonical(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _size(value: object) -> int:
    return len(_canonical(value).encode("utf-8"))


def _cursor_id(cursor: str | None) -> int | None:
    if cursor is None:
        return None
    if (
        isinstance(cursor, str)
        and 1 <= len(cursor) <= 20
        and cursor.isascii()
        and cursor.isdecimal()
        and 0 < int(cursor) <= 2**63 - 1
    ):
        return int(cursor)
    raise MetricHistoryError("invalid_cursor")


def _write_values(prepared: PreparedHistory) -> dict[str, Any]:
    values = asdict(prepared)
    value = prepared.value
    if value is not None:
        count = prepared.evidence.get("count", 0)
        if (
            type(value) not in (int, float)
            or (type(value) is int and abs(value) > 2**53)
            or not math.isfinite(value)
            or type(count) is not int
            or count <= 0
            or not prepared.evidence.get("ids")
        ):
            raise MetricHistoryError("invalid_metric_result")
        values["value"] = float(value) if value else 0.0
    return values


def _pack_entry(values: dict[str, Any]) -> dict[str, Any]:
    # ID and version are assigned by the writer. Count the logical JSON, not its
    # double-escaped SQL text representation or any physical database overhead.
    values = {**values, "produced_us": time_ns() // 1000}
    manifest = values["inputs"]
    size = _size(values) + _ENTRY_OVERHEAD
    if size > ENTRY_BYTES and manifest.get("members"):
        members = list(manifest["members"])
        manifest = {**manifest, "complete": False, "members": members}
        values["inputs"] = manifest
        size = _size(values) + _ENTRY_OVERHEAD
        while size > ENTRY_BYTES and members:
            size -= _size(members.pop()) + bool(members)
    if size > ENTRY_BYTES:
        raise MetricHistoryError("metric_output_budget")
    return {
        **values,
        **{key: _canonical(values[key]) for key in _JSON_FIELDS if values[key] is not None},
        "entry_bytes": size,
    }


def _item(row: PluginMetricResult, *, summary: bool = False) -> HistoryItem:
    values = {
        column.key: getattr(row, column.key)
        for column in PluginMetricResult.__table__.columns
        if column.key != "entry_bytes"
    }
    for field in _JSON_FIELDS:
        if values[field] is not None:
            values[field] = json.loads(values[field])
    if summary:
        values["inputs"]["members"] = []
        values["inputs"]["complete"] = False
    return HistoryItem(**values)


def _bounded_page(rows: list[PluginMetricResult], detail: str, limit: int) -> HistoryPage:
    summary = detail == "summary"
    ceiling = SUMMARY_PAGE_BYTES if summary else FULL_PAGE_BYTES
    empty_size = _size(asdict(HistoryPage(1, (), None)))
    size, items, cursor = empty_size, [], None
    for index, row in enumerate(rows[:limit]):
        item = _item(row, summary=summary)
        after = str(item.id) if index + 1 < len(rows) else None
        size += _size(asdict(item)) + bool(items)
        if size + _size(after) - _size(None) > ceiling:
            if not items:
                raise MetricHistoryError("metric_output_budget")
            break
        items.append(item)
        cursor = after
    return HistoryPage(1, tuple(items), cursor)


def _owner_filters(owner: HistoryOwner):
    return (
        PluginMetricResult.plugin_id == owner.plugin_id,
        PluginMetricResult.owner_key == owner.owner_key,
    )


async def _check_quota(session: AsyncSession, owner: HistoryOwner, metric: str, size: int) -> None:
    row = PluginMetricResult
    is_metric = row.local_id == metric
    statement = select(
        func.count(),
        func.coalesce(func.sum(row.entry_bytes), 0),
        func.count().filter(is_metric),
        func.coalesce(func.sum(row.entry_bytes).filter(is_metric), 0),
    ).where(*_owner_filters(owner))
    owner_rows, owner_bytes, metric_rows, metric_bytes = (await session.execute(statement)).one()
    if (
        owner_rows >= OWNER_ROWS
        or owner_bytes + size > OWNER_BYTES
        or metric_rows >= METRIC_ROWS
        or metric_bytes + size > METRIC_BYTES
    ):
        raise MetricHistoryError("history_quota")


def _db_failure(exc: DBAPIError) -> Exception:
    # Drivers can include bound data in diagnostics even with hide_parameters enabled.
    if exc.connection_invalidated:
        return MetricHistoryError("history_busy")
    return RuntimeError("metric history database operation failed")


def _history_reader(sessions: SessionFactory):
    async def page(
        owner: HistoryOwner,
        metric: str,
        window: str | None,
        cursor: str | None,
        detail: str,
        limit: int,
    ) -> HistoryPage:
        before = _cursor_id(cursor)
        if type(limit) is not int or not 1 <= limit <= 64 or detail not in ("full", "summary"):
            raise MetricHistoryError("metric_output_budget")
        row = PluginMetricResult
        statement = select(row).where(*_owner_filters(owner), row.local_id == metric)
        if before is not None:
            statement = statement.where(row.id < before)
        if window is not None:
            statement = statement.where(row.window_key == window)
        statement = statement.order_by(row.id.desc())
        async with sessions() as session:
            try:
                await open_history_read(session)
                rows = list(await session.scalars(statement.limit(limit + 1)))
            except DBAPIError as exc:
                raise _db_failure(exc) from None
        return _bounded_page(rows, detail, limit)

    return page


class MetricHistoryStore:
    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions
        self.page = _history_reader(sessions)

    async def owners(self, plugin_id: str) -> tuple[tuple[str, str], ...]:
        row = PluginMetricResult
        statement = (
            select(row.owner_kind, row.owner_key)
            .where(row.plugin_id == plugin_id)
            .distinct()
            .order_by(row.owner_kind, row.owner_key)
        )
        async with self._sessions() as session:
            try:
                await open_history_read(session)
                return tuple((kind, key) for kind, key in await session.execute(statement))
            except DBAPIError as exc:
                raise _db_failure(exc) from None

    async def append(self, prepared: PreparedHistory) -> HistoryItem:
        values = _write_values(prepared)
        for delay in (*_RETRY_DELAYS, None):
            async with self._sessions() as session:
                try:
                    item, created = await self._append_once(session, prepared, values)
                    if created:
                        await session.commit()
                    return item
                except DBAPIError as exc:
                    if not retry_history_write(session, exc):
                        raise _db_failure(exc) from None
            if delay is not None:
                await asyncio.sleep(delay)
        raise MetricHistoryError("history_busy")

    async def _append_once(
        self, session: AsyncSession, prepared: PreparedHistory, values: dict[str, Any]
    ) -> tuple[HistoryItem, bool]:
        owner = HistoryOwner(prepared.plugin_id, prepared.owner_key)
        await open_history_write(session, owner.plugin_id, owner.owner_key)
        row = PluginMetricResult
        filters = (
            *_owner_filters(owner),
            row.local_id == prepared.local_id,
            row.window_key == prepared.window_key,
        )
        previous = await session.scalar(
            select(row).where(*filters, row.input_digest == prepared.input_digest)
        )
        if previous is not None:
            if previous.result_digest != prepared.result_digest or any(
                getattr(previous, key) != values[key] for key in _WINDOW_FIELDS
            ):
                raise MetricHistoryError("result_conflict")
            return _item(previous), False
        packed = _pack_entry(values)
        await _check_quota(session, owner, prepared.local_id, packed["entry_bytes"])
        last = (
            await session.execute(
                select(row.result_version, row.window_start_us, row.window_stop_us, row.timezone)
                .where(*filters)
                .order_by(row.result_version.desc())
                .limit(1)
            )
        ).one_or_none()
        if last is not None and tuple(last[1:]) != tuple(values[key] for key in _WINDOW_FIELDS):
            raise MetricHistoryError("result_conflict")
        entry = row(**packed, result_version=1 if last is None else last.result_version + 1)
        session.add(entry)
        await session.flush()
        return _item(entry), True
