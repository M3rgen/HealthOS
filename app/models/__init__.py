# Register plugin tables and the coverage cell triggers in the core metadata.
from app.models import (  # noqa: F401
    coverage_invalidation,
    plugin_archive,
    plugin_metric_history,
    plugin_projection,
    plugins,
)
from app.models import derived_invalidation as derived_invalidation
from app.models import heart_invalidation as heart_invalidation
from app.models import identity_guards as identity_guards
from app.models import step_invalidation as step_invalidation
from app.models.apple import AppleImport, ApplePayload, AppleRawRecord, AppleSource
from app.models.apple_packages import AppleImportPackage, AppleImportPackageMember
from app.models.archive_redactions import ArchiveRedaction
from app.models.context_journal import ContextJournalEntry, ContextJournalLabel
from app.models.coverage_projection import (
    CoverageDirty,
    CoverageHour,
    CoverageProjectionState,
    CoverageSource,
)
from app.models.derived import DerivedDay
from app.models.garmin import GarminApiResponse, GarminPullState, GarminRawRecord
from app.models.garmin_files import GarminActivityFile, GarminActivityFileResult
from app.models.garmin_tracks import GarminTrack, GarminTrackSession
from app.models.health import (
    ActiveZoneMinute,
    Distance,
    EnergyExpenditure,
    ExerciseSession,
    HeartRate,
    HeartRateVariability,
    OxygenSaturation,
    RespiratoryRate,
    RestingHeartRate,
    ScalarMetric,
    SleepSession,
    Steps,
    Temperature,
    Vo2Max,
    Weight,
)
from app.models.heart_projection import HeartHour, HeartPending, HeartProjectionState
from app.models.identity_tables import (
    IdentityReconcileState,
    RawHealthDataIdentity,
    RawHealthDataSupersession,
    RawSourceChain,
    RawSourceChainEvent,
    RawSourcePair,
    RawSourceSighting,
)
from app.models.manual import ManualMeasurement, ManualWorkout
from app.models.manual_flags import ManualMeasurementFlagEvent
from app.models.oauth_credentials import GoogleAccountRebindEvent, OAuthCredentialVersion
from app.models.package_imports import PackageImport
from app.models.plan import PlanState, PlanVersion
from app.models.profile import UserProfile
from app.models.raw_pending_miss import RawHealthDataPendingMiss
from app.models.raw_rejections import (
    RawHealthDataRejection,
    RawRejectionAck,
    RetrievalEventRejection,
)
from app.models.raw_seen import RawHealthDataSeen
from app.models.raw_versions import RawApiResponse, RawHealthDataEvent, RawHealthDataVersion
from app.models.reconciliation import ReconciliationResult, ReconciliationRun
from app.models.retrieval import RetrievalCheckpoint, RetrievalEvent, RetrievalReceipt
from app.models.settings import AppearanceSettings, DisplayPreferences
from app.models.sleep_choices import SleepMainChoiceEvent
from app.models.state import (
    BackfillJob,
    FetchRound,
    OAuthToken,
    RawHealthData,
    ReliabilityState,
    SyncState,
    WebhookBatchItem,
    WebhookEvent,
    WebhookNotification,
)
from app.models.step_projection import StepHour, StepPending, StepProjectionState
from app.models.webhook_status import WebhookStatusEvent

__all__ = [
    "AppleImport",
    "AppleImportPackage",
    "AppleImportPackageMember",
    "ApplePayload",
    "AppleRawRecord",
    "AppleSource",
    "ArchiveRedaction",
    "PackageImport",
    "PlanState",
    "PlanVersion",
    "CoverageDirty",
    "CoverageHour",
    "CoverageProjectionState",
    "CoverageSource",
    "ContextJournalEntry",
    "ContextJournalLabel",
    "DerivedDay",
    "HeartHour",
    "HeartPending",
    "HeartProjectionState",
    "ManualMeasurement",
    "ManualMeasurementFlagEvent",
    "ManualWorkout",
    "ActiveZoneMinute",
    "AppearanceSettings",
    "DisplayPreferences",
    "UserProfile",
    "BackfillJob",
    "Distance",
    "EnergyExpenditure",
    "ExerciseSession",
    "FetchRound",
    "GarminApiResponse",
    "GarminActivityFile",
    "GarminActivityFileResult",
    "GarminTrack",
    "GarminTrackSession",
    "GarminPullState",
    "GarminRawRecord",
    "HeartRate",
    "HeartRateVariability",
    "IdentityReconcileState",
    "OAuthToken",
    "OAuthCredentialVersion",
    "GoogleAccountRebindEvent",
    "OxygenSaturation",
    "RespiratoryRate",
    "RestingHeartRate",
    "RawApiResponse",
    "RawHealthData",
    "RawHealthDataEvent",
    "RawHealthDataSeen",
    "RawHealthDataPendingMiss",
    "RawHealthDataRejection",
    "RawHealthDataIdentity",
    "RawHealthDataSupersession",
    "RawHealthDataVersion",
    "RawRejectionAck",
    "RawSourceChain",
    "RawSourceChainEvent",
    "RawSourcePair",
    "RawSourceSighting",
    "ReliabilityState",
    "ReconciliationResult",
    "ReconciliationRun",
    "RetrievalCheckpoint",
    "RetrievalEvent",
    "RetrievalEventRejection",
    "RetrievalReceipt",
    "ScalarMetric",
    "SleepSession",
    "SleepMainChoiceEvent",
    "Steps",
    "StepHour",
    "StepPending",
    "StepProjectionState",
    "SyncState",
    "Temperature",
    "Vo2Max",
    "WebhookEvent",
    "WebhookBatchItem",
    "WebhookNotification",
    "WebhookStatusEvent",
    "Weight",
]
