"""Public providers service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        apple_archive,
        apple_coverage,
        apple_import,
        apple_import_status,
        apple_normalize,
        apple_normalize_rows,
        apple_normalize_validation,
        apple_normalize_values,
        apple_projection_sets,
        apple_raw_reading,
        apple_readers,
        apple_receiver,
        apple_sleep,
        apple_step_buckets,
        apple_steps,
        apple_workouts,
        credentials,
        demo_archive,
        demo_data,
        discovery,
        fit_decode,
        fit_import,
        fit_records,
        fit_track_columns,
        fit_track_summary,
        fit_track_thinning,
        fit_track_values,
        fit_tracks,
        garmin_activity_files,
        garmin_activity_identity,
        garmin_activity_state,
        garmin_bounded,
        garmin_checkpoints,
        garmin_current,
        garmin_daily_input,
        garmin_daily_state,
        garmin_daily_summary,
        garmin_daily_values,
        garmin_file_archive,
        garmin_health,
        garmin_heart_values,
        garmin_ingestion,
        garmin_kinds,
        garmin_membership,
        garmin_normalization,
        garmin_normalize,
        garmin_normalize_types,
        garmin_normalize_writing,
        garmin_pull,
        garmin_readers,
        garmin_sleep_values,
        garmin_steps,
        garmin_time,
        garmin_time_state,
        garmin_track_sources,
        garmin_track_view,
        garmin_tracks,
        garmin_versions,
        garmin_workout_inputs,
        garmin_workout_values,
        ingestion,
        ingestion_contracts,
        ingestion_readers,
        plugin_import_limits,
        plugin_import_parsing,
        plugin_import_zip,
        plugin_imports,
        plugin_ingress,
        plugin_projection,
        plugin_projection_reading,
        plugin_sources,
        plugin_webhooks,
    )
    from .apple_workouts import relayed_workouts as relayed_workouts
    from .garmin_health import GarminHealthSnapshot as GarminHealthSnapshot
    from .garmin_health import read_health as read_health
    from .garmin_pull import GarminPull as GarminPull
    from .garmin_pull import cron_fields as cron_fields
    from .garmin_readers import archive_summary as archive_summary
    from .ingestion_readers import APPLE_ARCHIVE as APPLE_ARCHIVE
    from .ingestion_readers import ARCHIVES as ARCHIVES
    from .ingestion_readers import ARCHIVES_WITH_APPLE as ARCHIVES_WITH_APPLE
    from .ingestion_readers import GOOGLE_ARCHIVE as GOOGLE_ARCHIVE
    from .ingestion_readers import active_archives as active_archives

__all__ = [
    "apple_archive",
    "apple_coverage",
    "apple_import",
    "apple_import_status",
    "apple_normalize",
    "apple_normalize_rows",
    "apple_normalize_validation",
    "apple_normalize_values",
    "apple_projection_sets",
    "apple_raw_reading",
    "apple_readers",
    "apple_receiver",
    "apple_sleep",
    "apple_step_buckets",
    "apple_steps",
    "apple_workouts",
    "credentials",
    "demo_archive",
    "demo_data",
    "discovery",
    "fit_decode",
    "fit_import",
    "fit_records",
    "fit_track_columns",
    "fit_track_summary",
    "fit_track_thinning",
    "fit_track_values",
    "fit_tracks",
    "garmin_activity_files",
    "garmin_activity_identity",
    "garmin_activity_state",
    "garmin_bounded",
    "garmin_checkpoints",
    "garmin_current",
    "garmin_daily_input",
    "garmin_daily_state",
    "garmin_daily_summary",
    "garmin_daily_values",
    "garmin_file_archive",
    "garmin_health",
    "garmin_heart_values",
    "garmin_ingestion",
    "garmin_kinds",
    "garmin_membership",
    "garmin_normalization",
    "garmin_normalize",
    "garmin_normalize_types",
    "garmin_normalize_writing",
    "garmin_pull",
    "garmin_readers",
    "garmin_sleep_values",
    "garmin_steps",
    "garmin_time",
    "garmin_time_state",
    "garmin_track_sources",
    "garmin_track_view",
    "garmin_tracks",
    "garmin_versions",
    "garmin_workout_inputs",
    "garmin_workout_values",
    "ingestion",
    "ingestion_contracts",
    "ingestion_readers",
    "plugin_import_limits",
    "plugin_import_parsing",
    "plugin_import_zip",
    "plugin_imports",
    "plugin_ingress",
    "plugin_projection",
    "plugin_projection_reading",
    "plugin_sources",
    "plugin_webhooks",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "relayed_workouts": "apple_workouts",
    "GarminHealthSnapshot": "garmin_health",
    "read_health": "garmin_health",
    "GarminPull": "garmin_pull",
    "cron_fields": "garmin_pull",
    "archive_summary": "garmin_readers",
    "APPLE_ARCHIVE": "ingestion_readers",
    "ARCHIVES": "ingestion_readers",
    "ARCHIVES_WITH_APPLE": "ingestion_readers",
    "GOOGLE_ARCHIVE": "ingestion_readers",
    "active_archives": "ingestion_readers",
}


def __getattr__(name: str) -> Any:
    if name in _CONTRACT:
        # Not cached: like ``from .module import name`` inside a function, every access reads
        # the module's current attribute.
        return getattr(import_module(f"{__name__}.{_CONTRACT[name]}"), name)
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(f"{__name__}.{name}")
    globals()[name] = module
    return module
