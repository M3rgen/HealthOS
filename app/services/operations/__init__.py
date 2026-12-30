"""Public operations service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        backup_files,
        backup_status,
        metric_history_store,
        plan_validation,
        plans,
        plugin_activation_records,
        plugin_catalog,
        plugin_configuration_files,
        plugin_development_tree,
        plugin_export,
        plugin_install,
        plugin_lifecycle,
        plugin_loader,
        plugin_management,
        plugin_operator_actions,
        plugin_operator_reads,
        plugin_process,
        plugin_process_limits,
        plugin_process_watch,
        plugin_read_sources,
        plugin_registry,
        plugin_restart,
        plugin_send_payload,
        plugin_sending,
        plugin_settings,
        plugin_state,
        plugin_state_storage,
        plugin_transaction_handles,
        plugin_worker_failures,
        plugin_worker_loader,
        plugin_worker_outcome,
        plugin_worker_ownership,
        plugin_worker_work,
        profile,
        settings,
        theme_transaction,
        themes,
    )
    from .plugin_read_sources import read_source_bearers as read_source_bearers

__all__ = [
    "backup_files",
    "backup_status",
    "metric_history_store",
    "plan_validation",
    "plans",
    "plugin_activation_records",
    "plugin_catalog",
    "plugin_configuration_files",
    "plugin_development_tree",
    "plugin_export",
    "plugin_install",
    "plugin_lifecycle",
    "plugin_loader",
    "plugin_management",
    "plugin_operator_actions",
    "plugin_operator_reads",
    "plugin_process",
    "plugin_process_limits",
    "plugin_process_watch",
    "plugin_read_sources",
    "plugin_registry",
    "plugin_restart",
    "plugin_send_payload",
    "plugin_sending",
    "plugin_settings",
    "plugin_state",
    "plugin_state_storage",
    "plugin_transaction_handles",
    "plugin_worker_failures",
    "plugin_worker_loader",
    "plugin_worker_outcome",
    "plugin_worker_ownership",
    "plugin_worker_work",
    "profile",
    "settings",
    "theme_transaction",
    "themes",
]


_CONTRACT = {"read_source_bearers": "plugin_read_sources"}


def __getattr__(name: str) -> Any:
    if name in _CONTRACT:
        return getattr(import_module(f"{__name__}.{_CONTRACT[name]}"), name)
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(f"{__name__}.{name}")
    globals()[name] = module
    return module
