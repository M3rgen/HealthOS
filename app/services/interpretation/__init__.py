"""Public interpretation service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        archive_query,
        canonical_daily,
        canonical_sleep,
        canonical_types,
        daily_publication,
        daily_replay,
        daily_transfer,
        dashboard_baseline,
        day_selection,
        derived,
        google_daily_readers,
        google_step_packets,
        google_summary_values,
        health_interpretation,
        health_windows,
        interpretation_baseline_index,
        interpretation_cells,
        interpretation_data,
        interpretation_input_state,
        interpretation_inputs,
        interpretation_intraday,
        interpretation_measures,
        interpretation_relationship_plan,
        interpretation_series,
        interpretation_sessions,
        interpretation_stats,
        interpretation_types,
        metric_publication,
        plugin_metrics,
        sleep_estimate,
        sleep_timeline,
        step_totals,
    )
    from .archive_query import ARCHIVE_PROTOCOL as ARCHIVE_PROTOCOL
    from .archive_query import ArchiveQuery as ArchiveQuery
    from .canonical_daily import DAILY_FIELDS as DAILY_FIELDS
    from .canonical_daily import METHOD as METHOD
    from .canonical_daily import SELECTED_METHOD as SELECTED_METHOD
    from .canonical_daily import build_selected_day as build_selected_day
    from .canonical_daily import prepare_manual_daily as prepare_manual_daily
    from .canonical_types import CandidateAlternative as CandidateAlternative
    from .canonical_types import CandidateCell as CandidateCell
    from .canonical_types import CandidateObservation as CandidateObservation
    from .canonical_types import CandidateScope as CandidateScope
    from .canonical_types import CandidateSleep as CandidateSleep
    from .canonical_types import CandidateSleepSession as CandidateSleepSession
    from .canonical_types import CandidateStream as CandidateStream
    from .canonical_types import CanonicalSelectedDay as CanonicalSelectedDay
    from .canonical_types import LiveDirect as LiveDirect
    from .canonical_types import Metric as Metric
    from .canonical_types import ReplayedSelection as ReplayedSelection
    from .canonical_types import ReplayedSleep as ReplayedSleep
    from .canonical_types import ReplayRequest as ReplayRequest
    from .canonical_types import SelectedBuildContext as SelectedBuildContext
    from .canonical_types import SelectedBuildRequest as SelectedBuildRequest
    from .canonical_types import SelectedDayContent as SelectedDayContent
    from .canonical_types import SleepChoiceRead as SleepChoiceRead
    from .canonical_types import SleepStaging as SleepStaging
    from .canonical_types import StagedChoice as StagedChoice
    from .canonical_types import prepared_day_inputs as prepared_day_inputs
    from .daily_publication import PublicationMismatch as PublicationMismatch
    from .daily_publication import TransferRefused as TransferRefused
    from .daily_transfer import DailyTransfer as DailyTransfer
    from .daily_transfer import transfer_window as transfer_window
    from .day_selection import DaySelection as DaySelection
    from .day_selection import DaySelections as DaySelections
    from .derived import DerivedRefresh as DerivedRefresh
    from .derived import build_range as build_range
    from .google_daily_readers import archive_bounds as archive_bounds
    from .google_daily_readers import daily_values as daily_values
    from .google_summary_values import SUMMARY_FIELDS as SUMMARY_FIELDS
    from .google_summary_values import civil_summary_candidates as civil_summary_candidates
    from .google_summary_values import google_summary_key as google_summary_key
    from .google_summary_values import summary_value as summary_value
    from .health_interpretation import derived_window as derived_window
    from .health_interpretation import interpret as interpret
    from .health_interpretation import refusal as refusal
    from .interpretation_inputs import MAX_INPUT_BYTES as MAX_INPUT_BYTES
    from .interpretation_inputs import MAX_INPUT_RECORDS as MAX_INPUT_RECORDS
    from .interpretation_inputs import BudgetError as BudgetError
    from .interpretation_measures import PHYSIOLOGY as PHYSIOLOGY
    from .interpretation_measures import QUANTITIES as QUANTITIES
    from .interpretation_types import ACTIONS as ACTIONS
    from .sleep_estimate import SleepAccumulator as SleepAccumulator
    from .sleep_estimate import SleepEstimate as SleepEstimate
    from .sleep_estimate import SleepMeasure as SleepMeasure
    from .sleep_estimate import normalized_sleep_number as normalized_sleep_number
    from .sleep_estimate import sleep_measure as sleep_measure

__all__ = [
    "archive_query",
    "canonical_daily",
    "canonical_sleep",
    "canonical_types",
    "daily_publication",
    "daily_replay",
    "daily_transfer",
    "dashboard_baseline",
    "day_selection",
    "derived",
    "google_daily_readers",
    "google_step_packets",
    "google_summary_values",
    "health_interpretation",
    "health_windows",
    "interpretation_baseline_index",
    "interpretation_cells",
    "interpretation_data",
    "interpretation_input_state",
    "interpretation_inputs",
    "interpretation_intraday",
    "interpretation_measures",
    "interpretation_relationship_plan",
    "interpretation_series",
    "interpretation_sessions",
    "interpretation_stats",
    "interpretation_types",
    "metric_publication",
    "plugin_metrics",
    "sleep_estimate",
    "sleep_timeline",
    "step_totals",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "ARCHIVE_PROTOCOL": "archive_query",
    "ArchiveQuery": "archive_query",
    "DAILY_FIELDS": "canonical_daily",
    "METHOD": "canonical_daily",
    "PHYSIOLOGY": "interpretation_measures",
    "QUANTITIES": "interpretation_measures",
    "SELECTED_METHOD": "canonical_daily",
    "build_selected_day": "canonical_daily",
    "prepare_manual_daily": "canonical_daily",
    "CandidateAlternative": "canonical_types",
    "CandidateCell": "canonical_types",
    "CandidateObservation": "canonical_types",
    "CandidateScope": "canonical_types",
    "CandidateSleep": "canonical_types",
    "CandidateSleepSession": "canonical_types",
    "CandidateStream": "canonical_types",
    "CanonicalSelectedDay": "canonical_types",
    "LiveDirect": "canonical_types",
    "Metric": "canonical_types",
    "MAX_INPUT_BYTES": "interpretation_inputs",
    "BudgetError": "interpretation_inputs",
    "MAX_INPUT_RECORDS": "interpretation_inputs",
    "SelectedBuildContext": "canonical_types",
    "SelectedBuildRequest": "canonical_types",
    "SleepChoiceRead": "canonical_types",
    "SleepStaging": "canonical_types",
    "ReplayedSelection": "canonical_types",
    "ReplayedSleep": "canonical_types",
    "ReplayRequest": "canonical_types",
    "StagedChoice": "canonical_types",
    "SelectedDayContent": "canonical_types",
    "prepared_day_inputs": "canonical_types",
    "PublicationMismatch": "daily_publication",
    "TransferRefused": "daily_publication",
    "DailyTransfer": "daily_transfer",
    "transfer_window": "daily_transfer",
    "DaySelection": "day_selection",
    "DaySelections": "day_selection",
    "DerivedRefresh": "derived",
    "build_range": "derived",
    "archive_bounds": "google_daily_readers",
    "daily_values": "google_daily_readers",
    "SUMMARY_FIELDS": "google_summary_values",
    "civil_summary_candidates": "google_summary_values",
    "google_summary_key": "google_summary_values",
    "summary_value": "google_summary_values",
    "derived_window": "health_interpretation",
    "interpret": "health_interpretation",
    "refusal": "health_interpretation",
    "ACTIONS": "interpretation_types",
    "SleepEstimate": "sleep_estimate",
    "SleepAccumulator": "sleep_estimate",
    "SleepMeasure": "sleep_estimate",
    "normalized_sleep_number": "sleep_estimate",
    "sleep_measure": "sleep_estimate",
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
