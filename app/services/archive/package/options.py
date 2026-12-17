"""Snapshot-local option predicates and portable normalized quarantine decisions."""

from collections.abc import AsyncGenerator, Mapping
from typing import Any, get_args

from sqlalchemy import ColumnElement, String, Table, cast, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.ddl import sort_tables

from app.core.fit import FIT_FILE
from app.core.plugin_types import ProjectionKind
from app.core.providers import FIT, GARMIN, GOOGLE
from app.db.base import Base

from .catalog import SOLE_MEASUREMENTS, TABLE_CATALOG
from .encode import ColumnSchema, EncodedRow, encode_row

LOCATION_REASON = (
    "FIT file, track or dependent evidence omitted / "
    "FIT dosyası, rota veya bunlara bağlı kanıt dışarıda bırakıldı"
)
OMIT_GPS_HELP = (
    "Omit GPS files and tracks / GPS dosyalarını ve rotaları dışarıda bırak. "
    "Retained Garmin activity coordinates, route summaries, raw exchanges, plugin bodies, "
    "time zones, notes and filenames can still disclose places. / "
    "Pakette kalan Garmin etkinlik koordinatları, rota özetleri, ham istek ve yanıtlar, "
    "eklenti içerikleri, saat dilimleri, notlar ve dosya adları yer bilgisi içerebilir."
)
DERIVED_LIMIT = (
    "Without derived data, this package is an incomplete recovery source until plugin "
    "projection replay inputs are available. / Eklenti izdüşümlerini yeniden üretmek için "
    "gereken girdiler eklenene kadar türetilmiş verileri içermeyen paket eksik bir "
    "kurtarma kaynağıdır."
)
WHOLE_LOCATION_TABLES = frozenset(
    {"garmin_activity_files", "garmin_tracks", "garmin_track_sessions"}
)
_TYPED_FIT_EVIDENCE = (
    "raw_health_data",
    "raw_health_data_versions",
    "raw_health_data_events",
    "raw_health_data_identity",
    "raw_health_data_supersessions",
    "raw_source_chains",
    "raw_source_chain_events",
    "raw_source_devices",
    "raw_source_pairs",
    "raw_source_agreements",
    "raw_source_sightings",
    "identity_reconcile_state",
    "identity_deferred_deletions",
    "raw_health_data_pending_misses",
)
_LEGACY_FIT_PARENTS = (
    "raw_health_data",
    "raw_health_data_versions",
    "garmin_activity_files",
    "garmin_activity_file_results",
)
QUARANTINE_MEMBER = "tables/provenance/normalized_quarantine.jsonl"
_QUARANTINE_FIELDS = (
    ColumnSchema("table", "text", False),
    ColumnSchema("provider", "text", False),
    ColumnSchema("google_data_point_id", "text", False),
    ColumnSchema("is_quarantined", "boolean", False),
    ColumnSchema("quarantine_reason", "text", True),
)
_SCALAR_FIELDS = (*_QUARANTINE_FIELDS, ColumnSchema("data_type", "text", False))


def _legacy_file_refs(omitted: Mapping[str, ColumnElement[bool]]) -> ColumnElement[bool]:
    tables = Base.metadata.tables
    mapping = tables["plugin_legacy_archives"]
    # Fixed catalogue names and actual primary keys. A stored name never selects a relation.
    return or_(
        *(
            (mapping.c.legacy_table == name)
            & select(1)
            .where(legacy_key_matches(tables[name], mapping), omitted[name])
            .correlate(mapping)
            .exists()
            for name in _LEGACY_FIT_PARENTS
        )
    )


def legacy_key_matches(table: Table, mapping: Table) -> ColumnElement[bool]:
    """Whether a catalogue row's id is the key a legacy archive mapping row recorded."""
    key = cast(table.c.id, String)
    if table.name == "raw_health_data":
        return func.replace(key, "-", "") == func.replace(mapping.c.legacy_pk, "-", "")
    return key == mapping.c.legacy_pk


def _fk_omissions(
    table: Table, parent: Table, omitted: ColumnElement[bool]
) -> list[ColumnElement[bool]]:
    return [
        select(1)
        .where(omitted, *(element.parent == element.column for element in key.elements))
        .correlate(table)
        .exists()
        for key in table.foreign_key_constraints
        if key.referred_table is parent
    ]


def _projection_omissions(omitted: Mapping[str, ColumnElement[bool]]) -> ColumnElement[bool]:
    tables = Base.metadata.tables
    output = tables["plugin_projection_outputs"]
    return or_(
        *(
            select(1)
            .where(
                omitted[name],
                tables[name].c.plugin_id == output.c.plugin_id,
                tables[name].c[identifier] == output.c.record_id,
            )
            .correlate(output)
            .exists()
            for name, identifier in (
                ("plugin_records", "id"),
                ("plugin_legacy_archives", "canonical_record_id"),
            )
        )
    )


def _logical_omissions(table: Table, omitted: dict[str, ColumnElement[bool]]) -> None:
    output = Base.metadata.tables["plugin_projection_outputs"]
    if table is output:
        omitted[table.name] = _projection_omissions(omitted)
    elif table.name in get_args(ProjectionKind.__value__):
        depends_on_receipt = (
            select(1)
            .where(omitted[output.name], output.c.kind == table.name, output.c.row_id == table.c.id)
            .correlate(table)
            .exists()
        )
        omitted[table.name] = (
            or_(omitted[table.name], depends_on_receipt)
            if table.name in omitted
            else depends_on_receipt
        )


def location_omissions() -> dict[str, ColumnElement[bool]]:
    """Close omissions over declared keys and owner-scoped logical receipt links."""
    tables = Base.metadata.tables
    omitted = {name: tables[name].c.data_type == FIT_FILE.name for name in _TYPED_FIT_EVIDENCE}
    omitted.update(dict.fromkeys(WHOLE_LOCATION_TABLES, true()))
    results = tables["garmin_activity_file_results"]
    omitted[results.name] = results.c.file_id.is_not(None)
    scalar = tables["scalar_metrics"]
    omitted[scalar.name] = (scalar.c.data_type == FIT_FILE.name) & scalar.c.provider.in_(
        (GOOGLE, GARMIN, FIT)
    )
    legacy = tables["plugin_legacy_archives"]
    dependencies = [(tables[name], legacy) for name in _LEGACY_FIT_PARENTS]
    output = tables["plugin_projection_outputs"]
    dependencies.extend(((legacy, output), (tables["plugin_records"], output)))
    dependencies.extend((output, tables[name]) for name in get_args(ProjectionKind.__value__))
    for table in sort_tables(tables.values(), extra_dependencies=dependencies):
        if table is legacy:
            omitted[table.name] = _legacy_file_refs(omitted)
        if table.name in WHOLE_LOCATION_TABLES:
            continue
        _logical_omissions(table, omitted)
        parents = sorted({key.referred_table.name for key in table.foreign_key_constraints})
        clauses = [
            clause
            for name in parents
            if name in omitted
            for clause in _fk_omissions(table, tables[name], omitted[name])
        ]
        if clauses:
            if table.name in omitted:
                clauses.insert(0, omitted[table.name])
            omitted[table.name] = or_(*clauses)
    return omitted


async def location_exclusion(
    session: AsyncSession, name: str, omitted: ColumnElement[bool]
) -> dict[str, object]:
    table = Base.metadata.tables[name]
    rows = await session.scalar(select(func.count()).select_from(table).where(omitted))
    return {
        "name": name,
        "class": TABLE_CATALOG[name].category,
        "switch": "omit_gps_files_and_tracks",
        "reason": LOCATION_REASON,
        "rows": int(rows or 0),
    }


def _quarantine_filter(table: Table) -> ColumnElement[bool]:
    return or_(table.c.is_quarantined.is_(True), table.c.quarantine_reason.is_not(None))


def resolve_exclusions(
    excluded: tuple[Mapping[str, object], ...], exported: Mapping[str, int]
) -> tuple[Mapping[str, object], ...]:
    result = []
    for entry in excluded:
        name, rows = entry["name"], entry.get("rows")
        if entry.get("switch") == "derived" and isinstance(name, str) and isinstance(rows, int):
            entry = {**entry, "rows": rows - exported.get(name, 0)}
        result.append(entry)
    return tuple(result)


async def omitted_quarantine_count(
    session: AsyncSession, omitted: Mapping[str, ColumnElement[bool]]
) -> int:
    total = 0
    for name, predicate in omitted.items():
        if TABLE_CATALOG[name].column_policy == SOLE_MEASUREMENTS:
            table = Base.metadata.tables[name]
            count = await session.scalar(
                select(func.count()).select_from(table).where(_quarantine_filter(table), predicate)
            )
            total += count or 0
    return total


async def normalized_quarantine(
    session: AsyncSession, omitted: Mapping[str, ColumnElement[bool]]
) -> AsyncGenerator[EncodedRow, None]:
    for name, spec in sorted(TABLE_CATALOG.items()):
        if spec.column_policy != SOLE_MEASUREMENTS:
            continue
        table = Base.metadata.tables[name]
        fields = _SCALAR_FIELDS if name == "scalar_metrics" else _QUARANTINE_FIELDS
        columns = [table.c[field.name] for field in fields if field.name != "table"]
        statement = (
            select(*columns)
            .where(_quarantine_filter(table))
            .order_by(*(table.c[key] for key in ("provider", "google_data_point_id")))
        )
        if name == "scalar_metrics":
            statement = statement.order_by(table.c.data_type)
        if name in omitted:
            statement = statement.where(~omitted[name])
        rows = await session.stream(statement, execution_options={"yield_per": 1000})
        try:
            async for row in rows.mappings():
                values: dict[str, Any] = dict(row)
                yield encode_row(fields, {"table": name, **values})
        finally:
            await rows.close()
