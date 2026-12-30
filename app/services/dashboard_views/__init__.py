"""Public dashboard views service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        active_readers,
        apple_devices,
        dashboard,
        dashboard_body,
        dashboard_daily,
        dashboard_history,
        dashboard_profile,
        dashboard_workouts,
        device_groups,
        devices,
        explanation_cache,
        explanation_capture,
        explanation_families,
        explanation_history,
        explanation_metadata,
        explanation_sleep,
        history_bounds,
        host_health_read,
        identity_rules,
        overview_warmup,
        package_checks,
        plugin_devices,
        selected_build,
        selected_read,
        sleep_sessions,
    )
    from .active_readers import ReadSnapshot as ReadSnapshot
    from .active_readers import read_scope as read_scope
    from .dashboard import DailyWinners as DailyWinners
    from .dashboard import dashboard_data as dashboard_data
    from .dashboard_daily import read_days as read_days
    from .devices import ShownSource as ShownSource
    from .devices import device_report as device_report
    from .devices import shown_source as shown_source
    from .selected_build import selected_build_context as selected_build_context

__all__ = [
    "active_readers",
    "apple_devices",
    "dashboard",
    "dashboard_body",
    "dashboard_daily",
    "dashboard_history",
    "dashboard_profile",
    "dashboard_workouts",
    "device_groups",
    "devices",
    "explanation_cache",
    "explanation_capture",
    "explanation_families",
    "explanation_history",
    "explanation_metadata",
    "explanation_sleep",
    "history_bounds",
    "host_health_read",
    "identity_rules",
    "overview_warmup",
    "package_checks",
    "plugin_devices",
    "selected_build",
    "selected_read",
    "sleep_sessions",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "ReadSnapshot": "active_readers",
    "read_scope": "active_readers",
    "dashboard_data": "dashboard",
    "DailyWinners": "dashboard",
    "selected_build_context": "selected_build",
    "read_days": "dashboard_daily",
    "device_report": "devices",
    "ShownSource": "devices",
    "shown_source": "devices",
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
