"""Portable logical keys, semantic proofs and data-only recipe members.

healthos-derived/2 hashes rows by logical key and method, using semantic JSON v1
for nested values (sorted object members, exact decoded strings, normalized
decimal numbers, ordered arrays). The table digest sums keyed SHA-256 values
modulo 2**256. Cache readiness is metadata; a recorded reader error is a value.
"""

from collections.abc import AsyncGenerator, Callable, Coroutine, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import date, datetime
from hashlib import sha256
from typing import Any, Literal, TypedDict

from sqlalchemy import JSON, ColumnElement, Table, Text, and_, cast, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.fit import FIT_FILE
from app.core.plugin_types import ArchivedRecord
from app.core.providers import DEMO
from app.db.base import Base
from app.models.garmin_files import GarminActivityFile
from app.models.plugin_archive import PluginLegacyArchive, PluginRecord
from app.models.plugin_projection import PluginProjectionOutput
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData

from ..provider_verification import legacy_evidence_holds
from .catalog import SOLE_MEASUREMENTS, TABLE_CATALOG
from .encode import (
    DIGEST_MODULUS,
    ByteSource,
    ColumnSchema,
    EncodedRow,
    JsonText,
    compact_json,
    encode_row,
    table_schema,
    utc_timestamp,
)
from .locations import has_position
from .options import legacy_key_matches
from .semantic_json import json_digest, value_digest

PLUGIN_INPUTS = "checks/plugin-projection-inputs.jsonl"
SAMPLE_RECIPE = "checks/sample-recipe.jsonl"
REBUILD_KEYS = "checks/rebuild-keys.jsonl"
DERIVED_DIGESTS = "checks/derived-digests.jsonl"
COMPARISON = "healthos-derived/2"

DISCLOSURES = {
    PLUGIN_INPUTS: "Recorded plugin projection values / Kaydedilmiş eklenti izdüşüm değerleri",
    SAMPLE_RECIPE: "Sample keys and date bounds / Örnek veri anahtarları ve tarih sınırları",
    REBUILD_KEYS: "Logical keys and cache readiness / Mantıksal anahtarlar ve önbellek durumu",
    DERIVED_DIGESTS: "Semantic digests and key counts / Anlamsal özetler ve anahtar sayıları",
}

_NORMALIZED = {
    name for name, spec in TABLE_CATALOG.items() if spec.column_policy == SOLE_MEASUREMENTS
}
_GENERATED = frozenset({"id", "created_at", "updated_at"})
_CACHE = {
    "derived_days": frozenset({"revision", "built_revision", "build_count", "computed_at"}),
    "google_heart_hours": frozenset({"revision", "built_revision"}),
    "google_step_hours": frozenset({"revision", "built_revision"}),
    "coverage_hours": frozenset(),
}
RETAINABLE_DERIVED = frozenset(
    {
        "derived_days",
        "google_heart_hours",
        "google_step_hours",
        "plugin_projection_outputs",
        "garmin_tracks",
    }
)
# Each mapping must resolve to an included table by its declared PK and evidence digest.
_LEGACY = {
    ("record", "raw_health_data"): "payload_hash",
    ("record", "raw_health_data_versions"): "payload_hash",
    ("record", "garmin_raw_records"): "body_sha256",
    ("record", "apple_raw_records"): "body_sha256",
    ("payload", "garmin_activity_files"): "sha256",
}

type Row = Mapping[str, Any]
type Omissions = Mapping[str, ColumnElement[bool]]
type Readiness = Literal["recorded", "ready", "stale", "error", "retained"]
type Limitations = dict[tuple[str, str], int]


class ReadContext(TypedDict):
    timezone: str
    as_of: str
    apple_selected: bool
    include_source_deleted: bool
    reader_ids: list[str]
    methods: dict[str, str]
    scope_version: str


@dataclass(frozen=True, slots=True)
class CacheProof:
    method: str
    readiness: Readiness
    values: Row
    limitation: str | None = None
    physical: Row | None = None


@dataclass(frozen=True, slots=True)
class ReplayAdapters:
    projection: Callable[[Row, Row, ArchivedRecord], dict[str, object]]
    sample: Callable[[str, Row], dict[str, object]]
    cache: Callable[[AsyncSession, str, Row], Coroutine[Any, Any, CacheProof]]
    cache_limitation: Callable[[AsyncSession, str, Row], Coroutine[Any, Any, str | None]] | None = (
        field(default=None, kw_only=True)
    )


class RebuildContractError(ValueError):
    """Fixed adapter failure without personal record data."""


class ReplayInputUnavailable(ValueError):
    """Fixed reason code for a stored row whose replay input cannot be represented."""


def limitation_entry(table: str, reason: str, count: int) -> dict[str, object]:
    return {
        "table": table,
        "rows": count,
        "reason": reason,
        "description": (
            f"replay input unavailable: {count} rows of {table}, reason {reason} / "
            f"yeniden oynatma girdisi yok: {table} tablosunda {count} satır, neden {reason}"
        ),
    }


def document_row(values: Row) -> EncodedRow:
    return encode_row(
        tuple(ColumnSchema(name, "json", False) for name in values),
        {name: JsonText(compact_json(value)) for name, value in values.items()},
    )


def validate_read_context(context: Mapping[str, object], began_at: str) -> None:
    strings = ("timezone", "as_of", "scope_version")
    readers, methods = context.get("reader_ids"), context.get("methods")
    if (
        any(not isinstance(context.get(name), str) for name in strings)
        or type(context.get("apple_selected")) is not bool
        or type(context.get("include_source_deleted")) is not bool
        or not isinstance(readers, list)
        or not all(isinstance(item, str) for item in readers)
        or (("apple" in readers) != context["apple_selected"])
        or not isinstance(methods, dict)
        or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in methods.items()
        )
    ):
        raise RebuildContractError("read_context_shape / Okuma bağlamı biçimi")
    if datetime.fromisoformat(str(context["as_of"])) != datetime.fromisoformat(began_at):
        raise RebuildContractError("read_context_clock / Okuma bağlamı saati")


def key_names(table: Table) -> tuple[str, ...]:
    if table.name in _NORMALIZED:
        base = ("provider", "google_data_point_id")
        return (*base, "data_type") if table.name == "scalar_metrics" else base
    return tuple(table.primary_key.columns.keys())


def recipe_rows(table: Table) -> ColumnElement[bool]:
    ledger = PluginProjectionOutput.__table__
    return or_(
        table.c.provider == DEMO,
        select(1)
        .where(
            ledger.c.kind == table.name,
            ledger.c.normalized_key == table.c.google_data_point_id,
            ledger.c.row_id == table.c.id,
        )
        .correlate(table)
        .exists(),
    )


def _legacy_evidence(mapping: Table, name: str, digest: str, omitted: Omissions):
    parent = Base.metadata.tables[name]
    matches = [
        legacy_key_matches(parent, mapping),
        ~omitted[name] if name in omitted else true(),
    ]
    content = parent.c[digest] == mapping.c.content_hash
    if name == "raw_health_data":
        versions = Base.metadata.tables[RawHealthDataVersion.__tablename__]
        historical = (
            select(1)
            .where(
                versions.c.raw_id == parent.c.id,
                versions.c.payload_hash == mapping.c.content_hash,
                ~omitted[versions.name] if versions.name in omitted else true(),
            )
            .correlate(parent, mapping)
            .exists()
        )
        content = or_(content, historical)
    return select(1).where(*matches, content).correlate(mapping).exists()


async def validate_legacy(session: AsyncSession, omitted: Omissions) -> None:
    mapping = Base.metadata.tables[PluginLegacyArchive.__tablename__]
    known = [
        (mapping.c.evidence_type == role)
        & (mapping.c.legacy_table == name)
        & _legacy_evidence(mapping, name, digest, omitted)
        for (role, name), digest in _LEGACY.items()
    ]
    retained = ~omitted[mapping.name] if mapping.name in omitted else true()
    versions = RawHealthDataVersion.__tablename__
    if await session.scalar(
        select(1).where(retained, ~or_(*known)).select_from(mapping).limit(1)
    ) or not await legacy_evidence_holds(
        session, retained, included_version=~omitted[versions] if versions in omitted else None
    ):
        # Registered relation and key first, then the bytes themselves: an included body must
        # produce the mapped digest (two equal stored hash columns are not that evidence).
        raise RebuildContractError(
            "plugin_legacy_evidence: restore the verified legacy archive evidence and its "
            "host adapter before export / Dışa aktarmadan önce doğrulanmış geçmiş arşiv "
            "kanıtını ve sunucu bağdaştırıcısını geri yükleyin"
        )


async def _legacy_receipt(
    session: AsyncSession, ledger: Row, target: Row, omitted: Omissions
) -> ArchivedRecord:
    mapping = Base.metadata.tables[PluginLegacyArchive.__tablename__]
    c = mapping.c
    digest = await session.scalar(
        select(c.content_hash).where(
            c.canonical_record_id == ledger["record_id"],
            c.plugin_id == ledger["plugin_id"],
            c.evidence_type == "record",
            c.channel == ledger["channel"],
            c.kind == ledger["raw_kind"],
            c.source_key == ledger["source_key"],
            ~omitted[mapping.name] if mapping.name in omitted else true(),
        )
    )
    if digest is None:
        raise RebuildContractError("plugin_legacy_projection / Eklenti geçmiş arşiv izdüşümü")
    # The validated mapping supplies receipt identity. The projection preserves the
    # already resolved display label and timezone, including when its parent was corrected.
    return {
        "record_id": ledger["record_id"],
        "channel": ledger["channel"],
        "kind": ledger["raw_kind"],
        "key": ledger["source_key"],
        "content_hash": digest,
        "source_name": target["device"],
        "device": {},
        "source_timezone": target["source_timezone"],
        "provider": ledger["provider"],
        "source": ledger["source_code"],
        "body": None,
    }


async def archived_receipt(
    session: AsyncSession, ledger: Row, target: Row, omitted: Omissions
) -> ArchivedRecord:
    """The archived receipt an output's ledger names, read without a lock: the native version
    with that ID and identity, or the legacy mapping with that canonical ID (whose labels come
    from ``target``, the projected row). Never today's winner. Export and part J's replay both
    bind through this one lookup."""
    if ledger["record_id"].startswith("legacy:"):
        return await _legacy_receipt(session, ledger, target, omitted)
    raw = PluginRecord.__table__.c
    row = (
        (
            await session.execute(
                select(
                    raw.id,
                    raw.channel,
                    raw.kind,
                    raw.source_key,
                    raw.content_hash,
                    raw.source_name,
                    raw.device,
                    raw.source_timezone,
                ).where(
                    raw.id == ledger["record_id"],
                    raw.plugin_id == ledger["plugin_id"],
                    raw.channel == ledger["channel"],
                    raw.kind == ledger["raw_kind"],
                    raw.source_key == ledger["source_key"],
                    ~omitted["plugin_records"] if "plugin_records" in omitted else true(),
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise RebuildContractError("plugin_projection_receipt / Eklenti izdüşüm makbuzu")
    return {
        "record_id": row["id"],
        "channel": row["channel"],
        "kind": row["kind"],
        "key": row["source_key"],
        "content_hash": row["content_hash"],
        "source_name": row["source_name"],
        "device": row["device"],
        "source_timezone": row["source_timezone"],
        "provider": ledger["provider"],
        "source": ledger["source_code"],
        "body": None,
    }


async def _target(session: AsyncSession, ledger: Row, omitted: Omissions) -> Row:
    kind = ledger["kind"]
    if kind not in _NORMALIZED:
        raise RebuildContractError("plugin_projection_table / Eklenti izdüşüm tablosu")
    table = Base.metadata.tables[kind]
    row = (
        (
            await session.execute(
                select(table).where(
                    table.c.id == ledger["row_id"],
                    table.c.google_data_point_id == ledger["normalized_key"],
                    table.c.provider == ledger["provider"],
                    ~omitted[kind] if kind in omitted else true(),
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise RebuildContractError("plugin_projection_target / Eklenti izdüşüm hedefi")
    return dict(row)


async def plugin_inputs(
    session: AsyncSession,
    omitted: Omissions,
    adapters: ReplayAdapters,
    residual: dict[str, int] | None = None,
    *,
    limitations: Limitations | None = None,
) -> AsyncGenerator[EncodedRow, None]:
    table = Base.metadata.tables[PluginProjectionOutput.__tablename__]
    statement = select(table).order_by(*table.primary_key.columns)
    if table.name in omitted:
        statement = statement.where(~omitted[table.name])
    rows = await session.stream(statement.execution_options(yield_per=1))
    try:
        async for record in rows.mappings():
            ledger = dict(record)
            try:
                values = await projection_recipe(session, ledger, omitted, adapters)
            except ReplayInputUnavailable as exc:
                if residual is not None and await _retained_plugin_has_position(
                    session, table, ledger
                ):
                    raise RebuildContractError(
                        "plugin_retained_location: A retained plugin output contains recognized "
                        "position fields and has no replay input / Saklanan bir eklenti çıktısı "
                        "tanınan konum alanları içeriyor ve yeniden oynatma girdisi yok"
                    ) from None
                count_limitation(limitations, table.name, str(exc))
                count_limitation(limitations, ledger["kind"], str(exc))
                continue
            if residual is not None and await has_position(
                JsonText(compact_json(values["values"]))
            ):
                residual[PLUGIN_INPUTS] = residual.get(PLUGIN_INPUTS, 0) + 1
            yield document_row(values)
    finally:
        await rows.close()


async def _stored_json_text(
    session: AsyncSession, table: Table, where: ColumnElement[bool]
) -> Mapping[str, str | None]:
    fields = [
        cast(column, Text).label(column.name) for column in table.c if isinstance(column.type, JSON)
    ]
    if not fields:
        return {}
    row = (await session.execute(select(*fields).where(where))).mappings().one()
    return {field.name: row[field.name] for field in fields}


async def _retained_plugin_has_position(session: AsyncSession, output: Table, ledger: Row) -> bool:
    target = Base.metadata.tables[ledger["kind"]]
    identity = and_(
        output.c.kind == ledger["kind"], output.c.normalized_key == ledger["normalized_key"]
    )
    for table, where in ((target, target.c.id == ledger["row_id"]), (output, identity)):
        texts = await _stored_json_text(session, table, where)
        for text in texts.values():
            if text is not None and await has_position(JsonText(text.encode())):
                return True
    return False


async def _decoded_exactly(
    session: AsyncSession, table: Table, where: ColumnElement[bool], values: Row
) -> bool:
    """Whether every JSON column of ``values`` (one row of ``table`` as the SDK decoded it)
    holds exactly the stored JSON: the semantic digest of the stored text, decimal tokens
    parsed exactly, equals the decoded value's. A float decoder rounds a stored decimal past
    double precision; a recipe made from the rounded value would replay something else."""
    texts = await _stored_json_text(session, table, where)
    for name, text in texts.items():
        value = values[name]
        if text is None:
            if value is not None:
                return False
            continue
        try:
            if await json_digest(JsonText(text.encode())) != value_digest(value).hex():
                return False
        except (KeyError, TypeError, ValueError):
            return False
    return True


async def projection_recipe(
    session: AsyncSession, ledger: Row, omitted: Omissions, adapters: ReplayAdapters
) -> dict[str, object]:
    """A recorded output's recipe, or ``ReplayInputUnavailable``. Recipe emission and both
    retention decisions (the measurement and its ledger row) come through here, so they
    agree; a stored JSON value the SDK cannot decode exactly is ``plugin_projection_roundtrip``.
    """
    row = await _target(session, ledger, omitted)
    receipt = await archived_receipt(session, ledger, row, omitted)
    recipe = adapters.projection(ledger, row, receipt)
    target = Base.metadata.tables[ledger["kind"]]
    output = Base.metadata.tables[PluginProjectionOutput.__tablename__]
    if not (
        await _decoded_exactly(session, target, target.c.id == row["id"], row)
        and await _decoded_exactly(
            session,
            output,
            and_(
                output.c.kind == ledger["kind"],
                output.c.normalized_key == ledger["normalized_key"],
            ),
            ledger,
        )
    ):
        raise ReplayInputUnavailable("plugin_projection_roundtrip")
    return recipe


async def sample_input(
    session: AsyncSession, name: str, row: Row, adapters: ReplayAdapters
) -> dict[str, object]:
    """A sample row's recipe, or ``ReplayInputUnavailable``: used for recipe emission and for
    the retention decision alike (``sample_roundtrip`` for a JSON value not decoded exactly)."""
    recipe = adapters.sample(name, row)
    table = Base.metadata.tables[name]
    if not await _decoded_exactly(session, table, table.c.id == row["id"], row):
        raise ReplayInputUnavailable("sample_roundtrip")
    return recipe


def count_limitation(limitations: Limitations | None, table: str, reason: str) -> None:
    if limitations is not None:
        key = (table, reason)
        limitations[key] = limitations.get(key, 0) + 1


async def sample_recipes(
    session: AsyncSession,
    omitted: Omissions,
    adapters: ReplayAdapters,
    *,
    limitations: Limitations | None = None,
) -> AsyncGenerator[EncodedRow, None]:
    for name in sorted(_NORMALIZED):
        table = Base.metadata.tables[name]
        statement = select(table).where(table.c.provider == DEMO).order_by(*key_names(table))
        if name in omitted:
            statement = statement.where(~omitted[name])
        rows = await session.stream(statement.execution_options(yield_per=1))
        try:
            async for row in rows.mappings():
                try:
                    values = await sample_input(session, name, dict(row), adapters)
                except ReplayInputUnavailable as exc:
                    count_limitation(limitations, name, str(exc))
                    continue
                yield document_row(values)
        finally:
            await rows.close()


async def _field_digest(source: ByteSource) -> JsonText:
    digest = sha256()
    async for chunk in source.chunks():
        digest.update(chunk)
    return JsonText(compact_json({"$bytes": {"size": source.size, "sha256": digest.hexdigest()}}))


async def semantic_row(session: AsyncSession, table: Table, values: Row) -> EncodedRow:
    """Compare stored fields, including normalized IDs used as sample evidence."""
    skipped = _GENERATED if table.name in _NORMALIZED else _CACHE.get(table.name, frozenset())
    if table.name in _NORMALIZED and values["provider"] == DEMO:
        skipped -= {"id"}
    schema = table_schema(table, TABLE_CATALOG[table.name].category, session.get_bind().dialect)
    columns, fields = [], {}
    for column in schema.columns:
        name = column.name
        if name in skipped or name == "row_id" and table.name == "plugin_projection_outputs":
            continue
        value = values[name]
        if column.type == "bytes":
            column = ColumnSchema(name, "json", False)
            value = await _field_digest(value)
        elif column.type in {"decimal", "float"} and value == 0:
            value = abs(value)
        elif column.type in {"json", "jsonb"} and value is not None:
            value = JsonText(compact_json({"sha256": await json_digest(value)}))
        columns.append(column)
        fields[name] = value
    if table.name == "plugin_projection_outputs":
        target = await _target(session, values, {})
        columns.append(ColumnSchema("logical_row", "json", False))
        fields["logical_row"] = JsonText(
            compact_json(logical_key(Base.metadata.tables[values["kind"]], target))
        )
    return encode_row(tuple(columns), fields)


def logical_key(table: Table, row: Row) -> dict[str, object]:
    names = ("data_type", "bucket") if table.name == "coverage_hours" else key_names(table)
    return {
        name: utc_timestamp(value)
        if isinstance(value := row[name], datetime)
        else value.isoformat()
        if isinstance(value, date)
        else value
        for name in names
    }


async def _track_method(session: AsyncSession, name: str, values: Row) -> str:
    digest = values["source_sha256"]
    manual = (
        select(1)
        .where(
            RawHealthData.data_type == FIT_FILE.name,
            RawHealthData.raw_json[FIT_FILE.json_key]["sha256"].as_string() == digest,
        )
        .exists()
    )
    download = select(1).where(GarminActivityFile.sha256 == digest).exists()
    if not await session.scalar(
        select(manual if name == "garmin_track_sessions" else or_(manual, download))
    ):
        raise RebuildContractError("garmin_track_evidence / Garmin rota kanıtı")
    return (
        "garmin-fit-track/1"
        if name != "garmin_tracks"
        else (f"garmin-fit-track/{values['method_version']}")
    )


type KeyObserver = Callable[[str, Row, CacheProof, int], None]


@dataclass(slots=True)
class RebuildProofs:
    session: AsyncSession
    adapters: ReplayAdapters
    limitations: Limitations | None = None
    totals: dict[str, tuple[int, int]] = field(default_factory=dict, init=False)
    # Sees (table, key, proof, semantic hash) of every key the digest sums; never exported.
    observe: KeyObserver | None = field(default=None, kw_only=True)

    async def keys(self, table: Table, rows: AsyncGenerator[Row, None]):
        count = digest = 0
        async with aclosing(rows):
            async for row in rows:
                key = logical_key(table, row)
                proof = await self._proof(table, row)
                key_data = {
                    "table": table.name,
                    "key": key,
                    "method": proof.method,
                    "source_readiness": proof.readiness,
                }
                if proof.limitation:
                    count_limitation(self.limitations, table.name, proof.limitation)
                    key_data["replay_input_unavailable"] = proof.limitation
                if proof.physical is not None:
                    key_data["physical"] = proof.physical
                if table.name == "coverage_hours" and not proof.values["source_count"]:
                    if proof.physical and proof.physical["source_count"]:
                        yield document_row(key_data)
                    continue
                hashed = _hash_row(key, proof)
                if self.observe is not None:
                    self.observe(table.name, key, proof, hashed)
                digest = (digest + hashed) % DIGEST_MODULUS
                count += 1
                yield document_row(key_data)
        self.totals[table.name] = (count, digest)

    async def proof_hash(self, table: Table, row: Row) -> int:
        """The summed hash this row would add to ``table``'s semantic digest."""
        return _hash_row(logical_key(table, row), await self._proof(table, row))

    async def _proof(self, table: Table, row: Row):
        if table.name in _CACHE:
            return await self.adapters.cache(self.session, table.name, row)
        method = "normalized/1"
        if table.name.startswith("garmin_track"):
            method = await _track_method(self.session, table.name, row)
        elif table.name == "plugin_projection_outputs":
            method = "plugin-projection/1"
        elif table.name == "coverage_sources":
            method = "google-coverage/1"
        reason = (
            "garmin_track_method"
            if table.name == "garmin_tracks" and row["method_version"] != 1
            else None
        )
        return CacheProof(
            method,
            "retained" if reason else "recorded",
            {"row_sha256": await _encoded_hash(await semantic_row(self.session, table, row))},
            reason,
        )

    async def digests(self):
        for name, (count, digest) in sorted(self.totals.items()):
            yield document_row(
                {
                    "table": name,
                    "comparison_version": COMPARISON,
                    "eligible_key_count": count,
                    "semantic_digest": f"{digest:064x}",
                }
            )


async def row_proof_hash(
    session: AsyncSession, adapters: ReplayAdapters, table: str, row: Row
) -> int:
    """The hash one row adds to ``table``'s semantic digest, by the exporter's proof code."""
    return await RebuildProofs(session, adapters).proof_hash(Base.metadata.tables[table], row)


async def _encoded_hash(row: EncodedRow) -> str:
    digest = sha256()
    async for wire, logical in row.chunks():
        digest.update(wire if logical is None else logical)
    return digest.hexdigest()


def key_proof_hash(key: Row, proof: CacheProof) -> int:
    """The summed hash of one key under ``proof`` (readiness is not part of it)."""
    return _hash_row(key, proof)


def _hash_row(key: Row, proof: CacheProof) -> int:
    # Readiness is recorded separately. A stale source may rebuild to a ready target
    # while the effective fallback values are still identical.
    return int.from_bytes(
        value_digest({"key": key, "method": proof.method, "values": proof.values})
    )
