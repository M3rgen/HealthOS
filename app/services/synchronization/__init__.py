"""Public synchronization service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        coverage,
        coverage_projected,
        coverage_raw,
        coverage_reading,
        coverage_retrieval,
        coverage_sleep,
        coverage_sources,
        coverage_types,
        pipeline_health,
        plugin_capacity,
        plugin_events,
        plugin_jobs,
        plugin_runtime,
        reconciliation_reports,
        retrieval,
        retrieval_coverage,
        scheduler,
        scheduler_shutdown,
        sync_contracts,
        sync_jobs,
        sync_reporting,
        sync_status,
        webhook_ingestion,
        webhook_metadata,
        webhook_reporting,
        webhook_status,
    )
    from .coverage import coverage_reads as coverage_reads
    from .coverage import coverage_response as coverage_response

__all__ = [
    "coverage",
    "coverage_projected",
    "coverage_raw",
    "coverage_reading",
    "coverage_retrieval",
    "coverage_sleep",
    "coverage_sources",
    "coverage_types",
    "pipeline_health",
    "plugin_capacity",
    "plugin_events",
    "plugin_jobs",
    "plugin_runtime",
    "reconciliation_reports",
    "retrieval",
    "retrieval_coverage",
    "scheduler",
    "scheduler_shutdown",
    "sync_contracts",
    "sync_jobs",
    "sync_reporting",
    "sync_status",
    "webhook_ingestion",
    "webhook_metadata",
    "webhook_reporting",
    "webhook_status",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "coverage_reads": "coverage",
    "coverage_response": "coverage",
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
