"""Time-zone helpers shared by the sync, service and API layers."""

from datetime import UTC, datetime, timedelta
from functools import cache
from typing import overload
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


@cache
def _iana_zones() -> frozenset[str]:
    return frozenset(available_timezones() - {"localtime", "posixrules"})


def iana_zone(name: str) -> ZoneInfo:
    if name not in _iana_zones():
        raise ValueError("Invalid time zone")
    try:
        return ZoneInfo(name)
    except (OSError, ValueError, ZoneInfoNotFoundError):
        pass
    raise ValueError("Invalid time zone")


@overload
def as_utc(value: datetime) -> datetime: ...


@overload
def as_utc(value: None) -> None: ...


def as_utc(value: datetime | None) -> datetime | None:
    """Return ``value`` as an aware UTC datetime.

    Test databases hand timestamps back naive; they are stored as UTC, so a naive value is
    labelled UTC. Aware values are converted to UTC (the instant never changes). ``None``
    passes through so optional columns need no extra branch.
    """
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def microseconds(duration: timedelta) -> int:
    return duration // datetime.resolution
