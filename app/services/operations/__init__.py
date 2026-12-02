"""Public operations service modules, loaded only when requested."""

from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING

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
    )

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
]


def __getattr__(name: str) -> ModuleType:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(f"{__name__}.{name}")
    globals()[name] = module
    return module
