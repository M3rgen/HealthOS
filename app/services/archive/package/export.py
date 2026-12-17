"""Plan and write the catalogue's closed projection from a single read-only snapshot."""

import json
import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from inspect import isawaitable
from typing import Any, BinaryIO
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Select,
    String,
    Text,
    case,
    cast,
    column,
    func,
    literal,
    select,
    table,
    union,
)
from sqlalchemy.engine import Connection, RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Subquery

from app.core.config import get_settings
from app.core.plugin_versions import SEMVER
from app.core.records import RecordType
from app.core.timeutil import as_utc
from app.core.version import app_version
from app.db.base import Base
from app.db.dialect import PostgreSQL, database
from app.models.coverage_projection import CoverageDirty, CoverageHour
from app.models.plugins import PluginAppliedRevision, PluginVersion
from app.models.state import RawHealthData

from . import catalog, rebuild_contract
from .encode import (
    ByteSource,
    ColumnSchema,
    EncodedRow,
    JsonText,
    TableSchema,
    decode_json_text,
    encode_row,
    utc_timestamp,
)
from .encode import table_schema as describe_table
from .locations import PAYLOAD_FIELDS, has_position
from .options import (
    DERIVED_LIMIT,
    LOCATION_REASON,
    OMIT_GPS_HELP,
    QUARANTINE_MEMBER,
    WHOLE_LOCATION_TABLES,
    location_exclusion,
    location_omissions,
    normalized_quarantine,
    omitted_quarantine_count,
    resolve_exclusions,
)
from .privacy import ExportSecrets
from .replay_retention import ReplayRetention
from .writer import (
    MANIFEST_BYTES,
    Auxiliary,
    ManifestMetadata,
    Package,
    Snapshot,
    TableStream,
    write_scoped_package,
)

# Inline values have a fixed SQL byte cap. Cursor batches are limited independently
# of the size of any stored field. Large fields use keyed reads in the same snapshot.
_INLINE_BYTES = 4096
_CURSOR_BYTES = 1024**2
_JSON = ("json", "jsonb")
_WIDE = (*_JSON, "text", "bytes")
_REPLAY_RECORD_FIELDS = ("name", "dataPointName", "startTime", "endTime", "dataSource")
_ALEMBIC = table("alembic_version", column("version_num", String))
_OWNER_FIELDS = (
    ColumnSchema("plugin_id", "text", False),
    ColumnSchema("version", "text", True),
    ColumnSchema("archive_sha256", "text", True),
    ColumnSchema("manifest_sha256", "text", True),
)
_NOT_HELD = (
    "Original Apple upload bytes / Özgün Apple yükleme baytları",
    "Umay conversations / Umay konuşmaları",
    "External work shifts / Harici vardiya kayıtları",
)
_EXTRA_EXCLUSIONS = (
    {
        "name": "plugin_volumes",
        "class": "operational",
        "reason": "Plugin files and volumes / Eklenti dosyaları ve veri birimleri",
    },
)
_DERIVED_REASON = "Derived layer disabled / Türetilmiş katman kapalı"


@dataclass(frozen=True, slots=True)
class ExportOptions:
    derived: bool = True
    secrets: ExportSecrets = field(default_factory=ExportSecrets, repr=False)
    source_precedence: Mapping[str, object] = field(default_factory=dict)
    provider_scope: Mapping[str, object] = field(default_factory=dict)
    read_context: Mapping[str, object] = field(default_factory=dict)
    omit_gps_files_and_tracks: bool = False


@dataclass(frozen=True, slots=True)
class PreparedChecks:
    rows: AsyncGenerator[EncodedRow, None]
    source_precedence: Mapping[str, object]
    provider_scope: Mapping[str, object]
    read_context: Mapping[str, object]
    replay: rebuild_contract.ReplayAdapters | None = None


Checks = Callable[
    [AsyncSession, Snapshot], AsyncGenerator[EncodedRow, None] | Awaitable[PreparedChecks]
]


class SnapshotExportError(RuntimeError):
    """The database failed while producing or closing the export snapshot."""


@dataclass(frozen=True, slots=True)
class TableEstimate:
    """The adapter reports an unknown physical relation size as None."""

    name: str
    category: catalog.TableClass
    rows: int
    relation_bytes: int | None
    estimated_output_bytes: int


@dataclass(frozen=True, slots=True)
class ExportPlan:
    tables: tuple[TableEstimate, ...]
    google_body_bytes: int
    upper_disk_bytes: int | None
    excluded: tuple[Mapping[str, object], ...]
    not_held_at_source: tuple[str, ...] = _NOT_HELD
    omit_gps_help: str = OMIT_GPS_HELP
    residual_location: Mapping[str, int] | None = None
    recovery_limit: str | None = None
    replay_limitations: tuple[Mapping[str, object], ...] = ()


@dataclass(frozen=True, slots=True)
class _Projection:
    schema: TableSchema
    statement: Select[Any]
    identity: tuple[str, ...]
    replay: bool


@dataclass(frozen=True, slots=True)
class _SnapshotRead:
    session: AsyncSession
    adapter: PostgreSQL
    snapshot: Snapshot
    projections: tuple[_Projection, ...]
    excluded: tuple[Mapping[str, object], ...]
    omitted: Mapping[str, ColumnElement[bool]]


def _projection(session: AsyncSession, name: str, options: ExportOptions) -> _Projection | None:
    statement = catalog.select_rows(name, include_derived=options.derived)
    if statement is None:
        return None
    source = Base.metadata.tables[name]
    spec = catalog.TABLE_CATALOG[name]
    category = catalog.row_class(name, include_derived=options.derived)
    schema = describe_table(source, category, session.get_bind().dialect)
    return _Projection(
        schema,
        statement,
        tuple(col.name for col in source.primary_key),
        spec.column_policy == catalog.SOLE_MEASUREMENTS and not options.derived,
    )


@asynccontextmanager
async def _snapshot_read(session: AsyncSession, options: ExportOptions):
    adapter = database(session)
    async with (
        session.begin(),
        adapter.readonly(session, repeatable=True),
        adapter.archive_streams(session),
    ):
        began = await adapter.archive_snapshot_time(session)
        connection = await session.connection()
        await connection.run_sync(catalog.preflight)
        projections, excluded = [], []
        omitted = location_omissions() if options.omit_gps_files_and_tracks else {}
        for name, spec in sorted(catalog.TABLE_CATALOG.items()):
            projection = _projection(session, name, options)
            if name in omitted and projection is not None:
                exclusion = await location_exclusion(session, name, omitted[name])
                if exclusion["rows"] or name in WHOLE_LOCATION_TABLES:
                    excluded.append(exclusion)
                if name in WHOLE_LOCATION_TABLES:
                    continue
                projection = replace(
                    projection, statement=projection.statement.where(~omitted[name])
                )
            if projection is not None:
                projections.append(projection)
            if not options.derived and (
                spec.category == catalog.TableClass.DERIVED or (projection and projection.replay)
            ):
                statement = (
                    projection.statement.with_only_columns(func.count(), maintain_column_froms=True)
                    if projection and projection.replay
                    else select(func.count()).select_from(Base.metadata.tables[name])
                )
                excluded.append(
                    {
                        "name": name,
                        "class": spec.category,
                        "reason": _DERIVED_REASON,
                        "switch": "derived",
                        "rows": await session.scalar(statement),
                    }
                )
            elif projection is None or spec.column_policy in {
                catalog.GARMIN_EXCHANGES,
                catalog.WEBHOOK_HISTORY,
            }:
                excluded.append({"name": name, "class": spec.category, "reason": spec.reason})
        if removed := await omitted_quarantine_count(session, omitted):
            excluded.append(
                {
                    "name": QUARANTINE_MEMBER,
                    "class": catalog.TableClass.PROVENANCE,
                    "reason": LOCATION_REASON,
                    "switch": "omit_gps_files_and_tracks",
                    "rows": removed,
                }
            )
        yield _SnapshotRead(
            session,
            adapter,
            {"isolation": "repeatable read, read only", "began_at": utc_timestamp(began)},
            tuple(projections),
            (*excluded, *_EXTRA_EXCLUSIONS),
            omitted,
        )


@asynccontextmanager
async def _cursor(session: AsyncSession, statement: Select, *, partition: int = 2000):
    # One-off inventory projections should not accumulate in the shared engine's cache.
    rows = await session.stream(
        statement, execution_options={"yield_per": partition, "compiled_cache": None}
    )
    try:
        yield rows.mappings()
    finally:
        await rows.close()


def _field_bytes(adapter: PostgreSQL, kind: str, value: ColumnElement[Any]):
    return value if kind == "bytes" else adapter.archive_text_bytes(value)


def _lengths(read: _SnapshotRead, projection: _Projection):
    selected = projection.statement.selected_columns
    return {
        col.name: func.length(_field_bytes(read.adapter, col.type, selected[col.name]))
        for col in projection.schema.columns
        if col.type in _WIDE
    }


def _row_query(read: _SnapshotRead, projection: _Projection):
    lengths = _lengths(read, projection)
    selected = projection.statement.selected_columns
    values = []
    for col in projection.schema.columns:
        name = col.name
        if name in lengths:
            values.append(lengths[name].label(f"_bytes_{name}"))
        if col.type == "bytes":
            continue
        value = selected[name]
        if name in lengths and name not in projection.identity:
            # Textual JSON must reach the writer before driver decoding.
            value = case((lengths[name] <= _INLINE_BYTES, cast(value, Text)))
        values.append(value.label(name))
    if projection.replay:
        payload = selected["_replay_payload"]
        length = func.length(read.adapter.archive_text_bytes(payload))
        values.extend(
            (
                selected["_replay_key"],
                selected["_replay_data_type"],
                case((length <= _INLINE_BYTES, cast(payload, Text))).label("_replay_payload"),
                selected["_replay_raw_id"],
            )
        )
    if "_recipe" in selected:
        values.append(selected["_recipe"])
    statement = projection.statement.with_only_columns(*values, maintain_column_froms=True)
    if any(col.type == "bytes" for col in projection.schema.columns):
        statement = statement.order_by(*(selected[name] for name in projection.identity))
    return statement


def _slice_source(
    read: _SnapshotRead, projection: _Projection, col: ColumnSchema, row: RowMapping, size: int
) -> ByteSource:
    selected = projection.statement.selected_columns
    table_columns = Base.metadata.tables[projection.schema.name].c
    filters = tuple(table_columns[name] == row[name] for name in projection.identity)
    if not filters:
        raise ValueError("Wide field has no row identity / Geniş alanın satır kimliği yok")
    if projection.schema.name == "garmin_api_responses":
        # The slice can only read the exchange kind bound by the projected row.
        filters += (table_columns.kind == row["kind"],)

    async def read_slice(offset: int, length: int) -> bytes:
        field = _field_bytes(read.adapter, col.type, selected[col.name])
        statement = projection.statement.with_only_columns(
            func.substr(field, offset + 1, length), maintain_column_froms=True
        ).where(*filters)
        value = (await read.session.execute(statement)).scalar_one()
        return bytes(value)

    return ByteSource(size, read_slice)


def _row_value(
    read: _SnapshotRead, projection: _Projection, col: ColumnSchema, row: RowMapping
) -> object:
    size = row.get(f"_bytes_{col.name}")
    if size is not None and (
        col.type == "bytes" or (size > _INLINE_BYTES and col.name not in projection.identity)
    ):
        return _slice_source(read, projection, col, row, size)
    value = row.get(col.name)
    if col.type in _JSON and value is not None:
        return JsonText(value.encode())
    if col.type == "timestamp":
        return as_utc(value)
    return value


async def _replay_field_bytes(
    read: _SnapshotRead, field: ColumnElement[Any], raw_id: UUID
) -> bytes:
    raw = RawHealthData.__table__
    statement = select(field).where(raw.c.id == raw_id)
    size = await read.session.scalar(
        statement.with_only_columns(func.length(field), maintain_column_froms=True)
    )
    if size is None:
        return b""

    async def read_slice(offset: int, length: int) -> bytes:
        return (
            await read.session.execute(
                statement.with_only_columns(
                    func.substr(field, offset + 1, length), maintain_column_froms=True
                )
            )
        ).scalar_one()

    return await _read_field(ByteSource(size, read_slice))


async def _read_field(source: ByteSource) -> bytes:
    data = bytearray()
    async for chunk in source.chunks():
        data.extend(chunk)
    return bytes(data)


async def _replay_payload(read: _SnapshotRead, row: RowMapping) -> object:
    inline = row["_replay_payload"]
    if inline is not None:
        return json.loads(inline)
    # In a wide raw record, only read the keys that the record normalizer uses.
    # Keep whole payload objects, which can themselves be normalized attributes.
    spec = RecordType(row["_replay_data_type"])
    fields = (*_REPLAY_RECORD_FIELDS, spec.json_key, spec.payload_key, spec.name)
    raw_json = RawHealthData.__table__.c.raw_json
    payload = {}
    for name in dict.fromkeys(fields):
        field = read.adapter.archive_text_bytes(raw_json.op("->")(literal(name)))
        value = await _replay_field_bytes(read, field, row["_replay_raw_id"])
        if value:
            payload[name] = json.loads(value)
    return payload


async def _rows(read: _SnapshotRead, projection: _Projection):
    # Budget one inline value per projected column, plus room for scalar values,
    # PKs, and the optional replay input. No payload crosses the cursor unbounded.
    partition = min(
        2000, max(1, _CURSOR_BYTES // (_INLINE_BYTES * (4 + len(projection.schema.columns))))
    )
    async with _cursor(read.session, _row_query(read, projection), partition=partition) as rows:
        async for row in rows:
            values = {
                col.name: _row_value(read, projection, col, row)
                for col in projection.schema.columns
            }
            if "_recipe" in row:
                values["_recipe"] = row["_recipe"]
            if projection.replay and row["_replay_raw_id"] is not None:
                for col in projection.schema.columns:
                    value = values[col.name]
                    if col.type in _JSON and isinstance(value, ByteSource):
                        values[col.name] = JsonText(await _read_field(value))
                values.update(
                    _replay_key=row["_replay_key"],
                    _replay_data_type=row["_replay_data_type"],
                    _replay_payload=await _replay_payload(read, row),
                )
            yield values


async def _residual_location(read: _SnapshotRead, options: ExportOptions) -> dict[str, int] | None:
    if not options.omit_gps_files_and_tracks:
        return None
    counts = {}
    for projection in read.projections:
        name = projection.schema.name
        if name not in PAYLOAD_FIELDS:
            continue
        count = 0
        async with aclosing(_rows(read, projection)) as rows:
            async for row in rows:
                for field in PAYLOAD_FIELDS[name]:
                    if await has_position(row[field]):
                        count += 1
                        break
        if count:
            counts[name] = count
    return counts


def _referenced_owners(read: _SnapshotRead):
    selects = []
    for projection in read.projections:
        if any(key.target_table == "installed_plugins" for key in projection.schema.foreign_keys):
            selects.append(
                projection.statement.with_only_columns(
                    projection.statement.selected_columns["plugin_id"], maintain_column_froms=True
                )
            )
    return union(*selects).subquery()


def _owner_query(owners: Subquery):
    release = PluginVersion.__table__.c
    return select(
        owners.c.plugin_id, release.version, release.archive_sha256, release.manifest_sha256
    ).outerjoin_from(owners, PluginVersion.__table__, release.plugin_id == owners.c.plugin_id)


def _safe_owner_token(value: str) -> bool:
    return value not in (".", "..") and re.fullmatch(r"[a-zA-Z0-9._-]+", value) is not None


def _safe_digest(value: str) -> bool:
    return re.fullmatch(r"[a-f0-9]{64}", value) is not None


async def _plugin_owners(read: _SnapshotRead, owners: Subquery, *, replay: bool = False):
    statement = _owner_query(owners).order_by(owners.c.plugin_id, PluginVersion.__table__.c.version)
    async with _cursor(read.session, statement) as rows:
        async for row in rows:
            if replay and (
                not _safe_owner_token(row["plugin_id"])
                or (
                    row["version"] is not None
                    and (
                        SEMVER.fullmatch(row["version"]) is None
                        or not _safe_digest(row["archive_sha256"])
                        or not _safe_digest(row["manifest_sha256"])
                    )
                )
            ):
                raise rebuild_contract.RebuildContractError(
                    "plugin_owner_metadata / Eklenti sahipliği bilgisi"
                )
            yield encode_row(
                _OWNER_FIELDS, {field.name: row[field.name] for field in _OWNER_FIELDS}
            )


async def _plugin_revisions(
    read: _SnapshotRead, owners: Subquery, *, replay: bool = False
) -> list[dict[str, str]]:
    revision = PluginAppliedRevision.__table__.c
    statement = (
        select(revision.plugin_id, revision.revision, revision.sha256)
        .join_from(
            PluginAppliedRevision.__table__, owners, revision.plugin_id == owners.c.plugin_id
        )
        .order_by(revision.plugin_id, revision.revision)
    )
    # Manifest space is bounded even when a database holds many applied revisions.
    result, size = [], 0
    async with _cursor(read.session, statement) as rows:
        async for row in rows:
            entry = dict(row)
            if replay and (
                not _safe_owner_token(entry["plugin_id"])
                or not _safe_owner_token(entry["revision"])
                or not _safe_digest(entry["sha256"])
            ):
                raise rebuild_contract.RebuildContractError(
                    "plugin_revision_metadata / Eklenti revizyon bilgisi"
                )
            size += len(json.dumps(entry).encode()) + 1
            if size > MANIFEST_BYTES:
                raise ValueError("Manifest too large / Bildirim dosyası çok büyük")
            result.append(entry)
    return result


async def _metadata(
    read: _SnapshotRead,
    options: ExportOptions,
    owners: Subquery,
    checks: PreparedChecks,
    residual: dict[str, int] | None = None,
    *,
    limitations: rebuild_contract.Limitations | None = None,
) -> ManifestMetadata:
    engine, version = read.adapter.archive_database_info(read.session)
    heads = await read.session.scalars(
        select(_ALEMBIC.c.version_num).order_by(_ALEMBIC.c.version_num)
    )
    return ManifestMetadata(
        read.snapshot["began_at"],
        read.snapshot,
        {
            "version": app_version(),
            "alembic_heads": list(heads),
            "plugin_revisions": await _plugin_revisions(
                read, owners, replay=checks.replay is not None
            ),
        },
        {"engine": engine, "server_version": version},
        checks.source_precedence,
        checks.provider_scope,
        checks.read_context,
        {
            "omit_gps_files_and_tracks": options.omit_gps_files_and_tracks,
            "derived": options.derived,
        },
        read.excluded,
        _NOT_HELD,
        residual,
        rebuild_contract.DISCLOSURES if checks.replay is not None else None,
        limitations,
    )


async def _prepare_checks(
    read: _SnapshotRead, options: ExportOptions, checks: Checks
) -> PreparedChecks:
    result = checks(read.session, read.snapshot)
    if isawaitable(result):
        return await result
    return PreparedChecks(
        result, options.source_precedence, options.provider_scope, options.read_context
    )


async def _slim_projections(read: _SnapshotRead) -> tuple[_Projection, ...]:
    projections = []
    for projection in read.projections:
        if projection.replay:
            table = Base.metadata.tables[projection.schema.name]
            statement = projection.statement.add_columns(
                rebuild_contract.recipe_rows(table).label("_recipe")
            )
            projection = replace(projection, statement=statement)
        projections.append(projection)
    for name in sorted(rebuild_contract.RETAINABLE_DERIVED):
        if name in WHOLE_LOCATION_TABLES and name in read.omitted:
            continue
        projection = _projection(read.session, name, ExportOptions())
        if projection is None:
            raise SnapshotExportError("Missing derived schema / Türetilmiş tablo şeması eksik")
        if name in read.omitted:
            projection = replace(
                projection, statement=projection.statement.where(~read.omitted[name])
            )
        if await read.session.scalar(
            projection.statement.with_only_columns(literal(1), maintain_column_froms=True).limit(1)
        ):
            projections.append(projection)
    return tuple(projections)


async def _table_rows(
    read: _SnapshotRead, projection: _Projection, retention: ReplayRetention | None
):
    name = projection.schema.name
    async with aclosing(_rows(read, projection)) as rows:
        async for row in rows:
            if retention is not None:
                if projection.schema.category == catalog.TableClass.DERIVED:
                    if not await retention.keep_derived(name, row):
                        continue
                elif row.pop("_recipe", False):
                    if not await retention.keep_normalized(name, row):
                        continue
                    # A recipe-backed row is retained in full after a failed round trip.
                    row = {key: row[key] for key in catalog.row_columns(name)}
            yield row


async def _coverage_hours(session: AsyncSession):
    buckets = union(
        select(CoverageHour.data_type, CoverageHour.bucket),
        select(CoverageDirty.data_type, CoverageDirty.bucket),
    ).subquery()
    async with _cursor(
        session, select(buckets).order_by(buckets.c.data_type, buckets.c.bucket)
    ) as rows:
        async for row in rows:
            yield {"data_type": row["data_type"], "bucket": as_utc(row["bucket"])}


async def _rebuild_keys(read: _SnapshotRead, proofs: rebuild_contract.RebuildProofs):
    for name, spec in sorted(catalog.TABLE_CATALOG.items()):
        if spec.category != catalog.TableClass.DERIVED or (
            name in WHOLE_LOCATION_TABLES and name in read.omitted
        ):
            continue
        projection = _projection(read.session, name, ExportOptions())
        if projection is None:
            raise SnapshotExportError("Missing derived schema / Türetilmiş tablo şeması eksik")
        table = Base.metadata.tables[name]
        statement = projection.statement.order_by(*rebuild_contract.key_names(table))
        if name in read.omitted:
            statement = statement.where(~read.omitted[name])
        source = (
            _coverage_hours(read.session)
            if name == "coverage_hours"
            else _rows(read, replace(projection, statement=statement))
        )
        async with aclosing(proofs.keys(table, source)) as rows:
            async for row in rows:
                yield row


async def derived_proofs(
    session: AsyncSession,
    options: ExportOptions,
    adapters: rebuild_contract.ReplayAdapters,
    *,
    observe: rebuild_contract.KeyObserver | None = None,
) -> AsyncGenerator[tuple[str, EncodedRow], None]:
    """Recompute the rebuild-key and semantic-digest members over this database exactly as an
    export with ``options`` would, inside one repeatable-read snapshot.

    Used on a restored candidate to compare its rebuilt state with the package's proofs;
    ``observe`` sees each summed key's semantic hash (see ``RebuildProofs``).
    """
    async with _snapshot_read(session, options) as read:
        proofs = rebuild_contract.RebuildProofs(read.session, adapters, {}, observe=observe)
        async with aclosing(_rebuild_keys(read, proofs)) as rows:
            async for row in rows:
                yield rebuild_contract.REBUILD_KEYS, row
        async for row in proofs.digests():
            yield rebuild_contract.DERIVED_DIGESTS, row


def _replay_members(
    read: _SnapshotRead,
    adapters: rebuild_contract.ReplayAdapters,
    residual: dict[str, int] | None,
    limitations: rebuild_contract.Limitations,
):
    proofs = rebuild_contract.RebuildProofs(read.session, adapters, limitations)
    return (
        Auxiliary(
            rebuild_contract.PLUGIN_INPUTS,
            rebuild_contract.plugin_inputs(
                read.session, read.omitted, adapters, residual, limitations=limitations
            ),
        ),
        Auxiliary(
            rebuild_contract.SAMPLE_RECIPE,
            rebuild_contract.sample_recipes(
                read.session, read.omitted, adapters, limitations=limitations
            ),
        ),
        Auxiliary(rebuild_contract.REBUILD_KEYS, _rebuild_keys(read, proofs)),
        Auxiliary(rebuild_contract.DERIVED_DIGESTS, proofs.digests()),
    )


@asynccontextmanager
async def _package_source(session: AsyncSession, options: ExportOptions, checks: Checks):
    async with _snapshot_read(session, options) as read:
        owners = _referenced_owners(read)
        prepared = await _prepare_checks(read, options, checks)
        async with aclosing(prepared.rows):
            projections, replay = read.projections, ()
            retention = None
            limitations: rebuild_contract.Limitations = {}
            residual = await _residual_location(read, options)
            if prepared.replay is not None:
                rebuild_contract.validate_read_context(
                    prepared.read_context, read.snapshot["began_at"]
                )
                await rebuild_contract.validate_legacy(session, read.omitted)
                if not options.derived:
                    projections = await _slim_projections(read)
                    retention = ReplayRetention(session, read.omitted, prepared.replay)
                replay = _replay_members(read, prepared.replay, residual, limitations)
            yield Package(
                await _metadata(read, options, owners, prepared, residual, limitations=limitations),
                tuple(
                    TableStream(
                        item.schema,
                        partial(_table_rows, read, item, retention),
                        retained=retention is not None
                        and item.schema.category == catalog.TableClass.DERIVED,
                    )
                    for item in projections
                ),
                prepared.rows,
                (
                    Auxiliary(
                        "schema/plugin-owners.jsonl",
                        _plugin_owners(read, owners, replay=prepared.replay is not None),
                    ),
                    Auxiliary(QUARANTINE_MEMBER, normalized_quarantine(session, read.omitted)),
                    *replay,
                ),
            )


async def export_snapshot(
    session: AsyncSession, sink: BinaryIO, options: ExportOptions, checks: Checks
) -> str:
    """The check callback reads this session and its frozen clock for the life of the stream."""
    bind = session.get_bind()
    engine = bind.engine if isinstance(bind, Connection) else bind
    secrets = ExportSecrets.from_settings(
        get_settings(), options.secrets.values, bound_password=engine.url.password
    )
    try:
        return await write_scoped_package(
            sink, _package_source(session, options, checks), secrets=secrets
        )
    except SQLAlchemyError:
        raise SnapshotExportError(
            "Export snapshot failed / Dışa aktarma anlık görüntüsü alınamadı"
        ) from None


def _row_overhead(schema: TableSchema) -> int:
    # Keys, syntax, fixed-width scalars and the largest body-reference layout
    # for a SQL field (up to 1 GiB, starting at an arbitrary segment offset).
    return 32 + sum(
        len(col.name) * 2 + (1300 if col.type == "bytes" else 128) for col in schema.columns
    )


def _payload_estimate(schema: TableSchema, lengths: Mapping[str, Any]) -> Any:
    # JSON lexical bytes can shrink. Text escaping can expand a byte to six.
    return sum(
        lengths[col.name] * (6 if col.type == "text" else 1)
        for col in schema.columns
        if col.name in lengths
    )


async def _estimate(
    read: _SnapshotRead, projection: _Projection, retention: ReplayRetention | None = None
) -> tuple[int, int, int]:
    overhead = _row_overhead(projection.schema)
    if (
        projection.replay
        or retention is not None
        and projection.schema.category == catalog.TableClass.DERIVED
    ):
        count = size = 0
        async with aclosing(_table_rows(read, projection, retention)) as rows:
            async for row in rows:
                values = catalog.project_row(
                    projection.schema.name,
                    row,
                    include_derived=not projection.replay,
                    decode_json=decode_json_text,
                )
                if values is not None:
                    count += 1
                    size += overhead + sum(_value_bytes(value) for value in values.values())
        return count, size, 0
    lengths = {
        name: func.coalesce(cast(length, BigInteger), 0)
        for name, length in _lengths(read, projection).items()
    }
    payload = _payload_estimate(projection.schema, lengths)
    google = (
        lengths["body"] + lengths["request_body"]
        if projection.schema.name == "raw_api_responses"
        else 0
    )
    statement = projection.statement.with_only_columns(
        func.count(),
        func.coalesce(func.sum(payload + overhead), 0),
        cast(func.coalesce(func.sum(google), 0), BigInteger),
        maintain_column_froms=True,
    )
    count, output, body_bytes = (
        await read.session.execute(statement, execution_options={"compiled_cache": None})
    ).one()
    return int(count), int(output), int(body_bytes)


def _value_bytes(value: object) -> int:
    if isinstance(value, str):
        return 6 * len(value.encode())
    if isinstance(value, ByteSource):
        return 6 * value.size
    if isinstance(value, JsonText):
        return len(value.data)
    return 0


async def _rows_bytes(rows: AsyncGenerator[EncodedRow, None]) -> int:
    size = 0
    async with aclosing(rows):
        async for row in rows:
            size += await row.size_with_lf()
    return size


async def plan_export(
    session: AsyncSession, options: ExportOptions, checks: Checks | None = None
) -> ExportPlan:
    """Estimate the snapshot payload. An unspecified checks stream has no disk bound."""
    async with _snapshot_read(session, options) as read:
        prepared = await _prepare_checks(read, options, checks) if checks is not None else None
        tables = []
        google_body_bytes = 0
        projections, retention = read.projections, None
        limitations: rebuild_contract.Limitations = {}
        if prepared is not None and prepared.replay is not None:
            await rebuild_contract.validate_legacy(session, read.omitted)
            if not options.derived:
                projections = await _slim_projections(read)
                retention = ReplayRetention(session, read.omitted, prepared.replay)
        for projection in projections:
            name = projection.schema.name
            count, output, google = await _estimate(read, projection, retention)
            relation = await read.adapter.archive_relation_size(session, name)
            tables.append(TableEstimate(name, projection.schema.category, count, relation, output))
            google_body_bytes += google
        owners = _owner_query(_referenced_owners(read)).subquery()
        owner_count = await session.scalar(select(func.count()).select_from(owners))
        output = sum(item.estimated_output_bytes for item in tables) + (owner_count or 0) * 4096
        # Room for incompressible DEFLATE, ZIP64 structure, schema and the capped manifest.
        upper = None
        residual = await _residual_location(read, options)
        if prepared is not None:
            output += await _rows_bytes(prepared.rows)
            output += await _rows_bytes(normalized_quarantine(session, read.omitted))
            if prepared.replay is not None:
                rebuild_contract.validate_read_context(
                    prepared.read_context, read.snapshot["began_at"]
                )
                for member in _replay_members(read, prepared.replay, residual, limitations):
                    output += await _rows_bytes(member.rows)
            upper = 2 * output + 32 * 1024**2
        counts = {table.name: table.rows for table in tables}
        return ExportPlan(
            tuple(tables),
            google_body_bytes,
            upper,
            resolve_exclusions(read.excluded, counts),
            residual_location=residual,
            recovery_limit=None
            if options.derived or (prepared and prepared.replay)
            else DERIVED_LIMIT,
            replay_limitations=tuple(
                rebuild_contract.limitation_entry(table, reason, count)
                for (table, reason), count in sorted(limitations.items())
            ),
        )
