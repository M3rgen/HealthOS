"""Validate historical package receipts before a future importer binds their values."""

import json
import re
from collections.abc import Mapping, Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType

from app.services.archive.package.catalog import TABLE_CATALOG, row_columns
from app.services.archive.package.encode import JsonText

# Each supported revision describes the full exportable set. Export options can omit a subset.
# The sets are frozen per revision, never derived from today's catalogue: a table a later
# revision adds must not appear in an older one. A PostgreSQL test pins every set against the
# tables the shipped migrations create at that revision
# (test_independent_virgin_catalogues_cover_all_shipped_revisions).
_JOURNAL = frozenset({"context_journal_entries", "context_journal_labels"})
_RECEIPT = frozenset({"package_imports"})
_AT_0055 = frozenset(
    {
        "active_zone_minutes",
        "apple_import_package_members",
        "apple_import_packages",
        "apple_imports",
        "apple_payloads",
        "apple_raw_records",
        "apple_sources",
        "coverage_hours",
        "coverage_sources",
        "derived_days",
        "distance",
        "energy_expenditure",
        "exercise_sessions",
        "garmin_activity_file_results",
        "garmin_activity_files",
        "garmin_activity_results",
        "garmin_api_responses",
        "garmin_daily_projections",
        "garmin_day_times",
        "garmin_heart_members",
        "garmin_heart_sets",
        "garmin_raw_records",
        "garmin_record_observations",
        "garmin_time_evidence",
        "garmin_track_sessions",
        "garmin_tracks",
        "google_heart_hours",
        "google_step_hours",
        "heart_rate",
        "heart_rate_variability",
        "identity_deferred_deletions",
        "identity_reconcile_state",
        "manual_measurement_flag_events",
        "manual_measurements",
        "manual_workouts",
        "oxygen_saturation",
        "plan_state",
        "plan_versions",
        "plugin_import_operations",
        "plugin_legacy_archives",
        "plugin_metric_results",
        "plugin_observations",
        "plugin_payload_chunks",
        "plugin_payloads",
        "plugin_projection_outputs",
        "plugin_records",
        "plugin_webhook_deliveries",
        "raw_api_responses",
        "raw_health_data",
        "raw_health_data_events",
        "raw_health_data_identity",
        "raw_health_data_pending_misses",
        "raw_health_data_rejections",
        "raw_health_data_seen",
        "raw_health_data_supersessions",
        "raw_health_data_versions",
        "raw_rejection_acks",
        "raw_source_agreements",
        "raw_source_chain_events",
        "raw_source_chains",
        "raw_source_decisions",
        "raw_source_devices",
        "raw_source_pairs",
        "raw_source_sightings",
        "reconciliation_results",
        "reconciliation_runs",
        "respiratory_rate",
        "resting_heart_rate",
        "retrieval_event_rejections",
        "retrieval_events",
        "retrieval_receipts",
        "scalar_metrics",
        "sleep_main_choice_events",
        "sleep_sessions",
        "steps",
        "temperature",
        "user_profile",
        "vo2_max",
        "webhook_batch_items",
        "webhook_events",
        "webhook_notifications",
        "weight",
    }
)
_AT_0056 = _AT_0055 | _JOURNAL
_AT_0061 = _AT_0056 | _RECEIPT
_AT_0064 = _AT_0061 | {"archive_redactions"}
RECEIPT_TABLES = MappingProxyType(
    {
        "20261203_0055_apple_packages": _AT_0055,
        "20261203_0056_context_journal": _AT_0056,
        "20261203_0057_plugin_read_src": _AT_0056,
        "20261204_0058_selected_dirty": _AT_0056,
        "20261204_0059_selected_inputs": _AT_0056,
        "20261208_0060_no_replace": _AT_0056,
        "20261208_0061_package_imports": _AT_0061,
        "20261211_0062_plugin_no_replace": _AT_0061,
        "20261213_0063_daily_validity": _AT_0061,
        "20261227_0064_token_placeholder": _AT_0064,
        "20261227_0065_token_rewrite": _AT_0064,
        "20261227_0066_weight_provider": _AT_0064,
    }
)
# Today's exportable catalogue, for the pin: every table of the newest set and no other.
EXPORTABLE = frozenset(name for name in TABLE_CATALOG if row_columns(name))
_SHA256 = re.compile(r"[0-9a-f]{64}")
# Distribution versions allow epoch, release, prerelease, post and development tags and local
# labels. Keep the original spelling, including the metadata fallback 0+unknown.
_VERSION = re.compile(
    r"v?(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*"
    r"(?:[-_.]?(?:alpha|beta|preview|pre|rc|a|b|c)[-_.]?[0-9]*)?"
    r"(?:-[0-9]+|[-_.]?(?:post|rev|r)[-_.]?[0-9]*)?"
    r"(?:[-_.]?dev[-_.]?[0-9]*)?"
    r"(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?",
    re.ASCII | re.IGNORECASE,
)
_INVALID = "Invalid historical receipt / Geçersiz geçmiş makbuz"


@dataclass(frozen=True, slots=True)
class ReceiptImage:
    id: int
    imported_at: datetime
    manifest_sha256: str
    format_version: int
    source_app_version: str
    source_alembic_heads: tuple[str, ...]
    table_counts: JsonText
    result: str


class _ObjectPairs(list[tuple[str, object]]):
    """Distinguish JSON objects from arrays and retain repeated keys for rejection."""


def _validate_counts(counts: JsonText, allowed: Set[str]) -> None:
    try:
        pairs = json.loads(counts.data.decode("utf-8"), object_pairs_hook=_ObjectPairs)
    except (ValueError, RecursionError):
        raise ValueError(_INVALID) from None
    if not isinstance(pairs, _ObjectPairs):
        raise ValueError(_INVALID)
    seen: set[str] = set()
    for name, count in pairs:
        if name not in allowed or name in seen or type(count) is not int or not 0 <= count < 2**63:
            raise ValueError(_INVALID)
        seen.add(name)


def validate_receipt(image: ReceiptImage, revisions: Mapping[str, Set[str]]) -> None:
    """Validate the eight fields without coercion or inventing missing historical counts."""
    if (
        type(image.id) is not int
        or not 1 <= image.id < 2**63
        or not isinstance(image.imported_at, datetime)
        or image.imported_at.utcoffset() != timedelta()
        or not isinstance(image.manifest_sha256, str)
        or not _SHA256.fullmatch(image.manifest_sha256)
        or type(image.format_version) is not int
        or image.format_version != 1
        or not isinstance(image.source_app_version, str)
        or not 1 <= len(image.source_app_version) <= 128
        or not _VERSION.fullmatch(image.source_app_version)
        or image.result != "passed"
    ):
        raise ValueError(_INVALID)
    heads = image.source_alembic_heads
    if (
        not isinstance(heads, tuple)
        or len(heads) != 1
        or not isinstance(heads[0], str)
        or heads[0] not in revisions
        or not isinstance(image.table_counts, JsonText)
    ):
        raise ValueError(_INVALID)
    _validate_counts(image.table_counts, revisions[heads[0]])
