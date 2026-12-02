"""Source-local calendar evidence for Health Auto Export daily step buckets."""

from datetime import UTC, date, datetime, time, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.apple.records import HAE_METRIC, AppleRecord
from app.core.normalization import civil_bounds

from .apple_normalize_values import interval, point_of, record_timezone

DAILY_LABEL = "daily"


def source_offset(offset: str | None) -> tzinfo:
    if offset is not None:
        clock = datetime.fromisoformat(f"2000-01-01T00:00:00{offset}").tzinfo
        if clock is not None:
            return clock
    return UTC


def source_zone(name: object) -> ZoneInfo | None:
    if isinstance(name, str) and 0 < len(name) <= 128 and name not in {"localtime", "posixrules"}:
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            return None
    return None


def day_bounds(day: date, clock: tzinfo) -> tuple[datetime, datetime]:
    if day != date.max:
        return civil_bounds(day, clock)
    # An offset-only date can exist at the end of the representable instant range.
    return datetime.combine(day, time.min, clock).astimezone(UTC), datetime.max.replace(tzinfo=UTC)


def step_interval(record: AppleRecord) -> tuple[datetime | None, datetime | None]:
    aggregation = record.body.get("aggregation")
    if record.kind != HAE_METRIC or not isinstance(aggregation, str):
        return interval(record)
    label = aggregation.strip().casefold()
    if "day" not in label and label != DAILY_LABEL:
        return interval(record)
    start, end = interval(record, infer_bucket=False)
    if start is None:
        return start, end
    point = point_of(record)
    zone = source_zone(point.get("timeZone")) or source_zone(point.get("timezone"))
    day = start.astimezone(zone or source_offset(record_timezone(record))).date()
    if day == date.max:
        raise OverflowError("Apple daily step bucket reaches beyond the civil calendar")
    if zone is None:
        # Keep the original instant as an anchor for the date in the sender's offset.
        return start, start
    return day_bounds(day, zone)
