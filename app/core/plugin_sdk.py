"""Public API-1 injection contracts; setup only declares candidate registrations.

All adapters are supplied by composition. No SDK import constructs a client, session,
scheduler or engine. Permissions are declarations, never a Python security boundary.
"""

import re
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypeVar

from app.core.plugin_health_contract import (
    CivilWindow,
    Coverage,
    CoverageRead,
    DailyMetric,
    Day,
    Evidence,
    HealthMetric,
    HealthReadError,
    Page,
    Policy,
    Ref,
    ResultCode,
    Scope,
    Selection,
    SelectionGroup,
    SkippedArchive,
    Sleep,
)
from app.core.plugin_metric_contract import (
    HistoryDetail,
    HistoryItem,
    HistoryPage,
    MetricHistoryError,
    ParamMap,
    PreparedResult,
)
from app.core.plugin_sql_result import SqlError, SqlResult
from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    ArchiveBounds,
    ArchiveDigest,
    ArchivedRecord,
    Budgets,
    ByteProgress,
    Candidate,
    CandidateHandle,
    CandidateIdentity,
    CandidateKey,
    CatalogSnapshot,
    ConfigurationRequirements,
    DailyRead,
    DailyValue,
    DeviceCandidate,
    DeviceMerge,
    Effect,
    ExtensionKind,
    HeartRead,
    ImportProgress,
    ImportSummary,
    JsonObject,
    JsonValue,
    LegacySourceBinding,
    Localized,
    Manifest,
    MetricResult,
    OperationId,
    PayloadReceipt,
    PluginId,
    ProjectionKind,
    ProjectionOutput,
    ProjectionValues,
    PublicReceiver,
    RawRecord,
    ReadWindow,
    RecordReceipt,
    RegistryIdentity,
    Slot,
    SourceAvailability,
    SourceCandidate,
    SourceSelection,
    SyncEvent,
    UploadOptions,
    WebhookRegistration,
    WorkoutRecord,
)
from app.core.plugin_types import DailyReaderMetric as _DailyReaderMetric

__all__ = [
    "ApprovedReadTool",
    "Archive",
    "ArchiveBatch",
    "ArchiveBounds",
    "ArchiveDigest",
    "ArchiveReaders",
    "ArchivedRecord",
    "Budgets",
    "ByteProgress",
    "CallContext",
    "Callback",
    "Candidate",
    "CandidateHandle",
    "CandidateIdentity",
    "CandidateKey",
    "CatalogSnapshot",
    "CatalogStateStore",
    "CivilWindow",
    "ConfigurationRequirements",
    "Coverage",
    "CoverageRead",
    "DEFAULT_BUDGETS",
    "DailyMetric",
    "DailyRead",
    "DailyValue",
    "Database",
    "Day",
    "DeviceCandidate",
    "DeviceMerge",
    "Download",
    "DuplicatePolicy",
    "Effect",
    "Events",
    "Evidence",
    "Exporters",
    "ExtensionKind",
    "FrontendHost",
    "Health",
    "HealthCallContext",
    "HealthMetric",
    "HealthMetrics",
    "HealthReadError",
    "HeartRead",
    "HistoryDetail",
    "HistoryItem",
    "HistoryPage",
    "HttpClient",
    "HttpResponse",
    "ImportLimitExceeded",
    "ImportOperation",
    "ImportProgress",
    "ImportSummary",
    "Imports",
    "JobRegistrations",
    "Jobs",
    "JsonObject",
    "JsonValue",
    "LegacySourceBinding",
    "Lifecycle",
    "Localized",
    "ManagedWork",
    "Manifest",
    "MetricHistoryError",
    "MetricRegistrations",
    "MetricResult",
    "Metrics",
    "Normalizers",
    "Operation",
    "OperationId",
    "PLUGIN_API_VERSION",
    "Page",
    "ParamMap",
    "PayloadReceipt",
    "PluginContext",
    "PluginId",
    "Policy",
    "PreparedResult",
    "ProjectionKind",
    "ProjectionOutput",
    "ProjectionValues",
    "PublicReceiver",
    "RawRecord",
    "ReadToolArchive",
    "ReadToolContext",
    "ReadWindow",
    "Readers",
    "RecordReceipt",
    "Ref",
    "Registration",
    "RegistryIdentity",
    "Resources",
    "ResultCode",
    "Routes",
    "SUPPORTED_PLUGIN_APIS",
    "Scope",
    "SecretDescriptors",
    "Secrets",
    "Selection",
    "SelectionGroup",
    "Senders",
    "SkippedArchive",
    "Sleep",
    "SqlError",
    "SqlResult",
    "SourceAvailability",
    "SourceCandidate",
    "SourceSelection",
    "Sources",
    "SyncEvent",
    "Transaction",
    "UmayTools",
    "UploadOptions",
    "WebhookRegistration",
    "Webhooks",
    "WorkoutRecord",
    "registration_effect",
    "resolve_source_binding",
    "validate_registrations",
    "validate_webhook_registration",
]

PLUGIN_API_VERSION = 1
SUPPORTED_PLUGIN_APIS = (PLUGIN_API_VERSION,)

T = TypeVar("T")
type Callback = Callable[..., Awaitable[Any]]
type DuplicatePolicy = Callable[[Sequence[SourceCandidate]], SourceSelection]


class FrontendHost(Protocol):
    """Wire contract for the same-origin browser helpers; implemented by the UI host."""

    slot: Slot
    locale: Literal["tr", "en"]
    timezone: str

    def t(self, key: str) -> str: ...
    async def api(self, path: str, options: Mapping[str, Any] | None = None) -> Any: ...
    def subscribe(self, callback: Callable[[JsonObject], None]) -> Callable[[], None]: ...
    def operation(self, operation_id: OperationId) -> None: ...
    def requestLayout(self) -> None: ...
    async def upload(self, path: str, file: Any, options: UploadOptions) -> ImportSummary: ...
    def formatDate(self, value: str, options: Mapping[str, JsonValue]) -> str: ...
    def formatNumber(self, value: float, options: Mapping[str, JsonValue]) -> str: ...


class Lifecycle(Protocol):
    async def start(self) -> None: ...
    async def stop(self) -> None: ...


class Operation(Protocol):
    @property
    def id(self) -> OperationId: ...
    @property
    def cancelled(self) -> bool: ...
    async def progress(self, *, stage: str, completed: int, total: int | None = None) -> None: ...
    def check_cancelled(self) -> None: ...


class ImportLimitExceeded(ValueError):
    """A parser rejected an import at its configured input or output limit."""


class ImportOperation(Operation, Protocol):
    """Run a reviewed synchronous parser under the active registration's limits."""

    async def parse(
        self,
        chunks: AsyncIterator[bytes],
        parser: Callable[[Iterator[bytes]], Iterable[RawRecord]],
        consume: Callable[[Sequence[RawRecord]], Awaitable[Any]],
        *,
        encoding: str = "raw",
        member: str | None = None,
    ) -> int: ...


class Transaction(Protocol):
    """No commit/rollback method: the owning context controls the transaction."""

    async def execute(self, statement: str, parameters: Mapping[str, JsonValue]) -> SqlResult: ...


class Database(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[Transaction]: ...


class ArchiveBatch(Protocol):
    async def append_records(self, records: Sequence[RawRecord]) -> Sequence[RecordReceipt]: ...
    async def project(
        self, kind: ProjectionKind, values: ProjectionValues, *, record_id: str, key: str
    ) -> None: ...


class ReadToolArchive(Protocol):
    async def daily(self, kind: str, *, window: ReadWindow) -> Sequence[DailyRead]: ...
    async def query(
        self,
        kind: str,
        *,
        window: ReadWindow,
        limit: int = 50_000,
    ) -> Sequence[JsonObject]: ...


class Archive(ReadToolArchive, Protocol):
    async def append_payload(
        self,
        body: bytes,
        *,
        media_type: str,
        channel: str = "default",
        headers: Mapping[str, str] | None = None,
    ) -> PayloadReceipt: ...
    async def append_stream(
        self,
        chunks: AsyncIterator[bytes],
        *,
        operation: Operation,
        media_type: str = "application/octet-stream",
        channel: str = "default",
    ) -> PayloadReceipt: ...
    async def append_records(self, records: Sequence[RawRecord]) -> Sequence[RecordReceipt]: ...
    def batch(
        self, *, transaction: Transaction | None = None
    ) -> AbstractAsyncContextManager[ArchiveBatch]: ...
    def replay(
        self, kind: str, *, since: str, transaction: Transaction, page_size: int = 5000
    ) -> AsyncIterator[Sequence[ArchivedRecord]]: ...


class Secrets(Protocol):
    async def read(self, name: str) -> str | None: ...


class SecretDescriptors(Protocol):
    """Setup may inspect descriptors/presence, never read secret values."""

    def declared(self, name: str) -> bool: ...


class ManagedWork(Protocol):
    async def run(self, function: Callable[..., T], *args: Any) -> T: ...


class Resources(Protocol):
    def add(self, resource: T, *, close: Callable[[], Awaitable[None]]) -> T: ...


@dataclass(frozen=True)
class Download:
    body: bytes | AsyncIterator[bytes]
    media_type: str
    filename: str


class HttpResponse(Protocol):
    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    @property
    def body(self) -> bytes: ...


class HttpClient(Protocol):
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        json: JsonValue = None,
        idempotency_key: str | None = None,
    ) -> HttpResponse: ...
    async def post(self, url: str, *, json: JsonValue) -> HttpResponse: ...


class Jobs(Protocol):
    async def enqueue(self, local_id: str, *, dedupe_key: str) -> OperationId: ...


class Metrics(Protocol):
    async def refresh(self, local_id: str) -> None: ...


class HealthMetrics(Metrics, Protocol):
    async def refresh(self, local_id: str, *, window: CivilWindow | None = None) -> None: ...

    def result(
        self,
        *,
        value: int | float | None,
        inputs: tuple[Ref, ...],
        parameters: ParamMap,
        missing_reason: ResultCode | None = None,
        uncertainty: ResultCode | None = None,
    ) -> PreparedResult: ...

    async def history(
        self,
        local_id: str,
        *,
        window: CivilWindow | None = None,
        limit: int = 20,
        cursor: str | None = None,
        detail: HistoryDetail = "full",
    ) -> HistoryPage: ...


class Health(Protocol):
    async def daily(
        self, metric: DailyMetric, *, window: CivilWindow, contract_version: int = 1
    ) -> Page[Day]: ...

    async def sleep_sessions(
        self, *, window: CivilWindow, contract_version: int = 1, include_roles: bool = False
    ) -> Page[Sleep]: ...

    async def coverage(
        self, metric: HealthMetric, *, window: CivilWindow, contract_version: int = 1
    ) -> CoverageRead: ...


class _CallFields(Protocol):
    plugin_id: PluginId
    path: Mapping[str, str]
    query: Mapping[str, str]
    json: JsonValue
    body: bytes
    headers: Mapping[str, str]  # Private, allowlisted descriptive evidence only.
    filename: str | None  # Decoded basename for file imports, never an owner path.
    settings: Mapping[str, JsonValue]
    archive: Archive
    db: Database
    secrets: Secrets
    work: ManagedWork
    http: HttpClient
    jobs: Jobs
    operation: Operation | None

    def download(
        self,
        body: bytes | AsyncIterator[bytes],
        *,
        media_type: str,
        filename: str,
    ) -> Download: ...


class CallContext(_CallFields, Protocol):
    metrics: Metrics


class HealthCallContext(_CallFields, Protocol):
    """Context for a metric callback, scheduled job or private route with health access."""

    health: Health
    metrics: HealthMetrics


class ReadSourceHttp(Protocol):
    async def request(self, method: Literal["GET"], url: str) -> HttpResponse: ...


class ApprovedReadRoute(Protocol):
    """Additional fields on a GET route admitted with an approved source."""

    read_source_url: str | None
    http: ReadSourceHttp


class ReadToolContext(Protocol):
    """Context for a read-effect Umay tool. DB transactions are read-only."""

    plugin_id: PluginId
    settings: Mapping[str, JsonValue]
    archive: ReadToolArchive
    db: Database
    work: ManagedWork
    health: Health


class ApprovedReadTool(ReadToolContext, Protocol):
    """Read tool context when the installed release has an active source grant."""

    read_source_url: str
    http: ReadSourceHttp


@dataclass(frozen=True)
class ArchiveReaders:
    """Provider-neutral equivalent; callbacks receive injected call/window values."""

    name: str
    heart_rate: Callable[[CallContext, ReadWindow], Awaitable[HeartRead]] | None = None
    workouts: Callable[[CallContext, ReadWindow], Awaitable[Sequence[WorkoutRecord]]] | None = None
    daily: Callable[[CallContext, ReadWindow], Awaitable[Sequence[DailyRead]]] | None = None
    archive_bounds: Callable[[CallContext, ReadWindow], Awaitable[ArchiveBounds]] | None = None


class Routes(Protocol):
    def add(
        self,
        method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
        path: str,
        callback: Callback,
        *,
        input_schema: dict | None = None,
        query_fields: dict | None = None,
        max_body_bytes: int = 1024 * 1024,
    ) -> None: ...


class Sources(Protocol):
    def add(
        self, local_id: str, *, pull: Callback, label: Localized, legacy_alias: str | None = None
    ) -> None: ...


class Normalizers(Protocol):
    def add(self, local_id: str, callback: Callback) -> None: ...


class Readers(Protocol):
    def add(
        self,
        local_id: str,
        *,
        source_code: str,
        label: Localized,
        daily: Callable[[CallContext, ReadWindow], Awaitable[Sequence[DailyRead]]] | None = None,
        daily_metrics: Sequence[_DailyReaderMetric] | None = None,
        heart_rate: Callable[[CallContext, ReadWindow], Awaitable[HeartRead]] | None = None,
        workouts: Callable[[CallContext, ReadWindow], Awaitable[Sequence[WorkoutRecord]]]
        | None = None,
        archive_bounds: Callable[[CallContext, ReadWindow], Awaitable[ArchiveBounds]] | None = None,
        devices: Callable[[CallContext, ReadWindow], Awaitable[Sequence[DeviceCandidate]]]
        | None = None,
        merge_devices: Callable[[Sequence[DeviceCandidate]], Sequence[DeviceMerge]] | None = None,
        availability: Callable[[CallContext, ReadWindow], Awaitable[SourceAvailability]]
        | None = None,
        duplicate_policy: DuplicatePolicy | None = None,
        source_match: DuplicatePolicy | None = None,
        legacy_alias: str | None = None,
    ) -> None: ...


class JobRegistrations(Protocol):
    def add(
        self,
        local_id: str,
        callback: Callback,
        *,
        interval_seconds: int | None = None,
        cron: Mapping[str, str] | None = None,
        max_instances: int = 1,
        coalesce: bool = True,
        misfire_grace_seconds: int = 3600,
        timeout_seconds: int = 300,
    ) -> None: ...


class Events(Protocol):
    def subscribe(self, event: Literal["sync.completed"], callback: Callback) -> None: ...


class Imports(Protocol):
    def add(
        self,
        local_id: str,
        callback: Callable[
            [CallContext, AsyncIterator[bytes], ImportOperation], Awaitable[ImportSummary]
        ],
        *,
        media_types: Sequence[str],
        max_upload_bytes: int,
        max_uncompressed_bytes: int,
    ) -> None: ...


class Webhooks(Protocol):
    def add(
        self,
        local_id: str,
        callback: Callback,
        *,
        secret: str,
        max_body_bytes: int = 1024 * 1024,
        requests_per_minute: int = 30,
    ) -> None: ...


class Exporters(Protocol):
    def add(self, local_id: str, callback: Callback) -> None: ...


class Senders(Protocol):
    def add(self, local_id: str, callback: Callback, *, hosts: Sequence[str]) -> None: ...


class MetricRegistrations(Protocol):
    """Register callbacks whose numeric results include nonempty evidence references."""

    def add(
        self,
        local_id: str,
        callback: Callback,
        *,
        unit: str,
        method_version: str,
    ) -> None: ...


class UmayTools(Protocol):
    def add(
        self,
        local_id: str,
        callback: Callback,
        *,
        description: Localized,
        input_schema: dict,
        effect: Effect = "read",
    ) -> None: ...


class PluginContext(Protocol):
    plugin_id: PluginId
    settings: Mapping[str, JsonValue]
    budgets: Budgets
    secrets: SecretDescriptors
    resources: Resources
    work: ManagedWork
    routes: Routes
    sources: Sources
    normalizers: Normalizers
    readers: Readers
    jobs: JobRegistrations
    events: Events
    imports: Imports
    webhooks: Webhooks
    exporters: Exporters
    senders: Senders
    metrics: MetricRegistrations
    umay: UmayTools


class CatalogStateStore(Protocol):
    """Persistence owns compare-and-swap/high-water atomicity, including notices."""

    async def read(self, origin: RegistryIdentity) -> tuple[CatalogSnapshot, bytes] | None: ...
    async def accept(
        self,
        snapshot: CatalogSnapshot,
        raw: bytes,
        *,
        previous: CatalogSnapshot | None,
    ) -> None: ...


@dataclass(frozen=True)
class Registration:
    kind: ExtensionKind
    local_id: str
    callback: Callback
    effect: Effect = "read"
    webhook: WebhookRegistration | None = None
    legacy_alias: str | None = None
    method: str | None = None
    hosts: tuple[str, ...] | None = None
    source_code: str | None = None


def registration_effect(
    kind: ExtensionKind, *, effect: Effect = "read", method: str | None = None
) -> Effect:
    """Classify a registration from the callback kind and the actual route method."""
    if kind in {"exporters", "senders", "imports", "webhooks", "sources", "jobs"}:
        return "write"
    if kind == "routes":
        if method in ("GET", "HEAD"):
            return "read"
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            return "write"
        from app.core.plugin_validation import fail

        fail("invalid_route_method")
    return effect


def validate_registration_authority(
    manifest: Manifest,
    registration: Registration,
    legacy_bindings: Mapping[str, LegacySourceBinding] | None,
) -> None:
    from app.core.plugin_validation import fail

    if registration.kind == "senders":
        hosts = registration.hosts
        if not hosts:
            fail("missing_sender_hosts")
        if any(host not in manifest["permissions"]["outbound_hosts"] for host in hosts):
            fail("undeclared_sender_host")
    if registration.legacy_alias is not None or registration.source_code is not None:
        if registration.kind != "sources":
            fail("legacy_binding_kind")
        binding = resolve_source_binding(manifest["id"], registration.legacy_alias, legacy_bindings)
        if registration.source_code is not None and registration.source_code != binding.source_code:
            fail("source_code_binding_mismatch")


def validate_registrations(
    manifest: Manifest,
    registrations: Sequence[Registration],
    *,
    legacy_bindings: Mapping[str, LegacySourceBinding] | None = None,
    receiver_owners: Mapping[str, str] | None = None,
) -> None:
    """Check setup against a validated manifest and the current host ownership policy."""
    from app.core.plugin_manifest import validate_public_receivers
    from app.core.plugin_paths import tool_name
    from app.core.plugin_validation import fail

    validate_public_receivers(manifest, receiver_owners=receiver_owners)
    declared = set(manifest["extensions"])
    seen = set()
    present = {"frontend"} if "frontend" in manifest else set()
    public_handlers = {item["handler"] for item in manifest.get("public_receivers", [])}
    for registration in registrations:
        if registration.kind not in declared:
            fail("undeclared_registration")
        if registration.kind != "webhooks" or registration.local_id not in public_handlers:
            tool_name(manifest["id"], registration.local_id)
        identity = (registration.kind, registration.local_id)
        if identity in seen:
            fail("registration_collision")
        seen.add(identity)
        present.add(registration.kind)
        effect = registration.effect
        required_effect = registration_effect(
            registration.kind, effect=effect, method=registration.method
        )
        if effect not in {"read", "write"} or effect != required_effect:
            fail("invalid_effect")
        validate_registration_authority(manifest, registration, legacy_bindings)
        validate_webhook_registration(manifest, registration)
    if declared - present:
        fail("missing_declared_registration")
    if any(("webhooks", handler) not in seen for handler in public_handlers):
        fail("missing_public_receiver_registration")
    validate_read_source_registration(manifest, registrations)


def validate_read_source_registration(
    manifest: Manifest, registrations: Sequence[Registration]
) -> None:
    from app.core.plugin_validation import fail

    if (
        "read_source" in manifest
        and "routes" not in manifest["extensions"]
        and not any(reg.kind == "umay_tools" and reg.effect == "read" for reg in registrations)
    ):
        fail("read_source_permissions")


def resolve_source_binding(
    plugin_id: str,
    legacy_alias: str | None = None,
    approved: Mapping[str, LegacySourceBinding] | None = None,
) -> LegacySourceBinding:
    """Only a host-reviewed identity map can retain a legacy provider/key namespace."""
    from app.core.plugin_validation import fail

    if legacy_alias is None:
        return LegacySourceBinding(
            plugin_id, f"PLUGIN:{plugin_id}", f"plugin:{plugin_id}:", plugin_id
        )
    binding = (approved or {}).get(legacy_alias)
    if binding is None or binding.plugin_id != plugin_id:
        fail("unapproved_legacy_binding")
    return binding


def validate_webhook_registration(manifest: Manifest, registration: Registration) -> None:
    from app.core.plugin_validation import fail

    options = registration.webhook
    if registration.kind != "webhooks":
        if options is not None:
            fail("webhook_registration_kind")
        return
    if options is None:
        fail("missing_webhook_options")
    if re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", registration.local_id) is None:
        fail("invalid_webhook_handler")
    if type(options.requests_per_minute) is not int or not 1 <= options.requests_per_minute <= 1000:
        fail("webhook_rate_limit")
    if type(options.max_body_bytes) is not int or options.max_body_bytes < 1:
        fail("webhook_body_limit")
    if options.secret not in {item["name"] for item in manifest.get("secrets", [])}:
        fail("webhook_secret")
    for receiver in manifest.get("public_receivers", []):
        if receiver["handler"] == registration.local_id and (
            receiver["secret"],
            receiver["max_body_bytes"],
            receiver["requests_per_minute"],
        ) != (options.secret, options.max_body_bytes, options.requests_per_minute):
            fail("public_receiver_registration_mismatch")
        if receiver["secret"] == options.secret and receiver["handler"] != registration.local_id:
            fail("public_receiver_secret_reused")
