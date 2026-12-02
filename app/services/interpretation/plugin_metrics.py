"""Execute metric callbacks with an invocation-bound input and publication budget."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.core import plugin_metric_contract as contract
from app.core.plugin_dispatch_port import dispatch_for
from app.core.plugin_evidence_codec import (
    CivilWindow,
    WireError,
    civil_interval,
    encode_json,
    instant_us,
    read_schema,
)
from app.core.plugin_health_contract import Invocation, ReceiptLedger
from app.core.plugin_sdk import Archive, CallContext
from app.core.plugin_types import Budgets, DailyRead, DailyValue, MetricResult, ReadWindow
from app.services import operations

from .metric_publication import MetricRelease, Publication

if TYPE_CHECKING:
    from app.services.synchronization.plugin_runtime import PluginRuntime


class PluginMetricError(ValueError):
    pass


class MetricDatabaseStep(Protocol):
    async def __call__[T](self, operation: Callable[[], Awaitable[T]], *, durable: bool) -> T: ...


_database_step: ContextVar[tuple[asyncio.Task | None, MetricDatabaseStep] | None] = ContextVar(
    "metric_database_step", default=None
)


@contextmanager
def metric_database_steps(run: MetricDatabaseStep):
    """Bind the broker's database limits to this task's refresh."""
    token = _database_step.set((asyncio.current_task(), run))
    try:
        yield
    finally:
        _database_step.reset(token)


async def _run_database_step[T](
    operation: Callable[[], Awaitable[T]], *, durable: bool = False
) -> T:
    scope = _database_step.get()
    if scope is not None and scope[0] is asyncio.current_task():
        return await scope[1](operation, durable=durable)
    return await operation()


def window_valid(window: ReadWindow, budgets: Budgets) -> None:
    if window.start.utcoffset() is None or window.stop.utcoffset() is None:
        raise PluginMetricError("metric_window")
    try:
        zone = ZoneInfo(window.timezone)
        start, stop = window.start.astimezone(UTC), window.stop.astimezone(UTC)
        duration = window.stop - window.start
        if duration <= timedelta(0):
            raise ValueError
        if duration > timedelta(days=budgets.metric_days):
            # A complete civil window can be an hour longer after a clock rollback.
            civil = CivilWindow(
                start.astimezone(zone).date().isoformat(),
                stop.astimezone(zone).date().isoformat(),
                window.timezone,
            )
            if (start, stop) != civil_interval(civil, days=budgets.metric_days):
                raise ValueError
    except (ValueError, KeyError, OverflowError):
        raise PluginMetricError("metric_window") from None


def size(value: Any, remaining: int, error: str) -> int:
    """Measure JSON incrementally without copying an entire over-budget response."""
    total = 0

    def charge(amount: int) -> None:
        nonlocal total
        total += amount
        if total > remaining:
            raise PluginMetricError(error)

    def visit(item: Any, depth: int) -> None:
        if depth > 64:
            raise PluginMetricError(error)
        if is_dataclass(item) and not isinstance(item, type):
            omit_definition = isinstance(item, DailyValue) and item.definition is None
            item = {f.name: getattr(item, f.name) for f in fields(item)}
            # The daily wire omits an unspecified definition.
            if omit_definition:
                del item["definition"]
        if isinstance(item, Mapping):
            charge(2)
            for index, (key, child) in enumerate(item.items()):
                if not isinstance(key, (str, date)):
                    raise PluginMetricError(error)
                charge(1 + bool(index))
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif isinstance(item, (tuple, list)):
            charge(2)
            for index, child in enumerate(item):
                charge(int(bool(index)))
                visit(child, depth + 1)
        else:
            if isinstance(item, date):
                item = item.isoformat()
            if isinstance(item, str) and len(item) > remaining - total:
                raise PluginMetricError(error)
            charge(len(json.dumps(item, ensure_ascii=False, allow_nan=False).encode()))

    try:
        visit(value, 0)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise PluginMetricError(error) from None
    return total


class MetricArchive:
    """Read-scoped input for a single invocation; repeated host reads share one budget."""

    def __init__(self, source: Archive, window: ReadWindow, budgets: Budgets):
        self._source, self.window, self.budgets = source, window, budgets
        self.records, self.bytes = 0, 0
        self.exhausted = False

    def check(self, window: ReadWindow) -> None:
        window_valid(window, self.budgets)
        if window.start < self.window.start or window.stop > self.window.stop:
            raise PluginMetricError("metric_window")
        if (
            self.records >= self.budgets.metric_records
            or self.bytes >= self.budgets.metric_input_bytes
        ):
            self.exhausted = True
            raise PluginMetricError("metric_input_budget")

    def charge(self, result: Any, rows: int) -> None:
        try:
            count = size(
                result, self.budgets.metric_input_bytes - self.bytes, "metric_input_budget"
            )
        except PluginMetricError:
            self.exhausted = True
            raise
        self.charge_bytes(count, rows)

    def charge_bytes(self, size: int, rows: int) -> None:
        self.records += rows
        self.bytes += size
        if (
            self.records > self.budgets.metric_records
            or self.bytes > self.budgets.metric_input_bytes
        ):
            self.exhausted = True
            raise PluginMetricError("metric_input_budget")

    def charge_response(self, response: object, rows: int) -> None:
        self.charge_bytes(len(encode_json(response)), rows)

    async def query(self, kind: str, *, window: ReadWindow, limit: int = 50_000):
        self.check(window)
        if type(limit) is not int or limit < 1:
            self.exhausted = True
            raise PluginMetricError("metric_input_budget")
        limit = min(limit, self.budgets.metric_records - self.records)
        rows = await self._source.query(kind, window=window, limit=limit)
        if len(rows) > limit:
            self.exhausted = True
            raise PluginMetricError("metric_input_budget")
        self.charge(rows, len(rows))
        return rows

    async def daily(self, kind: str, *, window: ReadWindow) -> Sequence[DailyRead]:
        self.check(window)
        results = await self._source.daily(kind, window=window)
        count = sum(
            max(1, sum(len(values) for values in day.days.values()) + len(day.step_hours or ()))
            for day in results
        )
        self.charge(results, count)
        return results


@dataclass(frozen=True)
class MetricObservation:
    plugin_id: str
    release_version: str
    local_id: str
    window: ReadWindow
    result: MetricResult | contract.ResolvedResult


@dataclass(frozen=True)
class MetricRead:
    archive: MetricArchive
    ledger: ReceiptLedger
    unified_reads: bool = True


def checked_result(raw: Any, unit: str, method: str, limit: int) -> MetricResult:
    if isinstance(raw, MetricResult):
        raw = {f.name: getattr(raw, f.name) for f in fields(raw)}
    if not isinstance(raw, dict) or raw.keys() - {f.name for f in fields(MetricResult)}:
        raise PluginMetricError("invalid_metric_result")
    size(raw, limit, "metric_output_budget")
    value = raw.get("value")
    evidence = raw.get("evidence")
    if (
        "value" not in raw
        or raw.get("unit") != unit
        or raw.get("method_version") != method
        or (
            value is not None
            and (
                type(value) not in (int, float)
                or (type(value) is int and abs(value) > 2**53)
                or (type(value) is float and not math.isfinite(value))
            )
        )
        or not isinstance(evidence, (tuple, list))
        or (value is not None and not evidence)
        or not all(isinstance(v, str) and v for v in evidence)
        or any(
            raw.get(key) is not None and not isinstance(raw[key], str)
            for key in ("missing_reason", "uncertainty")
        )
        or (value is None and not raw.get("missing_reason"))
    ):
        raise PluginMetricError("invalid_metric_result")
    return MetricResult(
        value, unit, method, tuple(evidence), raw.get("uncertainty"), raw.get("missing_reason")
    )


def validate_publication(
    raw: Any, publication: Publication, limit: int
) -> MetricResult | contract.ResolvedResult:
    identity, ledger = publication.identity, publication.ledger
    if isinstance(raw, contract.PreparedResult) or isinstance(raw, Mapping) and "schema" in raw:
        try:
            encode_json(raw, limit=limit)
        except WireError as exc:
            code = (
                "metric_output_budget"
                if str(exc) == "metric_output_budget"
                else "invalid_metric_result"
            )
            raise contract.MetricHistoryError(code) from None
        resolved = contract.resolve_result(
            raw, ledger=ledger, invocation=ledger.invocation, identity=identity
        )
        checked_result(
            MetricResult(
                resolved.value,
                identity.unit,
                identity.method_version,
                resolved.evidence.ids,
                resolved.uncertainty,
                resolved.missing_reason,
            ),
            identity.unit,
            identity.method_version,
            limit,
        )
        return resolved
    return checked_result(raw, identity.unit, identity.method_version, limit)


class PluginMetrics:
    def __init__(
        self,
        runtime: PluginRuntime,
        archive: Callable[[str], Archive],
        context: Callable[[str, MetricRead], CallContext],
        save: Callable[[operations.metric_history_store.PreparedHistory], Awaitable[None]],
        release: Callable[[str], MetricRelease],
    ):
        self.runtime, self.archive, self.context = runtime, archive, context
        self.save, self.budgets = save, runtime.budgets
        self.release = release

    @staticmethod
    def default_window() -> ReadWindow:
        end = datetime.now(UTC)
        return ReadWindow(end - timedelta(days=1), end)

    def bind(self, plugin_id: str) -> BoundMetrics:
        return BoundMetrics(self, plugin_id)

    async def refresh(
        self, plugin_id: str, local_id: str, window: ReadWindow, *, unified_reads: bool = True
    ) -> MetricObservation:
        window_valid(window, self.budgets)
        snapshot, entry = self.runtime.descriptor(plugin_id, "metrics", local_id)
        async with AsyncExitStack() as stack:
            admit = self.runtime.admit(plugin_id, expected=snapshot)
            if self.runtime.ready is None:
                admission = await stack.enter_async_context(admit)
            else:
                admission = await _run_database_step(partial(stack.enter_async_context, admit))
            release = self.release(plugin_id)
            ledger = ReceiptLedger(
                Invocation(
                    plugin_id,
                    release.generation,
                    uuid4().hex,
                    "metric",
                    (window.start, window.stop),
                )
            )
            archive = MetricArchive(self.archive(plugin_id), window, self.budgets)
            identity = contract.MetricIdentity(
                plugin_id,
                release.owner.owner_key,
                local_id,
                instant_us(window.start),
                instant_us(window.stop),
                window.timezone,
                release.version,
                release.kind,
                release.digest,
                entry.options["method_version"],
                entry.options["unit"],
            )
            publication = Publication(release, identity, datetime.now(UTC), ledger)
            try:
                result = await dispatch_for(admission.published).metric(
                    entry.registration.callback,
                    self.context(plugin_id, MetricRead(archive, ledger, unified_reads)),
                    window,
                    deadline=admission.deadline,
                )
                if archive.exhausted or ledger.failure is not None:
                    raise PluginMetricError(ledger.failure or "metric_input_budget")
                checked = validate_publication(result, publication, self.budgets.json_output_bytes)
                prepared = publication.prepared(checked)
            finally:
                ledger.close()
            try:
                await _run_database_step(
                    partial(
                        self.runtime.publish,
                        plugin_id,
                        snapshot,
                        lambda: self.persist(release, prepared),
                    ),
                    durable=True,
                )
            except operations.metric_history_store.MetricHistoryError as exc:
                raise contract.MetricHistoryError(
                    read_schema(contract.HistoryErrorCode, exc.code)
                ) from None
            return MetricObservation(plugin_id, snapshot.version, local_id, window, checked)

    async def persist(
        self, release: MetricRelease, prepared: operations.metric_history_store.PreparedHistory
    ) -> None:
        if self.release(prepared.plugin_id) != release:
            raise contract.MetricHistoryError("plugin_unavailable")
        await self.save(prepared)


@dataclass(frozen=True)
class BoundMetrics:
    metrics: PluginMetrics
    plugin_id: str

    async def refresh(self, local_id: str) -> None:
        await self.metrics.refresh(
            self.plugin_id, local_id, self.metrics.default_window(), unified_reads=False
        )
