"""Construct the API-1 call context from one published release."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Literal, cast

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import plugin_sdk as sdk
from app.core.plugin_dispatch_port import Dispatch
from app.core.plugin_evidence_codec import HEX64, canonical_digest
from app.core.plugin_http import OfflineTransport, PluginHttpClient
from app.core.plugin_result_evidence import IssuedEvidence
from app.core.plugin_types import JsonValue, PluginId
from app.core.plugin_wire import WorkerCode
from app.db.dialect import database
from app.db.plugin_sql import close_plugin_session, execute_sql, plugin_unit
from app.plugin_health_context import (
    BoundHealth,
    BoundHealthMetrics,
    HostHealthReads,
    ReadAccess,
    observer_ledger,
)
from app.services.archive.plugin_records import ArchiveContext, PluginArchive
from app.services.archive.plugin_streams import ArchiveAdmission, storage_bytes
from app.services.interpretation.metric_publication import MetricRelease
from app.services.interpretation.plugin_metrics import MetricRead, PluginMetrics
from app.services.operations.metric_history_store import (
    ENTRY_BYTES,
    HistoryOwner,
    MetricHistoryStore,
    PreparedHistory,
)
from app.services.operations.plugin_loader import PluginLoadError, RecordedPlugin
from app.services.operations.plugin_process_watch import WorkerUnavailable
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder, frozen
from app.services.operations.plugin_settings import PluginConfiguration
from app.services.operations.plugin_worker_loader import ApprovedRelease, WorkerLoader, WorkerPlugin
from app.services.providers.plugin_ingress import IngressCall
from app.services.providers.plugin_sources import PluginProjectionWriter
from app.services.synchronization.plugin_events import PluginEvents
from app.services.synchronization.plugin_jobs import PluginJobs
from app.services.synchronization.plugin_runtime import PluginRuntime, PluginRuntimeError

LEGACY_BINDINGS: Mapping[str, sdk.LegacySourceBinding] = MappingProxyType({})
OFFLINE = PluginHttpClient((), transport=OfflineTransport())


class Resources(AsyncExitStack):
    def add[T](self, resource: T, *, close: Callable[[], Awaitable[None]]) -> T:
        self.push_async_callback(close)
        return resource


class HostLoader(WorkerLoader):
    """Bind worker START to the host's private startup scope."""

    def __init__(
        self,
        code_root: Path,
        helper_uid: int,
        host_version: str,
        *,
        runtime: PluginRuntime,
        dispatch_factory: Callable[[WorkerPlugin, int], Dispatch],
    ):
        super().__init__(
            code_root,
            helper_uid,
            host_version,
            dispatch_factory=dispatch_factory,
            budgets=runtime.budgets,
        )
        self.runtime = runtime

    async def start(
        self,
        record: RecordedPlugin,
        builder: RegistrationBuilder,
        registry: PluginRegistry,
        *,
        approved: ApprovedRelease,
        deadline: float | None = None,
    ) -> WorkerPlugin:
        loaded = None
        try:
            async with self.runtime.startup(record.plugin_id) as scope:
                limits = [end for end in (deadline, scope.deadline) if end is not None]
                loaded = await super().start(
                    record, builder, registry, approved=approved, deadline=min(limits, default=None)
                )
        except asyncio.CancelledError:
            if loaded is not None:
                await loaded.abort()
            raise
        except PluginRuntimeError as error:
            if loaded is not None:
                await loaded.abort()
            if str(error) == "callback_timeout":
                raise WorkerUnavailable(WorkerCode.TIMEOUT) from None
            raise PluginLoadError("worker_start_failed") from None
        return loaded


class Transaction:
    def __init__(self, session: AsyncSession, owner: str, *, deadline: float | None = None):
        self.session, self.owner, self.deadline = session, owner, deadline
        self.active = True
        self.failure: sdk.SqlError | None = None
        self.busy = False

    async def execute(self, statement: str, parameters: Mapping[str, JsonValue]) -> sdk.SqlResult:
        if not self.active or self.failure is not None:
            raise sdk.SqlError("transaction_closed")
        if self.busy:
            raise sdk.SqlError("transaction_busy")
        self.busy = True
        try:
            return await execute_sql(self.session, statement, parameters, deadline=self.deadline)
        except sdk.SqlError as exc:
            if exc.args[0] not in ("invalid_plugin_statement", "sql_statement_budget"):
                self.failure = exc
            raise
        finally:
            self.busy = False


@dataclass(frozen=True)
class Database:
    sessions: async_sessionmaker[AsyncSession]
    owner: str
    readonly: bool = False

    @asynccontextmanager
    async def transaction(self):
        async with (
            close_plugin_session(self.sessions()) as session,
            plugin_unit(session),
            self.use(session) as transaction,
        ):
            yield transaction

    @asynccontextmanager
    async def use(self, session: AsyncSession, *, deadline: float | None = None):
        async with database(session).readonly(session) if self.readonly else nullcontext():
            transaction = Transaction(session, self.owner, deadline=deadline)
            try:
                yield transaction
                if transaction.failure is not None:
                    raise transaction.failure
            finally:
                transaction.active = False

    def session_for(self, transaction: sdk.Transaction) -> AsyncSession:
        if (
            not isinstance(transaction, Transaction)
            or not transaction.active
            or transaction.failure is not None
            or transaction.owner != self.owner
        ):
            raise ValueError("invalid_plugin_transaction")
        return transaction.session


@dataclass
class Call:
    plugin_id: PluginId
    settings: Mapping[str, JsonValue]
    archive: sdk.Archive
    db: sdk.Database
    secrets: sdk.Secrets
    work: sdk.ManagedWork
    jobs: sdk.Jobs
    metrics: sdk.Metrics
    http: sdk.HttpClient
    path: Mapping[str, str]
    query: Mapping[str, str]
    headers: Mapping[str, str]
    json: JsonValue = None
    body: bytes = b""
    filename: str | None = None
    operation: sdk.Operation | None = None

    @staticmethod
    def download(
        body: bytes | AsyncIterator[bytes], *, media_type: str, filename: str
    ) -> sdk.Download:
        return sdk.Download(body, media_type, filename)


@dataclass(kw_only=True)
class HealthCall(Call):
    health: sdk.Health


class DevelopmentSecrets:
    async def read(self, name: str) -> None:
        return None


class Contexts:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        runtime: PluginRuntime,
        config: PluginConfiguration,
        root: Path,
        health: HostHealthReads,
    ):
        self.sessions, self.runtime, self.config = sessions, runtime, config
        self.health_reads = health
        self.development_owner: str | None = None
        self.candidates: dict[str, tuple[RecordedPlugin, Mapping[str, JsonValue]]] = {}
        self.admission = ArchiveAdmission(
            root,
            lambda: shutil.disk_usage(root).free,
            slots=4,
            byte_quota=storage_bytes(64 * 1024**3),
        )
        self.jobs = PluginJobs(sessions, runtime, self.job)
        self.events = PluginEvents(sessions, runtime, self.call)
        self.history = MetricHistoryStore(sessions)
        self.metrics = PluginMetrics(
            runtime,
            self.archive,
            self.metric_call,
            self.save_metric,
            self.metric_release,
        )

    async def save_metric(self, prepared: PreparedHistory) -> None:
        with self.admission.reserve(ENTRY_BYTES):
            await self.history.append(prepared)

    def metric_release(self, owner: str) -> MetricRelease:
        record, _ = self.record(owner)
        if owner == self.development_owner:
            key = canonical_digest("owner", ("development", owner, record.manifest["repository"]))
            kind, release = "development", "dev_tree"
        else:
            key = record.receiver_owner
            kind, release = "installed", "archive"
        if key is None or not HEX64.fullmatch(key) or not HEX64.fullmatch(record.archive_sha256):
            raise PluginRuntimeError("plugin_unavailable")
        return MetricRelease(
            HistoryOwner(owner, key),
            kind,
            record.version,
            release,
            record.archive_sha256,
            record.generation,
        )

    def health_call(
        self, owner: str, context: Literal["metric", "job", "route"], read: MetricRead | None = None
    ) -> HealthCall:
        call = self.call(owner)
        record, _ = self.record(owner)
        access = ReadAccess(
            self.runtime.work_guard(owner),
            record.manifest["permissions"]["health_data"] != "none",
            read is None or read.unified_reads,
        )
        if read is None:
            if context == "metric":
                raise PluginRuntimeError("read_context_unavailable")
            budget = None
            ledger = observer_ledger(owner, record.generation, context)
        else:
            budget, ledger = read.archive, read.ledger
            call.archive = cast(sdk.Archive, budget)

        def history_owner() -> HistoryOwner:
            if self.record(owner)[0] != record:
                raise sdk.MetricHistoryError("plugin_unavailable")
            return self.metric_release(owner).owner

        call.metrics = BoundHealthMetrics(
            self.metrics,
            self.history,
            access,
            history_owner,
            owner,
            budget,
            ledger,
        )
        return HealthCall(
            **vars(call),
            health=BoundHealth(
                self.health_reads.bind(owner) if access.unified_reads else None,
                access,
                ledger,
                budget,
            ),
        )

    def metric_call(self, owner: str, read: MetricRead) -> HealthCall:
        return self.health_call(owner, "metric", read)

    def job(self, owner: str) -> HealthCall:
        return self.health_call(owner, "job")

    def route(self, owner: str) -> HealthCall:
        return self.health_call(owner, "route")

    def builder(self, record: RecordedPlugin, settings: Mapping[str, JsonValue]):
        self.candidates[record.plugin_id] = record, frozen(settings)
        return RegistrationBuilder(
            record.manifest,
            settings=settings,
            resources=Resources(),
            work=self.runtime.work(record.plugin_id),
            legacy_bindings=LEGACY_BINDINGS,
            receiver_owners=self.receiver_owners(),
        )

    def receiver_owners(self):
        return {
            receiver["path"]: owner
            for owner, reg in self.runtime.snapshot().items()
            for receiver in reg.receivers
        }

    def record(self, owner: str):
        published = self.runtime.snapshot().get(owner)
        candidate = self.candidates.get(owner)
        if candidate is None or published is None or candidate[0].version != published.version:
            raise PluginRuntimeError("plugin_unavailable")
        return candidate

    def writer(self, owner: str) -> PluginProjectionWriter:
        published = self.runtime.snapshot().get(owner)
        if published is None:
            raise PluginRuntimeError("plugin_unavailable")
        alias = next(
            (
                item.registration.legacy_alias
                for item in published.descriptors
                if item.binding and item.registration.legacy_alias
            ),
            None,
        )
        return PluginProjectionWriter(owner, legacy_alias=alias, approved=LEGACY_BINDINGS)

    def archive_context(self, owner: str) -> ArchiveContext:
        db = Database(self.sessions, owner)
        return self.writer(owner).archive_context(
            self.sessions, context=ArchiveContext(transaction_session=db.session_for)
        )

    def archive(self, owner: str) -> PluginArchive:
        writer = self.writer(owner)
        return PluginArchive(
            self.sessions, writer.binding, self.admission, context=self.archive_context(owner)
        )

    def call(self, owner: str, http: sdk.HttpClient = OFFLINE) -> Call:
        record, settings = self.record(owner)
        empty = MappingProxyType({})
        return Call(
            PluginId(owner),
            settings,
            self.archive(owner),
            Database(self.sessions, owner),
            DevelopmentSecrets()
            if owner == self.development_owner
            else self.config.secrets(owner, record.manifest),
            self.runtime.work(owner),
            self.jobs.bind(owner),
            self.metrics.bind(owner),
            http,
            empty,
            empty,
            empty,
        )

    def ingress(self, source: IngressCall) -> Call:
        return replace(
            self.call(source.plugin_id),
            archive=source.archive,
            body=source.body,
            headers=source.headers,
            operation=source.operation,
            filename=source.filename,
        )

    def read(self, owner: str) -> sdk.CallContext:
        call = self.call(owner)
        archive = SimpleNamespace(query=call.archive.query, daily=call.archive.daily)
        return cast(
            sdk.CallContext,
            SimpleNamespace(
                plugin_id=call.plugin_id,
                archive=archive,
                settings=call.settings,
                db=Database(self.sessions, owner, readonly=True),
                work=call.work,
            ),
        )

    @contextmanager
    def read_tool(self, owner: str, authorized: Callable[[], bool]) -> Iterator[SimpleNamespace]:
        call = cast(SimpleNamespace, self.read(owner))
        record, _ = self.record(owner)
        active = self.runtime.work_guard(owner)
        access = ReadAccess(
            lambda: active() and authorized(),
            record.manifest["permissions"]["health_data"] != "none",
            True,
        )
        ledger = observer_ledger(owner, record.generation, "read_tool")
        try:
            call.health = BoundHealth(
                self.health_reads.bind(owner), access, ledger, None, issued=IssuedEvidence()
            )
            yield call
        finally:
            ledger.close()
