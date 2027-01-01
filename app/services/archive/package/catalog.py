"""Source evidence and owner history are mandatory, subject to the catalogue's exclusions.
Normalized rows are optional when retained evidence reproduces every stable field.
Keep the full normalized row when replay cannot prove an exact match.
"""

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Connection,
    LargeBinary,
    Select,
    Table,
    and_,
    case,
    func,
    or_,
    select,
)

import app.models  # noqa: F401  Named metadata is complete only after model registration.
from app.core.fit import FIT_EXERCISE, FIT_HEART_RATE
from app.core.providers import FIT, GARMIN, GOOGLE
from app.core.records import RecordType
from app.core.timeutil import as_utc
from app.db.base import Base
from app.db.dialect import database
from app.garmin.exchange import TOKEN_KIND
from app.models.state import RawHealthData

from ..normalization import normalize

ALL_COLUMNS = "all_columns"
NO_ROWS = "no_rows"
ALEMBIC_HEADS = "version_num → application.alembic_heads[]"
GARMIN_EXCHANGES = "garmin_exchanges"
SOLE_MEASUREMENTS = "sole_measurements"
WEBHOOK_HISTORY = "webhook_history"
CHUNK_STREAM_COLUMNS = {"plugin_payload_chunks": ("stream_id", "ordinal", "body")}

_TOKEN_METADATA = frozenset(("id", "fetched_at", "status_code", "body_size", "body_sha256"))
_DELIVERY_COLUMNS = (
    "plugin_id",
    "source",
    "payload_id",
    "import_id",
    "status",
    "error_code",
    "received_at",
)
_REPLAY_COLUMNS = ("_replay_key", "_replay_data_type", "_replay_payload", "_replay_raw_id")
_GENERATED = frozenset(("id", "created_at", "updated_at"))
_SOURCE_DEFAULTS = {
    "provider": GOOGLE,
    "source_record_id": None,
    "is_quarantined": False,
    "quarantine_reason": None,
}


class TableClass(StrEnum):
    RAW = "raw"
    PROVENANCE = "provenance"
    OWNER_INPUT = "owner_input"
    PLUGIN_RESULT = "plugin_result"
    DERIVED = "derived"
    OPERATIONAL = "operational"
    SECRET = "secret"


@dataclass(frozen=True, slots=True)
class TableSpec:
    name: str
    category: TableClass
    reason: str
    column_policy: str

    def __post_init__(self) -> None:
        if self.category == TableClass.SECRET and self.column_policy != NO_ROWS:
            raise ValueError("Secret tables cannot export rows / Gizli tablolar dışa aktarılamaz")


def _classify(
    category: TableClass, reason: str, column_policy: str, names: tuple[str, ...]
) -> tuple[TableSpec, ...]:
    return tuple(TableSpec(name, category, reason, column_policy) for name in names)


def _index_specs(specs: Iterable[TableSpec]) -> Mapping[str, TableSpec]:
    by_name: dict[str, TableSpec] = {}
    for spec in specs:
        if spec.name in by_name:
            raise ValueError(
                f"Duplicate table classification / Yinelenen tablo sınıfı {spec.name!r}"
            )
        by_name[spec.name] = spec
    return MappingProxyType(by_name)


# A schema addition must add its classification in the same commit.
TABLE_CATALOG = _index_specs(
    (
        *_classify(
            TableClass.RAW,
            "Stored source evidence / Saklanan kaynak kanıtı",
            ALL_COLUMNS,
            (
                "raw_health_data",
                "webhook_events",
                "webhook_notifications",
                "webhook_batch_items",
                "raw_health_data_versions",
                "raw_health_data_events",
                "raw_api_responses",
                "raw_health_data_rejections",
                "garmin_raw_records",
                "garmin_record_observations",
                "garmin_heart_sets",
                "garmin_heart_members",
                "garmin_daily_projections",
                "garmin_activity_results",
                "garmin_time_evidence",
                "garmin_day_times",
                "garmin_activity_files",
                "garmin_activity_file_results",
                "apple_payloads",
                "apple_raw_records",
                "plugin_payloads",
                "plugin_payload_chunks",
                "plugin_records",
                "plugin_observations",
                "plugin_legacy_archives",
            ),
        ),
        TableSpec(
            "garmin_api_responses",
            TableClass.RAW,
            "Token exchanges retain only ID, time, status, size and digest / "
            "Belirteç alışverişlerinde yalnız kimlik, zaman, durum, boyut ve özet saklanır",
            GARMIN_EXCHANGES,
        ),
        *_classify(
            TableClass.PROVENANCE,
            "Source identity, history and receipts / Kaynak kimliği, geçmişi ve makbuzları",
            ALL_COLUMNS,
            (
                "raw_health_data_identity",
                "raw_health_data_supersessions",
                "raw_source_chains",
                "raw_source_chain_events",
                "raw_source_pairs",
                "raw_source_devices",
                "raw_source_agreements",
                "raw_source_sightings",
                "identity_reconcile_state",
                "identity_deferred_deletions",
                "raw_health_data_seen",
                "retrieval_receipts",
                "retrieval_events",
                "retrieval_event_rejections",
                "apple_imports",
                "apple_sources",
                "plugin_import_operations",
                "apple_import_packages",
                "package_imports",
                "archive_redactions",
                "raw_health_data_pending_misses",
                "reconciliation_runs",
                "reconciliation_results",
            ),
        ),
        TableSpec(
            "plugin_webhook_deliveries",
            TableClass.PROVENANCE,
            "Receipt and outcome without replay keys or dispatch state / "
            "Yineleme anahtarları ve işleme durumu olmadan makbuz ve sonuç",
            WEBHOOK_HISTORY,
        ),
        # Member names are personal data. Keep them out of diagnostics and ZIP paths.
        TableSpec(
            "apple_import_package_members",
            TableClass.PROVENANCE,
            "Personal member names are data only / Kişisel dosya adları yalnızca veridir",
            ALL_COLUMNS,
        ),
        *_classify(
            TableClass.OWNER_INPUT,
            "Owner records and decisions / Kullanıcının kayıtları ve kararları",
            ALL_COLUMNS,
            (
                "manual_measurements",
                "manual_workouts",
                "manual_measurement_flag_events",
                "raw_source_decisions",
                "raw_rejection_acks",
                "user_profile",
                "plan_versions",
                "plan_state",
                "sleep_main_choice_events",
                "context_journal_entries",
                "context_journal_labels",
            ),
        ),
        TableSpec(
            "plugin_metric_results",
            TableClass.PLUGIN_RESULT,
            "Versioned plugin results / Eklenti sonuçlarının tüm sürümleri",
            ALL_COLUMNS,
        ),
        *_classify(
            TableClass.DERIVED,
            "Normalized measurements are optional only with replay evidence / "
            "Normalleştirilmiş ölçümler yalnız yeniden üretim kanıtıyla isteğe bağlıdır",
            SOLE_MEASUREMENTS,
            (
                "heart_rate",
                "heart_rate_variability",
                "oxygen_saturation",
                "sleep_sessions",
                "steps",
                "exercise_sessions",
                "resting_heart_rate",
                "vo2_max",
                "temperature",
                "respiratory_rate",
                "active_zone_minutes",
                "distance",
                "energy_expenditure",
                "weight",
                "scalar_metrics",
            ),
        ),
        *_classify(
            TableClass.DERIVED,
            "Normalized values and projections / Normalleştirilmiş değerler ve özet tablolar",
            ALL_COLUMNS,
            (
                "derived_days",
                "google_heart_hours",
                "google_step_hours",
                "coverage_hours",
                "coverage_sources",
                "garmin_tracks",
                "garmin_track_sessions",
                "plugin_projection_outputs",
            ),
        ),
        *_classify(
            TableClass.OPERATIONAL,
            "Installation and runtime state / Kurulum ve çalışma durumu",
            NO_ROWS,
            (
                "sync_state",
                "backfill_jobs",
                "reliability_state",
                "webhook_status_events",
                "garmin_pull_state",
                "garmin_normalization_state",
                "retrieval_checkpoints",
                "fetch_rounds",
                "derived_day_pending",
                "google_summary_discordant_days",
                "google_heart_pending",
                "google_heart_projection_state",
                "google_step_pending",
                "google_step_projection_state",
                "coverage_dirty",
                "coverage_projection_state",
                "appearance_settings",
                "display_preferences",
                "installed_plugins",
                "plugin_versions",
                "plugin_operations",
                "plugin_audit",
                "plugin_settings",
                "plugin_activation_slot",
                "plugin_catalog_snapshots",
                "plugin_applied_revisions",
                "plugin_event_outbox",
                "plugin_event_deliveries",
                "plugin_event_cursors",
                "plugin_runtime_capacity",
                "plugin_job_runs",
                "plugin_send_grants",
                "plugin_read_source_grants",
                "plugin_send_deliveries",
                "plugin_restart_sessions",
            ),
        ),
        *_classify(
            TableClass.SECRET,
            "Credentials and account binding / Kimlik bilgileri ve hesap bağlantısı",
            NO_ROWS,
            ("oauth_tokens", "oauth_credential_versions", "google_account_rebind_events"),
        ),
        TableSpec(
            "alembic_version",
            TableClass.OPERATIONAL,
            "Migration head identifiers / Son göç sürümlerinin kimlikleri",
            ALEMBIC_HEADS,
        ),
    )
)


def _check_names(actual: Iterable[str], expected: Iterable[str], inventory: str) -> None:
    present, classified = set(actual), set(expected)
    unclassified = present - classified
    stale = classified - present
    if unclassified or stale:
        raise ValueError(
            f"{inventory} | unclassified / sınıflandırılmamış {sorted(unclassified)!r} | "
            f"missing from inventory / envanterde yok {sorted(stale)!r}"
        )


def validate_inventory(migrated_tables: Iterable[str]) -> None:
    """Require exact agreement with both the models and the migrated base tables."""
    _check_names(Base.metadata.tables, TABLE_CATALOG.keys() - {"alembic_version"}, "ORM")
    _check_names(migrated_tables, TABLE_CATALOG, "Database / Veritabanı")


def preflight(connection: Connection) -> None:
    """Read only relation metadata on the PostgreSQL export snapshot connection."""
    relations = database(connection).archive_relations(connection)
    foreign = sorted(name for name, kind in relations if kind == "f")
    if foreign:
        raise ValueError(
            f"Unsupported foreign tables / Desteklenmeyen yabancı tablolar {foreign!r}"
        )
    validate_inventory(name for name, _ in relations)


def row_columns(name: str) -> tuple[str, ...]:
    """Names in the wire schema. Use select_rows for the SQL projection."""
    spec = TABLE_CATALOG[name]
    if spec.category != TableClass.SECRET:
        if spec.column_policy == WEBHOOK_HISTORY:
            return _DELIVERY_COLUMNS
        if spec.column_policy in (ALL_COLUMNS, GARMIN_EXCHANGES, SOLE_MEASUREMENTS):
            return tuple(Base.metadata.tables[name].columns.keys())
    return ()


def masked_columns(name: str) -> frozenset[str]:
    """Fields whose SQL projection is null on historical token exchanges."""
    spec = TABLE_CATALOG[name]
    return (
        frozenset(row_columns(name)) - _TOKEN_METADATA
        if spec.column_policy == GARMIN_EXCHANGES
        else frozenset()
    )


def binary_columns(name: str) -> frozenset[str]:
    return frozenset(
        key
        for key in row_columns(name)
        if isinstance(Base.metadata.tables[name].c[key].type, LargeBinary)
    )


def row_class(name: str, *, include_derived: bool) -> TableClass:
    spec = TABLE_CATALOG[name]
    if (
        spec.category == TableClass.DERIVED
        and spec.column_policy == SOLE_MEASUREMENTS
        and not include_derived
    ):
        return TableClass.PROVENANCE
    return spec.category


def select_rows(name: str, *, include_derived: bool) -> Select[Any] | None:
    """Select projected rows and, for the opt-out, evidence for the writer's replay check."""
    columns = row_columns(name)
    category = row_class(name, include_derived=include_derived)
    if not columns or (not include_derived and category == TableClass.DERIVED):
        return None
    table = Base.metadata.tables[name]
    policy = TABLE_CATALOG[name].column_policy
    if policy == GARMIN_EXCHANGES:
        masked = masked_columns(name)
        return select(
            *(
                case((table.c.kind != TOKEN_KIND, table.c[key])).label(key)
                if key in masked
                else table.c[key]
                for key in columns
            )
        )
    if policy == WEBHOOK_HISTORY:
        outcome = case((table.c.status == "pending", "incomplete"), else_=table.c.status)
        return select(
            *(outcome.label(key) if key == "status" else table.c[key] for key in columns)
        ).where(table.c.status != "nonce")
    statement = select(*(table.c[key] for key in columns))
    if policy == SOLE_MEASUREMENTS and not include_derived:
        return _with_replay_inputs(statement, table)
    return statement


# The native Garmin normalizer takes the device label from installation settings.
# A stored projection or membership link does not prove that historical label.
_RAW_TYPES = {
    "heart_rate": ("heart-rate", FIT_HEART_RATE.name),
    "heart_rate_variability": ("heart-rate-variability", "daily-heart-rate-variability"),
    "oxygen_saturation": ("oxygen-saturation", "daily-oxygen-saturation"),
    "sleep_sessions": ("sleep",),
    "steps": ("steps",),
    "exercise_sessions": ("exercise", FIT_EXERCISE.name),
    "resting_heart_rate": ("daily-resting-heart-rate",),
    "vo2_max": ("vo2-max", "daily-vo2-max", "run-vo2-max"),
    "temperature": ("core-body-temperature", "daily-sleep-temperature-derivations"),
    "respiratory_rate": ("daily-respiratory-rate", "respiratory-rate-sleep-summary"),
    "active_zone_minutes": ("active-zone-minutes",),
    "distance": ("distance",),
    "energy_expenditure": ("active-energy-burned", "total-calories"),
    "weight": ("weight",),
}
_FIT_TYPES = (FIT_EXERCISE.name, FIT_HEART_RATE.name)


def _replay_type(table: Table) -> ColumnElement[bool]:
    raw = RawHealthData.__table__
    if table.name == "scalar_metrics":
        return and_(table.c.provider == GOOGLE, raw.c.data_type == table.c.data_type)
    return and_(
        raw.c.data_type.in_(_RAW_TYPES[table.name]),
        or_(
            and_(table.c.provider == GOOGLE, raw.c.data_type.not_in(_FIT_TYPES)),
            and_(table.c.provider.in_((GARMIN, FIT)), raw.c.data_type.in_(_FIT_TYPES)),
        ),
    )


def _with_replay_inputs(statement: Select[Any], table: Table) -> Select[Any]:
    raw = RawHealthData.__table__
    matches = (
        raw.c.google_data_point_id == table.c.google_data_point_id,
        _replay_type(table),
    )
    # Do not let competing source records select a winner for replay.
    one_match = select(func.count()).where(*matches).correlate(table).scalar_subquery() == 1
    return statement.outerjoin_from(table, raw, and_(*matches, one_match)).add_columns(
        raw.c.google_data_point_id.label(_REPLAY_COLUMNS[0]),
        raw.c.data_type.label(_REPLAY_COLUMNS[1]),
        raw.c.raw_json.label(_REPLAY_COLUMNS[2]),
        raw.c.id.label(_REPLAY_COLUMNS[3]),
    )


def garmin_exchange_has_content(kind: object) -> bool:
    if kind is not None and (not isinstance(kind, str) or not kind):
        raise ValueError("Invalid exchange kind / Geçersiz alışveriş türü")
    return kind is not None and kind != TOKEN_KIND


def project_row(
    name: str,
    values: Mapping[str, object],
    *,
    include_derived: bool,
    decode_json: Callable[[object], object] | None = None,
) -> Mapping[str, object] | None:
    """Apply the catalogue again at the sink, without reading any excluded field."""
    spec = TABLE_CATALOG.get(name)
    if spec is None:
        return values
    if spec.column_policy == GARMIN_EXCHANGES:
        kind = values.get("kind")
        if not garmin_exchange_has_content(kind):
            masked = masked_columns(name)
            if kind is None and any(values.get(key) is not None for key in masked):
                raise ValueError("Missing exchange kind / Alışveriş türü eksik")
            return {key: None if key in masked else values[key] for key in row_columns(name)}
    if spec.column_policy == WEBHOOK_HISTORY:
        status = values["status"]
        if not isinstance(status, str):
            raise ValueError("Invalid delivery status / Geçersiz teslimat durumu")
        if status == "nonce":
            return None
        return {key: values[key] for key in _DELIVERY_COLUMNS} | {
            "status": "incomplete" if status == "pending" else status
        }
    if spec.column_policy == SOLE_MEASUREMENTS and not include_derived:
        if _reproduces_measurement(name, values, decode_json):
            return None
        return {key: value for key, value in values.items() if key not in _REPLAY_COLUMNS}
    return values


def _reproduces_measurement(
    name: str, values: Mapping[str, object], decode_json: Callable[[object], object] | None
) -> bool:
    key, kind, payload, _ = (values.get(column) for column in _REPLAY_COLUMNS)
    if not isinstance(key, str) or key != values.get("google_data_point_id"):
        return False
    if not isinstance(kind, str) or not isinstance(payload, dict):
        return False
    kinds = (values.get("data_type"),) if name == "scalar_metrics" else _RAW_TYPES[name]
    if kind not in kinds or (values.get("provider") == GOOGLE) == (kind in _FIT_TYPES):
        return False
    replayed = normalize(RecordType(kind), payload)
    if replayed is None or replayed.model.__tablename__ != name:
        return False
    expected = _SOURCE_DEFAULTS | replayed.values | {"google_data_point_id": key}
    stable = set(row_columns(name)) - _GENERATED
    return (
        expected.keys() == stable
        and stable <= values.keys()
        and all(_same_value(expected[column], values[column], decode_json) for column in stable)
    )


def _same_value(
    expected: object, stored: object, decode_json: Callable[[object], object] | None
) -> bool:
    if isinstance(expected, datetime) and isinstance(stored, datetime):
        return as_utc(expected) == as_utc(stored)
    if isinstance(expected, dict | list):
        stored = decode_json(stored) if decode_json is not None else stored
        return isinstance(stored, dict | list) and json.dumps(
            expected, sort_keys=True
        ) == json.dumps(stored, sort_keys=True)
    return type(expected) is type(stored) and expected == stored
