"""API-1 wire values and immutable candidate/evidence identifiers.

This module has no host service dependencies. Values crossing a persistence boundary
retain their own identity; an operation ID never substitutes for a consent handle.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal, NewType, NotRequired, TypedDict, get_args


@dataclass(frozen=True)
class ActivationLease:
    operation_id: str
    plugin_id: str
    generation: int
    boot_generation: int
    fencing_token: int


class PluginStateError(ValueError):
    """A stable, value-free failure category."""


class ActivationBusy(PluginStateError):
    """Another operation owns the slot. No operation was created by this claim."""


PluginId = NewType("PluginId", str)
CandidateHandle = NewType("CandidateHandle", str)
OperationId = NewType("OperationId", str)
ArchiveDigest = NewType("ArchiveDigest", str)
ManifestDigest = NewType("ManifestDigest", str)
SnapshotDigest = NewType("SnapshotDigest", str)
RegistryIdentity = NewType("RegistryIdentity", str)
ActorId = NewType("ActorId", str)
type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]
type Effect = Literal["read", "write"]
type ExtensionKind = Literal[
    "routes",
    "sources",
    "jobs",
    "imports",
    "webhooks",
    "exporters",
    "senders",
    "metrics",
    "umay_tools",
    "frontend",
]
type PluginState = Literal[
    "staged",
    "migrating",
    "pending_restart",
    "starting",
    "active",
    "disabled",
    "failed",
    "removed",
]
type OperationAction = Literal[
    "install", "update", "enable", "disable", "remove", "settings", "secret"
]
type OperationStatus = Literal[
    "pending", "running", "succeeded", "failed", "cancelled", "incomplete"
]
type Slot = Literal["overview.card", "system.panel", "plugin.page"]


class Localized(TypedDict):
    tr: str
    en: str


class Compatibility(TypedDict):
    healthos_min: str
    healthos_max_exclusive: str
    plugin_api: Literal[1]


class Publisher(TypedDict):
    owner_id: int
    repository_id: int
    repository: str


class MigrationFile(TypedDict):
    path: str
    sha256: str


class AppliedRevision(MigrationFile):
    revision: str
    parents: list[str]


class Release(TypedDict):
    version: str
    tag: str
    commit: str
    sha256: str
    compatibility: Compatibility
    publisher: Publisher
    migrations: list[MigrationFile]


class SecurityNotice(TypedDict):
    version: str
    sha256: str
    state: Literal["withdrawn", "revoked"]
    reason: Localized
    changed_at: str
    replacement_version: NotRequired[str]


class RegistryEntry(TypedDict):
    id: str
    name: Localized
    description: Localized
    repository: str
    publisher: Publisher
    listed: bool
    releases: list[Release]
    security_status: list[SecurityNotice]


class RegistryIndex(TypedDict):
    schema_version: Literal[1]
    generated_at: str
    generation: int
    plugins: list[RegistryEntry]


class Permissions(TypedDict):
    health_data: Literal["none", "read", "write"]
    secrets: bool
    outbound_hosts: list[str]
    purposes: Localized


class SecretDescriptor(TypedDict):
    name: str
    title: Localized
    min_length: int
    description: NotRequired[Localized]
    required_for_activation: NotRequired[bool]


class PublicReceiver(TypedDict):
    handler: str
    method: Literal["POST"]
    path: str
    secret: str
    max_body_bytes: int
    requests_per_minute: int


@dataclass(frozen=True)
class WebhookRegistration:
    secret: str
    max_body_bytes: int = 1024 * 1024
    requests_per_minute: int = 30


@dataclass(frozen=True)
class LegacySourceBinding:
    plugin_id: str
    provider: str
    key_prefix: str
    source_code: str


class FrontendDescriptor(TypedDict):
    module: str
    assets: NotRequired[list[str]]
    slots: list[Slot]
    strings: Localized
    styles: NotRequired[list[str]]


class MigrationDescriptor(TypedDict):
    directory: str
    head: str


class ReadSource(TypedDict):
    name: str
    purpose: Localized
    secret: str


class Manifest(TypedDict):
    manifest_version: Literal[1]
    id: str
    name: Localized
    description: Localized
    version: str
    repository: str
    license: str
    authors: list[str]
    entrypoint: str
    compatibility: Compatibility
    extensions: list[ExtensionKind]
    permissions: Permissions
    requires_packages: NotRequired[list[str]]
    settings_schema: NotRequired[dict]
    secrets: NotRequired[list[SecretDescriptor]]
    public_receivers: NotRequired[list[PublicReceiver]]
    read_source: NotRequired[ReadSource]
    frontend: NotRequired[FrontendDescriptor]
    migrations: NotRequired[MigrationDescriptor]


@dataclass(frozen=True)
class Budgets:
    startup_seconds: int = 30
    callback_seconds: int = 30
    shutdown_seconds: int = 10
    job_seconds: int = 300
    min_job_interval_seconds: int = 60
    json_input_bytes: int = 1024 * 1024
    json_output_bytes: int = 64 * 1024
    writes_per_minute: int = 30
    metric_days: int = 90
    metric_records: int = 50_000
    metric_input_bytes: int = 16 * 1024 * 1024
    http_connect_seconds: int = 5
    http_read_seconds: int = 30
    http_response_bytes: int = 8 * 1024 * 1024
    metadata_bytes: int = 4 * 1024 * 1024
    code_compressed_bytes: int = 32 * 1024 * 1024
    code_uncompressed_bytes: int = 128 * 1024 * 1024
    code_file_bytes: int = 16 * 1024 * 1024
    code_entries: int = 10_000
    code_ratio: int = 100
    code_extract_seconds: int = 60
    grant_seconds: int = 120
    snapshot_max_age_seconds: int = 24 * 3600
    snapshot_clock_skew_seconds: int = 300


DEFAULT_BUDGETS = Budgets()


@dataclass(frozen=True)
class CandidateIdentity:
    actor: ActorId
    session_hash: str
    registry: RegistryIdentity
    snapshot_generation: int
    snapshot_digest: SnapshotDigest
    plugin_id: PluginId
    version: str
    commit: str
    archive_digest: ArchiveDigest
    manifest_digest: ManifestDigest


@dataclass(frozen=True)
class Candidate:
    handle: CandidateHandle
    identity: CandidateIdentity
    expires_at: datetime


@dataclass(frozen=True)
class CatalogSnapshot:
    registry: RegistryIdentity
    generation: int
    digest: SnapshotDigest
    generated_at: datetime
    verified_at: datetime


type CatalogDocument = tuple[CatalogSnapshot, bytes]


@dataclass(frozen=True)
class ConfigurationRequirements:
    missing_settings: tuple[str, ...] = ()
    missing_secrets: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return not self.missing_settings and not self.missing_secrets


@dataclass(frozen=True)
class PayloadReceipt:
    id: str
    sha256: str
    size_bytes: int
    complete: bool = True


@dataclass(frozen=True)
class RecordReceipt:
    id: str
    content_hash: str
    duplicate: bool = False


class RawRecord(TypedDict):
    key: str
    kind: str
    body: JsonValue
    payload_id: NotRequired[str]
    channel: NotRequired[str]
    source_name: NotRequired[str]
    device: NotRequired[JsonObject]
    start_time: NotRequired[str]
    end_time: NotRequired[str]
    source_timezone: NotRequired[str]


class ArchivedRecord(RawRecord):
    record_id: str
    provider: str
    source: str
    content_hash: str


@dataclass(frozen=True)
class ReadWindow:
    start: datetime
    stop: datetime
    timezone: str = "UTC"
    metrics: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()


class WorkoutRecord(TypedDict):
    id: str
    exercise_type: str | None
    start_time: datetime
    end_time: datetime
    duration_seconds: float | None
    calories_kcal: float | None
    distance_meters: float | None
    source_code: str
    provider: str
    has_track: NotRequired[bool]


DailyReaderMetric = Literal["resting_bpm", "hrv_ms", "steps", "spo2", "sleep_seconds"]
DAILY_READER_METRICS = get_args(DailyReaderMetric)
DailyValueDefinition = Literal["RMSSD", "SDNN", "daily_average", "mean_distinct_timestamps"]


@dataclass(frozen=True)
class DailyValue:
    value: float | None
    source: str
    provider: str
    sleep_assumptions: tuple[str, ...] = ()
    definition: DailyValueDefinition | None = None


@dataclass(frozen=True)
class DailyRead:
    days: dict[date, dict[str, DailyValue]]
    step_hours: list[float | None] | None = None


@dataclass(frozen=True)
class HeartRead:
    samples: list[tuple[datetime, float, str]]
    summary_source: str | None
    resolve_minutes: bool = False
    activity_windows: list[tuple[datetime, datetime]] = field(default_factory=list)
    activity_source: str | None = None


@dataclass(frozen=True)
class ArchiveBounds:
    earliest: date | None = None
    latest: date | None = None


@dataclass(frozen=True)
class SourceCandidate:
    identity: str  # Record ID; qualified by source and provider, never globally unique.
    provider: str
    source: str
    values: Mapping[str, JsonValue]
    start_time: datetime | None = None
    end_time: datetime | None = None


@dataclass(frozen=True, order=True)
class CandidateKey:
    source: str
    provider: str
    record_id: str


@dataclass(frozen=True)
class SourceSelection:
    selected: tuple[CandidateKey, ...]
    secondary: tuple[CandidateKey, ...] = ()
    holders: tuple[tuple[CandidateKey, CandidateKey], ...] = ()


@dataclass(frozen=True)
class DeviceCandidate:
    identity: CandidateKey
    name: str
    previous_names: tuple[str, ...] = ()
    model: str | None = None
    form_factor: Literal["watch", "phone", "tablet", "other"] = "other"
    first_import: datetime | None = None
    last_import: datetime | None = None
    last_data: datetime | None = None
    channels: tuple[str, ...] = ()
    record_counts: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class DeviceMerge:
    primary: CandidateKey
    members: tuple[CandidateKey, ...]
    providers: tuple[str, ...]
    last_data: datetime | None


@dataclass(frozen=True)
class SourceAvailability:
    source: str
    provider: str
    available: bool
    bounds: ArchiveBounds
    reason: Literal["empty", "disabled", "unavailable"] | None = None


type ProjectionKind = Literal[
    "steps",
    "distance",
    "energy_expenditure",
    "heart_rate",
    "resting_heart_rate",
    "heart_rate_variability",
    "oxygen_saturation",
    "respiratory_rate",
    "vo2_max",
    "weight",
    "temperature",
    "sleep_sessions",
    "exercise_sessions",
    "scalar_metrics",
]


class ProjectionValues(TypedDict):
    start_time: datetime
    end_time: NotRequired[datetime]  # Required for activity, sleep and exercise intervals.
    value: NotRequired[float | None]  # Null only for scalar category measurements.
    unit: NotRequired[str | None]  # Null only for generic scalar measurements.
    metric_type: NotRequired[str]
    stage: NotRequired[str]
    exercise_type: NotRequired[str]
    duration_seconds: NotRequired[float | None]
    deep_sleep_seconds: NotRequired[float | None]
    light_sleep_seconds: NotRequired[float | None]
    rem_sleep_seconds: NotRequired[float | None]
    awake_seconds: NotRequired[float | None]
    efficiency: NotRequired[float | None]
    calories_kcal: NotRequired[float | None]
    distance_meters: NotRequired[float | None]
    metrics: NotRequired[JsonObject]
    scalar_summary: NotRequired[JsonObject]
    activity_summary: NotRequired[JsonObject]
    attributes: NotRequired[JsonObject]  # Generic scalar category/metadata evidence.


@dataclass(frozen=True)
class ProjectionOutput:
    kind: ProjectionKind
    key: str
    record_id: str  # Durable raw version receipt; the host supplies provider/provenance.
    values: ProjectionValues


class ImportSummary(TypedDict):
    status: str
    records: int
    new: int
    rows: int
    skipped: int
    invalid: int


@dataclass(frozen=True)
class ImportProgress:
    operation_id: OperationId
    stage: Literal["transfer", "processing", "complete", "failed", "cancelled"]
    completed: int
    total: int | None = None
    summary: ImportSummary | None = None


class ByteProgress(TypedDict):
    completed: int
    total: int | None


class UploadOptions(TypedDict):
    onProgress: Callable[[ByteProgress], None]
    signal: NotRequired[object]


@dataclass(frozen=True)
class SyncEvent:
    id: str
    source: str
    window: ReadWindow
    counts: Mapping[str, int]


@dataclass(frozen=True)
class MetricResult:
    """Numeric values require nonempty evidence references; missing values require a reason."""

    value: float | None
    unit: str
    method_version: str
    evidence: tuple[str, ...]
    uncertainty: str | None = None
    missing_reason: str | None = None
