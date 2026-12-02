"""Public shared service modules, loaded only when requested."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import (
        finite_math,
        pg_round_trip,
        query_ranges,
    )
    from .finite_math import FiniteScaledSum as FiniteScaledSum
    from .finite_math import finite_calculation as finite_calculation
    from .finite_math import finite_difference as finite_difference
    from .finite_math import finite_mean as finite_mean
    from .finite_math import finite_number as finite_number
    from .finite_math import finite_scale as finite_scale
    from .finite_math import finite_sum as finite_sum
    from .pg_round_trip import restored_check_matches as restored_check_matches
    from .pg_round_trip import restored_trigger_matches as restored_trigger_matches
    from .pg_round_trip import restored_view_matches as restored_view_matches
    from .query_ranges import DEFAULT_SERIES_FILTER as DEFAULT_SERIES_FILTER
    from .query_ranges import CivilDateRange as CivilDateRange
    from .query_ranges import SeriesFilter as SeriesFilter

__all__ = [
    "finite_math",
    "pg_round_trip",
    "query_ranges",
]
# Names other service packages import, mapped to their module: each name here is an explicit
# re-export, loaded with its module on first access.
_CONTRACT = {
    "FiniteScaledSum": "finite_math",
    "finite_calculation": "finite_math",
    "finite_difference": "finite_math",
    "finite_mean": "finite_math",
    "finite_number": "finite_math",
    "finite_scale": "finite_math",
    "finite_sum": "finite_math",
    "restored_check_matches": "pg_round_trip",
    "restored_trigger_matches": "pg_round_trip",
    "restored_view_matches": "pg_round_trip",
    "CivilDateRange": "query_ranges",
    "DEFAULT_SERIES_FILTER": "query_ranges",
    "SeriesFilter": "query_ranges",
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
