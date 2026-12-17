"""Compose core health reads with the invocation-bound SDK."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import uuid4

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import plugin_health_contract as health
from app.core import plugin_metric_contract as metrics
from app.core.config import Settings
from app.core.plugin_evidence_codec import read_schema, wire_data
from app.core.plugin_paths import LOCAL_ID
from app.core.plugin_result_evidence import IssuedEvidence
from app.db.dialect import database
from app.services.dashboard_views import active_readers, host_health_read
from app.services.identities import Policy
from app.services.interpretation.metric_publication import (
    HistoryQuery,
    civil_read_window,
    history_page,
    history_window_key,
)
from app.services.interpretation.plugin_metrics import (
    MetricArchive,
    PluginMetricError,
    PluginMetrics,
)
from app.services.operations.metric_history_store import HistoryOwner, MetricHistoryStore
from app.services.providers.ingestion_readers import active_archives
from app.services.synchronization.plugin_runtime import current_admission


@dataclass(frozen=True, slots=True)
class ReadAccess:
    active: Callable[[], bool]
    declared: bool
    unified_reads: bool

    def check(self, error: type[health.HealthReadError] | type[metrics.MetricHistoryError]) -> None:
        if not self.unified_reads or not self.active():
            raise error("read_context_unavailable")
        if not self.declared:
            raise error("health_declaration_required")


@dataclass(frozen=True, slots=True)
class HostHealthReads:
    sessions: async_sessionmaker[AsyncSession]
    settings: Settings
    snapshot: Callable[[], active_readers.ReadSnapshot]

    def bind(self, caller: str | None = None) -> ScopedHealthReads:
        return ScopedHealthReads(
            self.sessions,
            active_readers.ArchiveSelection(active_archives(self.settings), self.snapshot()),
            active_readers.read_policy(self.settings),
            caller,
        )


@dataclass(frozen=True, slots=True)
class ScopedHealthReads:
    sessions: async_sessionmaker[AsyncSession]
    selection: active_readers.ArchiveSelection
    policy: Policy
    caller: str | None = None

    async def load(
        self, request: host_health_read.HostHealthRequest, trace: host_health_read.HealthTrace
    ) -> dict:
        trace.rows = ()
        limits = _read_limits.get()
        admission = current_admission(self.caller) if self.caller and limits is None else None
        deadline = limits.deadline if limits else admission.deadline if admission else None
        plugin_reads = await host_health_read.prefetch_health_daily(
            request, self.selection, caller=self.caller, deadline=deadline
        )
        async with (
            limits.checkout() if limits else nullcontext(),
            self.sessions() as session,
            database(session).readonly(session, repeatable=True),
        ):
            request = {**request, "cutoff_at": health.instant_text(datetime.now(UTC))}
            return await host_health_read.read_host_health(
                session,
                request,
                selection=self.selection,
                policy=self.policy,
                trace=trace,
                plugin_reads=plugin_reads,
            )


@dataclass(frozen=True, slots=True)
class HealthReadLimits:
    deadline: float
    checkout: Callable[[], AbstractAsyncContextManager[None]]


_read_limits: ContextVar[HealthReadLimits | None] = ContextVar("health_read_limits", default=None)


@contextmanager
def health_read_limits(limits: HealthReadLimits) -> Iterator[None]:
    token = _read_limits.set(limits)
    try:
        yield
    finally:
        _read_limits.reset(token)


def _issue(ledger: health.ReceiptLedger, data: dict, trace: host_health_read.HealthTrace):
    sleeping = data["metric"] == "sleep_sessions"
    rows = tuple(item.health_row() for item in trace.rows)
    coverage = "selections" in data
    document = {**data, "ref": "0" * 32}
    if not coverage:
        document["rows"] = rows
    raw = wire_data(document)
    if coverage or sleeping:
        response = read_schema(health.CoverageRead if coverage else health.Page[health.Sleep], raw)
    else:
        response = health.read_daily_page(raw)
    return ledger.issue(
        response,
        reserved=True,
        rows=rows,
        evidence_ids=(item.evidence.ids if item.evidence else () for item in trace.rows),
        validation_branches=tuple(
            cast(health.ValidationBranch | None, item.evidence.validation_branch)
            if item.evidence
            else None
            for item in trace.rows
        ),
    )


def _read_failure(exc: ValueError) -> health.HealthErrorCode:
    if isinstance(exc, health.HealthReadError):
        return exc.code
    code = str(exc)
    if code in (
        "invalid_window",
        "unsupported_metric",
        "reader_scope_unsupported",
        "recursive_call",
        "metric_output_budget",
        "read_context_unavailable",
    ):
        return read_schema(health.HealthErrorCode, code)
    return "read_context_unavailable"


def _charge(budget: MetricArchive | None, response: object, rows: int) -> None:
    if budget is not None:
        budget.charge_response(response, rows)


@dataclass(frozen=True, slots=True)
class BoundHealth:
    reads: ScopedHealthReads | None
    access: ReadAccess
    ledger: health.ReceiptLedger
    budget: MetricArchive | None
    # A Umay read tool's call: what each read issued, checked against its result (tur 3, B1).
    issued: IssuedEvidence | None = None

    async def daily(
        self, metric: health.DailyMetric, *, window: health.CivilWindow, contract_version: int = 1
    ) -> health.Page[health.Day]:
        if metric not in health.DAILY_METRICS:
            self.access.check(health.HealthReadError)
            raise health.HealthReadError("unsupported_metric")
        return cast(health.Page[health.Day], await self._read(metric, window, contract_version))

    async def sleep_sessions(
        self, *, window: health.CivilWindow, contract_version: int = 1, include_roles: bool = False
    ) -> health.Page[health.Sleep]:
        if type(include_roles) is not bool:
            raise health.HealthReadError("unsupported_contract")
        return cast(
            health.Page[health.Sleep],
            await self._read(
                "sleep_sessions", window, contract_version, include_roles=include_roles
            ),
        )

    async def coverage(
        self, metric: health.HealthMetric, *, window: health.CivilWindow, contract_version: int = 1
    ) -> health.CoverageRead:
        return cast(
            health.CoverageRead, await self._read(metric, window, contract_version, coverage=True)
        )

    async def _read(
        self,
        metric: health.HealthMetric,
        window: health.CivilWindow,
        contract_version: int,
        *,
        coverage: bool = False,
        include_roles: bool = False,
    ) -> health.HealthResponse:
        self.access.check(health.HealthReadError)
        if self.reads is None:
            raise health.HealthReadError("read_context_unavailable")
        now = datetime.now(UTC)
        self.ledger.request(
            window=window, now=now, metric=metric, contract_version=contract_version
        )
        request: host_health_read.HostHealthRequest = {
            "metric": metric,
            "window": wire_data(window),
            "cutoff_at": health.instant_text(now),
        }
        if coverage:
            request["operation"] = "coverage"
        if include_roles:
            request["include_roles"] = True
        trace = host_health_read.HealthTrace()
        try:
            data = await self.reads.load(request, trace)
            self.access.check(health.HealthReadError)
            result = _issue(self.ledger, data, trace)
            _charge(self.budget, result, len(result.rows) if isinstance(result, health.Page) else 0)
            if self.issued is not None:
                self.issued.add(result)
            return result
        except DBAPIError:
            raise health.HealthReadError("read_context_unavailable") from None
        except PluginMetricError:
            raise health.HealthReadError("metric_input_budget") from None
        except ValueError as exc:
            code = _read_failure(exc)
            if code in ("metric_input_budget", "metric_output_budget"):
                self.ledger.failure = code
            raise health.HealthReadError(code) from None


@dataclass(frozen=True, slots=True)
class BoundHealthMetrics:
    service: PluginMetrics
    store: MetricHistoryStore
    access: ReadAccess
    owner: Callable[[], HistoryOwner]
    plugin_id: str
    budget: MetricArchive | None
    ledger: health.ReceiptLedger

    async def refresh(self, local_id: str, *, window: health.CivilWindow | None = None) -> None:
        if not self.access.active():
            raise metrics.MetricHistoryError("read_context_unavailable")
        await self.service.refresh(
            self.plugin_id,
            local_id,
            self.service.default_window()
            if window is None
            else civil_read_window(window, days=self.service.budgets.metric_days),
            unified_reads=self.access.unified_reads,
        )

    def result(
        self,
        *,
        value: int | float | None,
        inputs: tuple[health.Ref, ...],
        parameters: metrics.ParamMap,
        missing_reason: health.ResultCode | None = None,
        uncertainty: health.ResultCode | None = None,
    ) -> metrics.PreparedResult:
        self.access.check(metrics.MetricHistoryError)
        return metrics.prepare_result(
            value=value,
            inputs=inputs,
            parameters=parameters,
            missing_reason=missing_reason,
            uncertainty=uncertainty,
        )

    async def history(
        self,
        local_id: str,
        *,
        window: health.CivilWindow | None = None,
        limit: int = 20,
        cursor: str | None = None,
        detail: metrics.HistoryDetail = "full",
    ) -> metrics.HistoryPage:
        self.access.check(metrics.MetricHistoryError)
        if type(local_id) is not str or LOCAL_ID.fullmatch(local_id) is None:
            raise metrics.MetricHistoryError("invalid_metric_result")
        try:
            key = history_window_key(window, days=self.service.budgets.metric_days)
            query = HistoryQuery(local_id, key, cursor, detail, limit)
        except health.HealthReadError:
            raise metrics.MetricHistoryError("invalid_window") from None
        try:
            result = await history_page(self.store, self.owner(), query)
        except metrics.MetricHistoryError as exc:
            if exc.code in ("metric_input_budget", "metric_output_budget"):
                self.ledger.failure = exc.code
            raise
        self.access.check(metrics.MetricHistoryError)
        try:
            _charge(self.budget, result, len(result.items))
        except PluginMetricError:
            raise metrics.MetricHistoryError("metric_input_budget") from None
        return result


def observer_ledger(
    owner: str, generation: int, context: Literal["job", "route", "read_tool"]
) -> health.ReceiptLedger:
    return health.ReceiptLedger(health.Invocation(owner, generation, uuid4().hex, context))
