"""Public dashboard views service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        active_readers,
        apple_devices,
        dashboard,
        dashboard_daily,
        dashboard_history,
        dashboard_profile,
        dashboard_workouts,
        device_groups,
        devices,
        history_bounds,
        host_health_read,
        overview_warmup,
        plugin_devices,
    )
    from .active_readers import read_scope as read_scope
    from .dashboard import dashboard_data as dashboard_data
    from .dashboard_daily import read_days as read_days
    from .devices import device_report as device_report

__all__ = [
    "active_readers",
    "apple_devices",
    "dashboard",
    "dashboard_daily",
    "dashboard_history",
    "dashboard_profile",
    "dashboard_workouts",
    "device_groups",
    "devices",
    "history_bounds",
    "host_health_read",
    "overview_warmup",
    "plugin_devices",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "read_scope": "active_readers",
    "dashboard_data": "dashboard",
    "read_days": "dashboard_daily",
    "device_report": "devices",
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
