"""Read models shared by the dashboard, interpretation, providers and coverage.

Modules and contract names are loaded only when requested.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        coverage_cells,
        coverage_maintenance,
        current_heart,
        current_sleep,
        current_steps,
        current_weight,
        current_workouts,
        daily_admission,
        dashboard_manual,
        dashboard_queries,
        dashboard_rows,
        dashboard_sources,
        dashboard_window,
        health_evidence,
        heart_fill,
        heart_maintenance,
        heart_projection,
        manual_validation,
        measurement_windows,
        plugin_reading,
        reading,
        rows_by_instant,
        step_maintenance,
        step_packets,
        workout_matching,
    )
    from .coverage_cells import Cell as Cell
    from .coverage_cells import CellsUnusable as CellsUnusable
    from .coverage_cells import projected_cells as projected_cells
    from .coverage_maintenance import refresh_coverage_hours as refresh_coverage_hours
    from .current_heart import chart_heart_rate_samples as chart_heart_rate_samples
    from .current_sleep import read_current_sleep as read_current_sleep
    from .current_sleep import sleep_wake_filter as sleep_wake_filter
    from .current_sleep import sleep_wake_window as sleep_wake_window
    from .current_steps import read_current_steps as read_current_steps
    from .current_weight import read_current_weight as read_current_weight
    from .current_weight import weight_groups as weight_groups
    from .current_workouts import nonnegative_metrics as nonnegative_metrics
    from .current_workouts import read_current_workouts as read_current_workouts
    from .daily_admission import AdmissionBook as AdmissionBook
    from .daily_admission import AdmissionBuilder as AdmissionBuilder
    from .daily_admission import CellKey as CellKey
    from .daily_admission import Diagnostic as Diagnostic
    from .daily_admission import Exact as Exact
    from .daily_admission import Family as Family
    from .daily_admission import Member as Member
    from .daily_admission import NativeMeasurement as NativeMeasurement
    from .daily_admission import Origin as Origin
    from .daily_admission import PublishedCell as PublishedCell
    from .daily_admission import ScalarClaim as ScalarClaim
    from .daily_admission import Span as Span
    from .daily_admission import StreamKey as StreamKey
    from .daily_admission import TermKey as TermKey
    from .daily_admission import Total as Total
    from .dashboard_manual import latest_measurement_value as latest_measurement_value
    from .dashboard_manual import latest_measurements as latest_measurements
    from .dashboard_manual import measurement_groups as measurement_groups
    from .dashboard_queries import CalendarRead as CalendarRead
    from .dashboard_queries import DashboardQuery as DashboardQuery
    from .dashboard_rows import DAILY_METRICS as DAILY_METRICS
    from .dashboard_rows import day_rows as day_rows
    from .dashboard_sources import DashboardSources as DashboardSources
    from .dashboard_window import DashboardWindow as DashboardWindow
    from .dashboard_window import DateWindowError as DateWindowError
    from .dashboard_window import checked_dates as checked_dates
    from .dashboard_window import daily_window as daily_window
    from .dashboard_window import monthly_window as monthly_window
    from .health_evidence import MAX_SLEEP_SESSIONS as MAX_SLEEP_SESSIONS
    from .health_evidence import ArchiveTrace as ArchiveTrace
    from .health_evidence import CapturedSummary as CapturedSummary
    from .health_evidence import DailyInputBudget as DailyInputBudget
    from .health_evidence import DailyInputLimit as DailyInputLimit
    from .health_evidence import DailyInputPreparation as DailyInputPreparation
    from .health_evidence import InputEvidence as InputEvidence
    from .health_evidence import PaidReplay as PaidReplay
    from .health_evidence import PreparedDayInputs as PreparedDayInputs
    from .health_evidence import ReaderDailyValue as ReaderDailyValue
    from .health_evidence import ReplayPlan as ReplayPlan
    from .health_evidence import SleepInput as SleepInput
    from .health_evidence import SummaryCapture as SummaryCapture
    from .health_evidence import SummaryInputsChanged as SummaryInputsChanged
    from .health_evidence import build_reader_evidence as build_reader_evidence
    from .health_evidence import canonical_bytes as canonical_bytes
    from .health_evidence import daily_input_row as daily_input_row
    from .health_evidence import digest as digest
    from .health_evidence import displayed_observation as displayed_observation
    from .health_evidence import evidence_summary as evidence_summary
    from .health_evidence import instant as instant
    from .health_evidence import projection_id as projection_id
    from .health_evidence import raw_reference as raw_reference
    from .heart_maintenance import refresh_heart_hours as refresh_heart_hours
    from .manual_validation import validate_workout as validate_workout
    from .measurement_windows import StepWindow as StepWindow
    from .measurement_windows import admitted_step_share as admitted_step_share
    from .measurement_windows import interval_window as interval_window
    from .measurement_windows import raw_interval_window as raw_interval_window
    from .measurement_windows import sleep_window as sleep_window
    from .measurement_windows import step_window as step_window
    from .measurement_windows import step_window_parts as step_window_parts
    from .plugin_reading import BoundDailyRead as BoundDailyRead
    from .plugin_reading import BoundReader as BoundReader
    from .plugin_reading import PluginReaders as PluginReaders
    from .plugin_reading import heart_selection as heart_selection
    from .plugin_reading import workout_choices as workout_choices
    from .reading import ArchiveBounds as ArchiveBounds
    from .reading import ArchiveReaders as ArchiveReaders
    from .reading import Archives as Archives
    from .reading import BoundsReader as BoundsReader
    from .reading import DailyHrvValue as DailyHrvValue
    from .reading import DailyRead as DailyRead
    from .reading import DailyValue as DailyValue
    from .reading import HeartRead as HeartRead
    from .reading import HistoryMetric as HistoryMetric
    from .reading import TracedArchiveReaders as TracedArchiveReaders
    from .reading import TracedDailyReader as TracedDailyReader
    from .reading import WorkoutRecord as WorkoutRecord
    from .rows_by_instant import ReadCutShort as ReadCutShort
    from .rows_by_instant import TiedReadings as TiedReadings
    from .rows_by_instant import newest_rows as newest_rows
    from .rows_by_instant import page_sizes as page_sizes
    from .step_maintenance import refresh_step_hours as refresh_step_hours
    from .step_packets import PacketsUnusable as PacketsUnusable
    from .step_packets import packed_documents as packed_documents
    from .step_packets import utc_hour as utc_hour
    from .workout_matching import match_workout_copies as match_workout_copies

__all__ = [
    "coverage_cells",
    "coverage_maintenance",
    "current_heart",
    "heart_projection",
    "health_evidence",
    "heart_fill",
    "heart_maintenance",
    "current_sleep",
    "current_steps",
    "current_weight",
    "current_workouts",
    "daily_admission",
    "dashboard_manual",
    "dashboard_queries",
    "dashboard_rows",
    "dashboard_sources",
    "dashboard_window",
    "manual_validation",
    "measurement_windows",
    "reading",
    "plugin_reading",
    "rows_by_instant",
    "step_maintenance",
    "step_packets",
    "workout_matching",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "Cell": "coverage_cells",
    "CellsUnusable": "coverage_cells",
    "projected_cells": "coverage_cells",
    "refresh_coverage_hours": "coverage_maintenance",
    "chart_heart_rate_samples": "current_heart",
    "read_current_sleep": "current_sleep",
    "sleep_wake_filter": "current_sleep",
    "sleep_wake_window": "current_sleep",
    "read_current_steps": "current_steps",
    "read_current_weight": "current_weight",
    "weight_groups": "current_weight",
    "nonnegative_metrics": "current_workouts",
    "read_current_workouts": "current_workouts",
    "latest_measurement_value": "dashboard_manual",
    "latest_measurements": "dashboard_manual",
    "measurement_groups": "dashboard_manual",
    "AdmissionBook": "daily_admission",
    "AdmissionBuilder": "daily_admission",
    "CellKey": "daily_admission",
    "Diagnostic": "daily_admission",
    "Exact": "daily_admission",
    "Family": "daily_admission",
    "Member": "daily_admission",
    "NativeMeasurement": "daily_admission",
    "Origin": "daily_admission",
    "PublishedCell": "daily_admission",
    "ScalarClaim": "daily_admission",
    "Span": "daily_admission",
    "StreamKey": "daily_admission",
    "TermKey": "daily_admission",
    "Total": "daily_admission",
    "CalendarRead": "dashboard_queries",
    "DashboardQuery": "dashboard_queries",
    "DAILY_METRICS": "dashboard_rows",
    "day_rows": "dashboard_rows",
    "DashboardSources": "dashboard_sources",
    "DashboardWindow": "dashboard_window",
    "checked_dates": "dashboard_window",
    "DateWindowError": "dashboard_window",
    "daily_window": "dashboard_window",
    "monthly_window": "dashboard_window",
    "ArchiveTrace": "health_evidence",
    "CapturedSummary": "health_evidence",
    "DailyInputBudget": "health_evidence",
    "DailyInputLimit": "health_evidence",
    "DailyInputPreparation": "health_evidence",
    "PreparedDayInputs": "health_evidence",
    "InputEvidence": "health_evidence",
    "PaidReplay": "health_evidence",
    "ReplayPlan": "health_evidence",
    "ReaderDailyValue": "health_evidence",
    "MAX_SLEEP_SESSIONS": "health_evidence",
    "SleepInput": "health_evidence",
    "SummaryCapture": "health_evidence",
    "SummaryInputsChanged": "health_evidence",
    "build_reader_evidence": "health_evidence",
    "canonical_bytes": "health_evidence",
    "daily_input_row": "health_evidence",
    "digest": "health_evidence",
    "displayed_observation": "health_evidence",
    "evidence_summary": "health_evidence",
    "instant": "health_evidence",
    "projection_id": "health_evidence",
    "raw_reference": "health_evidence",
    "refresh_heart_hours": "heart_maintenance",
    "validate_workout": "manual_validation",
    "StepWindow": "measurement_windows",
    "admitted_step_share": "measurement_windows",
    "interval_window": "measurement_windows",
    "raw_interval_window": "measurement_windows",
    "sleep_window": "measurement_windows",
    "step_window": "measurement_windows",
    "step_window_parts": "measurement_windows",
    "BoundReader": "plugin_reading",
    "BoundDailyRead": "plugin_reading",
    "PluginReaders": "plugin_reading",
    "heart_selection": "plugin_reading",
    "workout_choices": "plugin_reading",
    "ArchiveBounds": "reading",
    "ArchiveReaders": "reading",
    "Archives": "reading",
    "BoundsReader": "reading",
    "DailyHrvValue": "reading",
    "DailyRead": "reading",
    "DailyValue": "reading",
    "HeartRead": "reading",
    "HistoryMetric": "reading",
    "TracedArchiveReaders": "reading",
    "TracedDailyReader": "reading",
    "WorkoutRecord": "reading",
    "ReadCutShort": "rows_by_instant",
    "TiedReadings": "rows_by_instant",
    "newest_rows": "rows_by_instant",
    "page_sizes": "rows_by_instant",
    "refresh_step_hours": "step_maintenance",
    "PacketsUnusable": "step_packets",
    "packed_documents": "step_packets",
    "utc_hour": "step_packets",
    "match_workout_copies": "workout_matching",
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
