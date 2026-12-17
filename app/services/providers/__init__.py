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
        apple_packages,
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
        explanation_exclusions,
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
        garmin_daily_numbers,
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
        package_reader_parity,
        package_replay,
        package_replay_inputs,
        plugin_import_limits,
        plugin_import_parsing,
        plugin_import_zip,
        plugin_imports,
        plugin_ingress,
        plugin_projection,
        plugin_projection_reading,
        plugin_sources,
        plugin_webhooks,
        umay_fit_sections,
    )
    from .apple_steps import AppleStepExclusion as AppleStepExclusion
    from .apple_workouts import relayed_workouts as relayed_workouts
    from .explanation_exclusions import excluded_daily_rows as excluded_daily_rows
    from .fit_track_columns import TrackFormatError as TrackFormatError
    from .garmin_health import GarminHealthSnapshot as GarminHealthSnapshot
    from .garmin_health import read_health as read_health
    from .garmin_pull import GarminPull as GarminPull
    from .garmin_pull import cron_fields as cron_fields
    from .garmin_readers import archive_summary as archive_summary
    from .garmin_readers import direct_presence as direct_presence
    from .garmin_readers import prepare_direct_daily as prepare_direct_daily
    from .garmin_track_sources import StoredTrack as StoredTrack
    from .ingestion_readers import APPLE_ARCHIVE as APPLE_ARCHIVE
    from .ingestion_readers import ARCHIVES as ARCHIVES
    from .ingestion_readers import ARCHIVES_WITH_APPLE as ARCHIVES_WITH_APPLE
    from .ingestion_readers import GOOGLE_ARCHIVE as GOOGLE_ARCHIVE
    from .ingestion_readers import active_archives as active_archives
    from .umay_archive_records import (
        ARCHIVE_METRIC_ALIASES as ARCHIVE_METRIC_ALIASES,
    )
    from .umay_archive_records import DirectChannel as DirectChannel
    from .umay_archive_records import (
        archive_direct_candidate_cells as archive_direct_candidate_cells,
    )
    from .umay_archive_records import archive_direct_models as archive_direct_models
    from .umay_archive_records import (
        direct_archive_body as direct_archive_body,
    )
    from .umay_archive_records import (
        direct_archive_metadata as direct_archive_metadata,
    )
    from .umay_archive_records import recorded_heart_cell as recorded_heart_cell
    from .umay_archive_records import resolve_direct_archive_cells as resolve_direct_archive_cells
    from .umay_fit_sections import TRACK_METHOD as TRACK_METHOD
    from .umay_fit_sections import section_rows as section_rows
    from .umay_fit_sections import section_units as section_units
    from .umay_fit_sections import summary_fields as summary_fields
    from .umay_local_records import MANUAL_UNITS as MANUAL_UNITS
    from .umay_local_records import MANUAL_WORKOUT as MANUAL_WORKOUT
    from .umay_local_records import SAMPLE_SHAPES as SAMPLE_SHAPES
    from .umay_local_records import demo_marks as demo_marks
    from .umay_local_records import manual_archive_members as manual_archive_members
    from .umay_local_records import manual_witness as manual_witness
    from .umay_local_records import plugin_output_claim as plugin_output_claim
    from .umay_local_records import sample_archive_members as sample_archive_members
    from .umay_local_records import sample_witness as sample_witness
    from .umay_plugin_records import ArchiveBindings as ArchiveBindings
    from .umay_plugin_records import LedgerCell as LedgerCell
    from .umay_plugin_records import plugin_archive_bindings as plugin_archive_bindings
    from .umay_plugin_records import plugin_archive_body as plugin_archive_body
    from .umay_plugin_records import (
        plugin_archive_candidate_cells as plugin_archive_candidate_cells,
    )
    from .umay_plugin_records import plugin_archive_labels as plugin_archive_labels
    from .umay_plugin_records import plugin_archive_members as plugin_archive_members


__all__ = [
    "apple_archive",
    "apple_coverage",
    "apple_import",
    "apple_import_status",
    "apple_normalize",
    "apple_normalize_rows",
    "apple_normalize_validation",
    "apple_normalize_values",
    "apple_packages",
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
    "explanation_exclusions",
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
    "garmin_daily_numbers",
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
    "package_reader_parity",
    "package_replay",
    "package_replay_inputs",
    "plugin_import_limits",
    "plugin_import_parsing",
    "plugin_import_zip",
    "plugin_imports",
    "plugin_ingress",
    "plugin_projection",
    "plugin_projection_reading",
    "plugin_sources",
    "plugin_webhooks",
    "umay_archive_records",
    "umay_fit_sections",
    "umay_local_records",
    "umay_plugin_records",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "AppleStepExclusion": "apple_steps",
    "excluded_daily_rows": "explanation_exclusions",
    "MANUAL_UNITS": "umay_local_records",
    "MANUAL_WORKOUT": "umay_local_records",
    "SAMPLE_SHAPES": "umay_local_records",
    "demo_marks": "umay_local_records",
    "plugin_output_claim": "umay_local_records",
    "manual_archive_members": "umay_local_records",
    "sample_archive_members": "umay_local_records",
    "manual_witness": "umay_local_records",
    "sample_witness": "umay_local_records",
    "ArchiveBindings": "umay_plugin_records",
    "LedgerCell": "umay_plugin_records",
    "plugin_archive_labels": "umay_plugin_records",
    "plugin_archive_bindings": "umay_plugin_records",
    "plugin_archive_members": "umay_plugin_records",
    "plugin_archive_body": "umay_plugin_records",
    "plugin_archive_candidate_cells": "umay_plugin_records",
    "archive_direct_candidate_cells": "umay_archive_records",
    "archive_direct_models": "umay_archive_records",
    "resolve_direct_archive_cells": "umay_archive_records",
    "recorded_heart_cell": "umay_archive_records",
    "DirectChannel": "umay_archive_records",
    "ARCHIVE_METRIC_ALIASES": "umay_archive_records",
    "direct_archive_body": "umay_archive_records",
    "direct_archive_metadata": "umay_archive_records",
    "TRACK_METHOD": "umay_fit_sections",
    "section_rows": "umay_fit_sections",
    "section_units": "umay_fit_sections",
    "summary_fields": "umay_fit_sections",
    "StoredTrack": "garmin_track_sources",
    "TrackFormatError": "fit_track_columns",
    "relayed_workouts": "apple_workouts",
    "GarminHealthSnapshot": "garmin_health",
    "read_health": "garmin_health",
    "GarminPull": "garmin_pull",
    "cron_fields": "garmin_pull",
    "archive_summary": "garmin_readers",
    "direct_presence": "garmin_readers",
    "prepare_direct_daily": "garmin_readers",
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
