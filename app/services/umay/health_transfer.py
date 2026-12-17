"""Value-free receipts for tool results handed to the local model bridge.

Counts are transmitted representations, never archive totals or unique source records.
Repeated pages/definitions/days may describe the same source. Empty day placeholders do
not count as daily summaries; null-valued derived observations still carry source data.
Inventory/coverage describe metadata, not transmitted raw records. Nothing is persisted.
"""

import base64
import json
import logging
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app.core.provider_scope import PROVIDERS, ProviderScope
from app.google_health.data_types import REGISTRY
from app.services.interpretation import ACTIONS, ARCHIVE_PROTOCOL

from .codex_health import ArchiveQuery


class AddDates(Protocol):
    def __call__(
        self, row: dict[str, Any], keys: Sequence[str], target: list[str] = ...
    ) -> None: ...


@dataclass(frozen=True)
class _SummaryDates:
    profile: list[str]
    observations: list[str]
    timezone: str


logger = logging.getLogger(__name__)
METRICS = ("steps", "sleep_seconds", "resting_bpm", "hrv_ms", "spo2")
COUNT_KEYS = (
    "raw_records",
    "daily_summaries",
    "profile_measurements",
    "chart_points",
    "derived_summaries",
    "derived_observations",
    "metadata_items",
    "context_entries",
)
# Only fixed schema/catalogue field names may reach receipts. Dynamic map keys become '*',
# including source metadata, arbitrary Google payload keys and sleep-stage labels.
SAFE_KEYS = frozenset(
    """
    method_details measurementMethod measurementLocation recordingMethod
    dailyRestingHeartRateMetadata
    statistics_unit statistics_basis
    x_records y_records summary_offset reference_method
    action summaries candidates statistics_scope next_cursor total_summaries kind eligible
    support_days expected_days minimum_support cold_start_support comparison_dates statistics
    median mad minimum maximum p10 p90 percentile robust_z time_weighted_mean supported_seconds
    gap_seconds cells exact_bursts reported_active_seconds exercise_type calories_kcal
    distance_meters
    overlaps continuous_running_seconds age_days freshness change other_metric other_source
    other_definition other_unit lag_days support_pairs expected_pairs minimum_pairs correlation
    split_correlations stable pairs x_date y_date x y limits rank summary_index evidence_dates
    priority_score suggestion evidence lookback_days
    selected_interpretation evidence_digest evidence_count other_provider
    x_evidence_digest y_evidence_digest
    today timezone streams data_type count first last undated_count note start_date end_date
    records start end source_timezone payload next_offset days date steps sleep_seconds
    sleep_assumptions resting_bpm hrv_ms hrv_definition spo2 partial status profile charts
    heart_rate sleep_method weight height body_fat muscle metric value measured_at source derived
    schema_version method_version source_selection selection_key state revision result day_seconds
    selection selected selected_missing_metrics missing_reason rival_records digest ids complete
    read_archives skipped input_rows input_bytes main_session_key main_by choice_stale
    session_id key role total_seconds scope evidence_id evidence_members
    manual_profile missing_metrics intraday_samples source_metadata definition unit
    time_basis uncertainties observations measurement_metadata sleep record source_start
    source_end source_day field source_value assumptions sessions episodes timeline
    reason_codes interval_seconds stage_totals_seconds supplied_asleep_seconds
    payload_period_seconds stage stages session_count stage_count timeline_stage_seconds
    stage_total_differences_seconds unknown_seconds known_seconds conflict_seconds
    covered_session_seconds session_total_seconds stage_overlap_seconds
    session_overlap_seconds between_sessions_seconds estimated_asleep_seconds
    timed_asleep_seconds estimate_minus_timed_asleep_seconds computed_at requested_days
    sources label alternatives precedence activity health activity_windows minutes_by_source
    source_code provider priority group
    closed_days metrics metric_key value_days days_without_value partial_today sampling
    retrieval exclusions source_regimes basis sample_count supported_seconds target_seconds
    longest_gap_seconds completed_with_records_days completed_empty_days incomplete_days
    not_attempted_days unknown_days policy quarantined without_raw_record source_deleted
    superseded manually_excluded invalid_shape origin device form_factor platform
    first_date last_date record_count error code accepted_data_types budget_bytes size_bytes
    suggested_range metric_keys name dataSource displayName formFactor detail observation_count
    heartRate dailyRestingHeartRate dailyHeartRateVariability dailyOxygenSaturation
    bodyFat sampleTime physicalTime interval startTime endTime beatsPerMinute bpm
    averageHeartRateVariabilityMilliseconds rootMeanSquareOfSuccessiveDifferencesMilliseconds
    deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds rmssd averagePercentage
    percentage average heightMillimeters weightGrams kilograms summary minutesAsleep
    duration seconds nanos sleepStages stagesSummary type data
    provider_scope parts surface included excluded reason version
    entries answer event_at window_start window_end score precision entry_timezone
    utc_offset_minutes entered_at corrected
""".split()
) | frozenset(key for spec in REGISTRY.values() for key in (spec.json_key, spec.payload_key))


_SELECTED_SLEEP_FIELDS = frozenset(
    "asleep_seconds main_session_id session_key session_limit sessions_state total_evidence".split()
)
# FIT track sections (P12a): the page shape, and the fixed column and summary names.
_TRACK_FIELDS = frozenset(
    """section workout_id available reason open_routes method_version status sample_count
    time_origin summary elapsed_seconds moving_seconds distance average_speed maximum_speed ascent
    descent bounds file byte_size workouts sections withheld first_index row_count total_rows
    next_index time_unit units columns withheld_columns time start_time latitude longitude
    altitude speed heart_rate cadence power temperature average_heart_rate maximum_heart_rate
    start_index end_index""".split()
)
_TRACK_PAGES = {"track_samples", "track_laps", "track_events"}
_TRACK_REPRESENTATIONS = {"track_summary", *_TRACK_PAGES}
_ARCHIVE_FIELDS = (
    frozenset(
        """archive_protocol action today timezone provider data_type provider_scope version parts
    surface included excluded reason next_offset next_cursor streams count first last undated_count
    date_basis start_date end_date records start end source_timezone payload evidence_id
    representation file_id sha256 parser_version record_id content_sha256 total_bytes byte_offset
    chunk_cursor chunk_base64 error code projection_quarantined apple_channel apple_kind
    source_day first_source_day last_source_day type_match metric_aliases payload_policy
    synthetic plugin_id plugin_channel metric value unit exercise_type calories_kcal
    distance_meters bpm motion_context calculation_method rmssd metrics sample spo2 samples
    duration_seconds deep_sleep_seconds light_sleep_seconds rem_sleep_seconds awake_seconds
    efficiency kilograms""".split()
    )
    | _TRACK_FIELDS
)
_ARCHIVE_REPRESENTATIONS = {
    "inventory",
    "raw",
    "filtered_json",
    "fit_file",
    "json_descriptor",
    "json_chunk",
    "manual_entry",
    "sample_projection",
    "plugin_health_fields",
    "plugin_metadata",
    *_TRACK_REPRESENTATIONS,
}
_ARCHIVE_HEALTH = frozenset(
    {
        "json_chunk",
        "raw",
        "filtered_json",
        "manual_entry",
        "sample_projection",
        "plugin_health_fields",
        *_TRACK_REPRESENTATIONS,
    }
)


def field_paths(
    value: object, *, selected_sleep: bool = False, archive: bool = False, hide_keys: bool = False
) -> list[str]:
    """Describe all fields, including nulls/empty containers, without copying map keys.

    [] collapses array indices; * hides unknown names; ** covers deeper arbitrary JSON.
    The depth bound affects only the receipt, never the transmitted tool result.
    """
    safe_keys = SAFE_KEYS | _SELECTED_SLEEP_FIELDS if selected_sleep else SAFE_KEYS
    if archive:
        safe_keys = _ARCHIVE_FIELDS
    if hide_keys:
        safe_keys = frozenset()
    paths: set[str] = set()
    pending = [(value, "", 0)]
    while pending:
        item, path, depth = pending.pop()
        if depth >= 20:
            paths.add(path + ".**")
        elif isinstance(item, dict) and item:
            for key, child in item.items():
                safe = key if key in safe_keys else "*"
                pending.append((child, f"{path}.{safe}" if path else safe, depth + 1))
        elif isinstance(item, list) and item:
            pending.extend((child, path + "[]", depth + 1) for child in item)
        else:
            paths.add(path)
    return sorted(paths)


def _day(value: object, timezone: str) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return timestamp.astimezone(ZoneInfo(timezone)).date().isoformat()
    except (ValueError, KeyError, OverflowError):
        return None


def _range(days: list[str]) -> dict | None:
    return {"first": min(days), "last": max(days)} if days else None


def _add_source_timezone(source_timezones: set[str], zone: object) -> None:
    if isinstance(zone, str) and len(zone) <= 64:
        try:
            ZoneInfo(zone)
            source_timezones.add(zone)
        except (ValueError, KeyError):
            pass


def describe_result(
    arguments: object, data: dict, success: bool, *, response_bytes: int | None = None
) -> dict:
    """Use the exact serialized result, plus validated requested bounds; no extra reads."""
    query = _transfer_query(arguments)
    if data.get("archive_protocol") == ARCHIVE_PROTOCOL:
        return _describe_archive(query, data, success, response_bytes)
    timezone = query.timezone if query else "UTC"
    counts: dict[str, int] = dict.fromkeys(COUNT_KEYS, 0)
    dates: list[str] = []
    metadata_dates: list[str] = []
    profile_dates: list[str] = []
    source_timezones: set[str] = set()

    def add_dates(row: dict[str, Any], keys: Sequence[str], target: list[str] = dates) -> None:
        for key in keys:
            day = _day(row.get(key), timezone)
            if day:
                target.append(day)

    def observation(row: dict[str, Any]) -> None:
        add_dates(row, ("source_start", "source_end", "source_day", "start", "end", "measured_at"))
        _add_source_timezone(source_timezones, row.get("source_timezone"))

    action = query.action if query else "invalid"
    if success and action == "records":
        rows = data.get("records", [])
        counts["raw_records"] = len(rows)
        for row in rows:
            add_dates(row, ("start", "end"))
            observation(row)
    elif success and action == "daily":
        _describe_daily(data, counts, add_dates, observation, profile_dates)
    elif success and query and query.selected_sleep:
        _describe_selected_sleep(data, counts, add_dates, observation, metadata_dates)
    elif success and action in ACTIONS:
        _describe_summaries(
            data, counts, add_dates, observation, _SummaryDates(profile_dates, dates, timezone)
        )
    elif success and action == "inventory":
        counts["metadata_items"] = len(data.get("streams", []))
        for row in data.get("streams", []):
            add_dates(row, ("first", "last"), metadata_dates)
    elif success and action == "coverage":
        _describe_coverage(data, counts, add_dates, metadata_dates)
    elif success and action == "context_journal":
        _describe_journal(data, counts, add_dates, source_timezones)
    dates.extend(profile_dates)
    return {
        "action": action,
        "outcome": "sent" if success else "refused",
        "counts": counts,
        "unique_source_records": None,  # no cross-representation identity proof in these results
        "requested": {"first": str(query.start_date), "last": str(query.end_date)}
        if query and action != "inventory"
        else None,
        "timezone": timezone,
        "source_timezones": sorted(source_timezones),
        "data_dates": _range(dates),
        "profile_dates": _range(profile_dates),
        "metadata_dates": _range(metadata_dates),
        "fields": field_paths(data, selected_sleep=bool(query and query.selected_sleep)),
        "provider_scope": _receipt_scope(data) if success else None,
    }


def _archive_field_paths(data: dict) -> list[str]:
    records = data.get("records")
    if not records:
        return field_paths(data, archive=True)
    paths = set(
        field_paths({key: value for key, value in data.items() if key != "records"}, archive=True)
    )
    for row in records:
        if row.get("representation") in {"raw", "filtered_json"}:
            paths.update(
                f"records[]{path}" if path.startswith("[") else f"records[].{path}"
                for path in field_paths(
                    {key: value for key, value in row.items() if key != "payload"}, archive=True
                )
            )
            for path in field_paths(row.get("payload"), hide_keys=True):
                joiner = "." if path and not path.startswith("[") else ""
                paths.add(f"records[].payload{joiner}{path}")
        else:
            paths.update(f"records[].{path}" for path in field_paths(row, archive=True))
    return sorted(paths)


def _describe_archive(
    query: ArchiveQuery | None, data: dict, success: bool, response_bytes: int | None
) -> dict:
    receipt = neutral_receipt(success)
    if query is not None:
        receipt.update(action=query.action, timezone=query.timezone)
        if query.start_date and query.end_date:
            receipt["requested"] = {
                "first": query.start_date.isoformat(),
                "last": query.end_date.isoformat(),
            }
    counts = receipt["counts"]
    providers: Counter[str] = Counter()
    representations: Counter[str] = Counter()
    days: list[str] = []
    metadata: list[str] = []
    sample_data: list[str] = []
    sample_metadata: list[str] = []
    zones: set[str] = set()
    sample_zones: set[str] = set()
    sample_metadata_items = 0
    chunk_bytes = 0
    track = Counter[str]()
    rows = (
        (data.get("streams", []) if data.get("action") == "inventory" else data.get("records", []))
        if success
        else []
    )
    for row in rows:
        representation = row.get("representation", "inventory")
        if representation not in _ARCHIVE_REPRESENTATIONS or row.get("provider") not in PROVIDERS:
            continue
        representations[representation] += 1
        providers[row["provider"]] += 1
        # Origin decides every attribution below: an invented record is no evidence about
        # the owner's dates, zones or metadata.
        sample = row["provider"] == "demo"
        body = representation in _ARCHIVE_HEALTH
        if representation == "raw":
            counts["raw_records"] += 1
        elif representation in _TRACK_REPRESENTATIONS:
            track.update(_track_counts(representation, row.get("payload")))
        elif representation == "json_chunk":
            chunk_bytes += len(base64.b64decode(row["payload"]["chunk_base64"], validate=True))
        elif not body:
            # A handoff total across origins; the sample share is reported beside it.
            counts["metadata_items"] += 1
            sample_metadata_items += sample
        data_bounds, metadata_bounds = (
            (sample_data, sample_metadata) if sample else (days, metadata)
        )
        _archive_dates(
            row, representation, receipt["timezone"], data_bounds if body else metadata_bounds
        )
        _add_source_timezone(sample_zones if sample else zones, row.get("source_timezone"))
    if any(kind in _TRACK_REPRESENTATIONS for kind in representations):
        # Sparse: present only when a section was delivered, so other receipts keep their keys.
        counts.update(track_rows=track["track_rows"], location_rows=track["location_rows"])
    if providers["demo"]:
        receipt["sample_data_dates"] = _range(sample_data)
        receipt["sample_metadata_dates"] = _range(sample_metadata)
        receipt["sample_metadata_items"] = sample_metadata_items
        receipt["sample_source_timezones"] = sorted(sample_zones)
    return receipt | {
        "provider_scope": _receipt_scope(data) if success else None,
        "fields": _archive_field_paths(data),
        "data_dates": _range(days),
        "metadata_dates": _range(metadata),
        "source_timezones": sorted(zones),
        "by_provider": dict(providers),
        "by_representation": dict(representations),
        "response_bytes": response_bytes
        if response_bytes is not None
        else len(json.dumps(data, ensure_ascii=False).encode()),
        "chunk_bytes": chunk_bytes,
    }


def _track_counts(representation: str, payload: object) -> dict[str, int]:
    """Rows of a delivered track page, and how many carried a coordinate (a summary with
    bounds counts as one). Counted from the sent page; never a value."""
    if not isinstance(payload, dict):
        return {}
    if representation == "track_summary":
        summary = payload.get("summary")
        located = isinstance(summary, dict) and summary.get("bounds") is not None
        return {"location_rows": int(located)}
    columns = payload.get("columns")
    if not isinstance(columns, dict):
        return {}
    count = payload.get("row_count")
    rows = count if type(count) is int else 0
    pairs = [columns.get(name) for name in ("latitude", "longitude")]
    present = [values for values in pairs if isinstance(values, list)]
    # Equal-length columns by construction; a short one only lowers the count.
    located = sum(any(v is not None for v in row) for row in zip(*present, strict=False))
    return {"track_rows": rows, "location_rows": located if present else 0}


def _archive_dates(row: dict, representation: str, timezone: str, dates: list[str]) -> None:
    inventory = representation == "inventory"
    for key in ("first_source_day", "last_source_day") if inventory else ("source_day",):
        if day := row.get(key):
            dates.append(day)
    for key in ("first", "last") if inventory else ("start", "end"):
        if day := _day(row.get(key), timezone):
            dates.append(day)
    if representation in _TRACK_PAGES:
        dates.extend(_track_days(row.get("payload"), timezone))


def _track_days(payload: object, timezone: str) -> list[str]:
    """The civil days of a track page's delivered times. Each instant is converted to its date
    in the receipt's zone first: lap and event times need not be ordered, and a clock change
    can put a later instant on an earlier date. The earliest and latest date are kept."""
    if not isinstance(payload, dict) or not isinstance(payload.get("columns"), dict):
        return []
    try:
        origin = datetime.fromisoformat(str(payload.get("time_origin")).replace("Z", "+00:00"))
    except ValueError:
        return []
    if origin.tzinfo is None:
        return []
    days = set()
    for name in ("start_time", "time"):
        for value in payload["columns"].get(name) or ():
            if type(value) not in (int, float):
                continue
            try:
                day = _day((origin + timedelta(seconds=value)).isoformat(), timezone)
            except OverflowError:
                continue
            if day:
                days.add(day)
    return [min(days), max(days)] if days else []


def _receipt_scope(data: dict) -> dict | None:
    try:
        scope = ProviderScope.model_validate(data.get("provider_scope"))
        if selection := data.get("selected_interpretation"):
            scope.parts.extend(ProviderScope.model_validate(selection["provider_scope"]).parts)
        return scope.model_dump(mode="json")
    except ValidationError:
        return None


def _transfer_query(arguments: object) -> ArchiveQuery | None:
    try:
        if isinstance(arguments, str):
            arguments = json.loads(arguments)
        return ArchiveQuery.model_validate(arguments)
    except (ValueError, KeyError):
        return None


def _describe_journal(
    data: dict[str, Any],
    counts: dict[str, int],
    add_dates: AddDates,
    source_timezones: set[str],
) -> None:
    rows = data.get("entries", [])
    counts["context_entries"] = len(rows)
    for row in rows:
        add_dates(row, ("event_at", "window_start", "window_end", "entered_at"))
        _add_source_timezone(source_timezones, row.get("entry_timezone"))


def _describe_coverage(
    data: dict[str, Any], counts: dict[str, int], add_dates: AddDates, metadata_dates: list[str]
) -> None:
    counts["metadata_items"] = len(data.get("metrics", []))
    for metric in data.get("metrics", []):
        for row in metric.get("source_regimes", []):
            add_dates(row, ("first_date", "last_date"), metadata_dates)
        # Gap periods (one-metric cards) also send dates; count them as metadata.
        for row in (metric.get("retrieval") or {}).get("gaps") or []:
            add_dates(row, ("start_date", "end_date"), metadata_dates)


def _describe_daily(
    data: dict[str, Any],
    counts: dict[str, int],
    add_dates: AddDates,
    observation: Callable[[dict[str, Any]], None],
    profile_dates: list[str],
) -> None:
    for row in data.get("days", []):
        if any(row.get(metric) is not None for metric in METRICS):
            counts["daily_summaries"] += 1
            add_dates(row, ("date",))
    for row in data.get("profile", {}).values():
        counts["profile_measurements"] += 1
        add_dates(row, ("measured_at",), profile_dates)
    counts["chart_points"] = sum(
        value is not None
        for values in data.get("charts", {}).values()
        if isinstance(values, list)  # charts.sources is a card, not a series
        for value in values
    )
    if counts["chart_points"]:
        add_dates(data, ("end_date",))
    for day in data.get("derived", {}).get("days", []):
        result = day.get("result") or {}
        groups = result.get("streams", []) + result.get("manual_profile", [])
        selected = sum(cell["value"] is not None for cell in result.get("selected", {}).values())
        counts["derived_summaries"] += len(groups) + selected
        if selected:
            add_dates(result, ("date",))
        for interval in result.get("sleep", {}).get("sessions", []):
            counts["derived_observations"] += 1
            observation(interval)
        for group in groups:
            rows = group.get("observations", [])
            counts["derived_observations"] += len(rows)
            if rows or group.get("value") is not None:
                add_dates(result, ("date",))
            # A budget summary keeps a manual profile's date without its observations.
            add_dates(group, ("measured_at",), profile_dates)
            for row in rows:
                observation(row)
                add_dates(row, ("measured_at",), profile_dates)


def _describe_selected_sleep(
    data: dict,
    counts: dict[str, int],
    add_dates: AddDates,
    observation: Callable[[dict[str, Any]], None],
    metadata_dates: list[str],
) -> None:
    witnesses: set[str] = set()
    for day in data.get("summaries", []):
        if "total_evidence" not in day:
            counts["metadata_items"] += 1
            add_dates(day, ("date",), metadata_dates)
            continue
        counts["derived_summaries"] += 1
        add_dates(day, ("date",))
        witnesses.update(day["total_evidence"]["ids"])
        for interval in day["sessions"]:
            counts["derived_observations"] += 1
            observation(interval)
            witnesses.update(interval["evidence"]["ids"])
    counts["metadata_items"] += len(witnesses)


def _describe_summaries(
    data: dict[str, Any],
    counts: dict[str, int],
    add_dates: AddDates,
    observation: Callable[[dict[str, Any]], None],
    dates: _SummaryDates,
) -> None:
    for summary in data.get("summaries", []):
        if summary.get("state") == "absent":
            counts["metadata_items"] += 1
            continue
        counts["derived_summaries"] += 1
        add_dates(summary, ("date", "start", "end", "first_date", "last_date"))
        for day in summary.get("comparison_dates", []):
            parsed = _day(day, dates.timezone)
            if parsed:
                dates.observations.append(parsed)
        rows = summary.get("evidence", [])
        counts["derived_observations"] += len(rows)
        for row in rows:
            observation(row)
            add_dates(row, ("date",))
            if summary.get("source") == "manuel" and summary.get("kind") == "longitudinal":
                add_dates(row, ("date",), dates.profile)
        pairs = summary.get("pairs", [])
        counts["derived_observations"] += len(pairs)
        for pair in pairs:
            add_dates(pair, ("x_date", "y_date"))
    for cell in data.get("selected_interpretation", {}).get("cells", []):
        counts["derived_summaries"] += 1
        add_dates(cell, ("date",))
    for candidate in data.get("candidates", []):
        counts["derived_summaries"] += 1
        for day in candidate.get("evidence_dates", []):
            parsed = _day(day, dates.timezone)
            if parsed:
                dates.observations.append(parsed)


def neutral_receipt(success: bool) -> dict:
    """A value-free stand-in when a result cannot be described; nothing is inferred."""
    return {
        "action": "invalid",
        "outcome": "sent" if success else "refused",
        "counts": dict.fromkeys(COUNT_KEYS, 0),
        "unique_source_records": None,
        "requested": None,
        "timezone": "UTC",
        "source_timezones": [],
        "data_dates": None,
        "profile_dates": None,
        "metadata_dates": None,
        "fields": [],
        "provider_scope": None,
    }


class HealthTransfer:
    """One accepted turn, owned by its relay; ids never come from questions or the bridge."""

    def __init__(self) -> None:
        self.turn = uuid4().hex
        self.status = "active"
        self.calls: list[dict] = []
        self.failed_sends = 0

    def snapshot(self) -> dict:
        return {
            "turn": self.turn,
            "status": self.status,
            "calls": self.calls.copy(),
            "failed_sends": self.failed_sends,
            "counts": {key: sum(call["counts"][key] for call in self.calls) for key in COUNT_KEYS},
        }

    def log(self) -> dict:
        receipt = self.snapshot()
        # Browser disclosure keeps its dates and zones; operational logs receive only
        # numeric counts. Project explicitly so future receipt fields cannot leak here.
        summary = {
            "counts": receipt["counts"],
            "tool_calls": len(self.calls),
            "failed_sends": self.failed_sends,
        }
        archive = [call for call in self.calls if "by_representation" in call]
        if archive:
            for field in ("by_provider", "by_representation"):
                totals: Counter[str] = Counter()
                for call in archive:
                    totals.update(call[field])
                summary[field] = dict(totals)
            for field in ("response_bytes", "chunk_bytes"):
                summary[field] = sum(call[field] for call in archive)
            tracks = [call["counts"] for call in archive if "track_rows" in call["counts"]]
            for field in ("track_rows", "location_rows") if tracks else ():
                summary[field] = sum(counts[field] for counts in tracks)
        logger.info("Umay health transfer %s", json.dumps(summary))
        return receipt
