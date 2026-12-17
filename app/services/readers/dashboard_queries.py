"""Calendar selections passed together through dashboard readers."""

from dataclasses import dataclass, field
from datetime import date
from zoneinfo import ZoneInfo

from .dashboard_sources import DashboardSources
from .health_evidence import PreparedDayInputs


@dataclass(frozen=True, slots=True)
class DashboardQuery:
    end_date: date
    days: int
    timezone: str


@dataclass(frozen=True, slots=True)
class CalendarRead:
    end_date: date
    zone: ZoneInfo
    sources: DashboardSources
    prepared: PreparedDayInputs | None = field(default=None, kw_only=True)
    # A replay's preparation (its exceptional staging and its candidate check): a direct
    # archive charges in its preflight what its real read would widen to (Apple sleep's
    # guarded edge expansion), so a widened group is admitted or compared whole.
    edges: bool = field(default=False, kw_only=True)
