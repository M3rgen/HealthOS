"""Public interpretation service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        archive_query,
        canonical_daily,
        canonical_sleep,
        canonical_types,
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
    from .archive_query import ArchiveQuery as ArchiveQuery
    from .canonical_daily import METHOD as METHOD
    from .derived import DerivedRefresh as DerivedRefresh
    from .derived import build_range as build_range
    from .derived import derived_range as derived_range
    from .google_daily_readers import archive_bounds as archive_bounds
    from .google_daily_readers import daily_values as daily_values
    from .health_interpretation import derived_window as derived_window
    from .health_interpretation import interpret as interpret
    from .health_interpretation import refusal as refusal
    from .interpretation_types import ACTIONS as ACTIONS
    from .sleep_estimate import SleepAccumulator as SleepAccumulator

__all__ = [
    "archive_query",
    "canonical_daily",
    "canonical_sleep",
    "canonical_types",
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
    "ArchiveQuery": "archive_query",
    "METHOD": "canonical_daily",
    "DerivedRefresh": "derived",
    "build_range": "derived",
    "derived_range": "derived",
    "archive_bounds": "google_daily_readers",
    "daily_values": "google_daily_readers",
    "derived_window": "health_interpretation",
    "interpret": "health_interpretation",
    "refusal": "health_interpretation",
    "ACTIONS": "interpretation_types",
    "SleepAccumulator": "sleep_estimate",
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
