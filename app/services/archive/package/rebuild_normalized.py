"""Rebuild core normalized rows on a restored candidate and compare its semantic proofs (I).

After H2 has loaded the authoritative image, normalized rows are regenerated from the current
raw records by the ingestion path's own normalizer and normalized-only writer, keyed by the
archived resolved key. No derived row is copied from the package. The package's quarantine
decisions are applied to the regenerated rows by their full logical key before any projection
is built. The comparison reads the package's rebuild keys and semantic digests and the same
two members recomputed on the candidate by the exporter's proof path; it never compares a
subset selected here. Every failure carries a fixed code and, at most, a catalogue table name.
"""

import hashlib
import json
from array import array
from bisect import bisect_left
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from types import MappingProxyType
from typing import Any

from sqlalchemy import ColumnElement, Table, and_, event, func, or_, select, tuple_, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.fit import FIT_FILE, FIT_NORMALIZED
from app.core.providers import DEMO, PROVIDERS
from app.core.records import RecordType
from app.core.timeutil import as_utc
from app.db.base import Base
from app.db.dialect import database, dialect_insert
from app.google_health.data_types import supported_data_types
from app.models.coverage_projection import CoverageProjectionState, projected
from app.models.garmin_tracks import GarminTrackSession
from app.models.health import ExerciseSession
from app.models.heart_projection import HeartHour, HeartProjectionState
from app.models.plugin_projection import PluginProjectionOutput
from app.models.plugins import InstalledPlugin
from app.models.state import RawHealthData
from app.models.step_projection import StepHour, StepProjectionState

from ..normalization import normalize
from ..storage import write_normalized
from .catalog import SOLE_MEASUREMENTS, TABLE_CATALOG, TableClass
from .encode import DIGEST_MODULUS, EncodedRow
from .options import location_omissions
from .rebuild_contract import COMPARISON, DERIVED_DIGESTS, REBUILD_KEYS
from .semantic_json import value_digest

RAW_BATCH = 500


def known_raw_types(extra: Iterable[str] = ()) -> frozenset[str]:
    """Every raw type this release's ingestion stores in raw_health_data: the Google types it
    supports, with the installation's configured extras (``supported_data_types``, as
    discovery and the coverage reader resolve them), and the FIT types."""
    supported = supported_data_types(list(extra))
    return frozenset({*supported, *FIT_NORMALIZED, FIT_FILE.name})


# Without configured extras.
KNOWN_RAW_TYPES = known_raw_types()
QUARANTINE_BATCH = 500
LINE_LIMIT = 1024 * 1024
NORMALIZED = tuple(
    sorted(name for name, spec in TABLE_CATALOG.items() if spec.column_policy == SOLE_MEASUREMENTS)
)
_READINESS = frozenset({"recorded", "ready", "stale", "error", "retained"})
_MESSAGES = {
    "cache_content": (
        "A rebuilt cache does not hold what its records give / "
        "Yeniden kurulan önbellek kayıtlarının verdiğini tutmuyor"
    ),
    "cache_not_ready": "Rebuilt cache is not ready / Yeniden kurulan önbellek hazır değil",
    "comparison_version": "Unsupported comparison version / Desteklenmeyen karşılaştırma sürümü",
    "archive_changed": (
        "A restored archive table changed during the rebuild / "
        "Geri yüklenen bir arşiv tablosu yeniden kurma sırasında değişti"
    ),
    "derived_tables": "Derived tables differ / Türetilmiş tablolar farklı",
    "incomplete_cache": (
        "The rebuilt cache lacks an hour the restored raw records fill / "
        "Yeniden kurulan önbellekte geri yüklenen ham kayıtların doldurduğu bir saat eksik"
    ),
    "lock_lost": (
        "The target reservation was lost during the rebuild / "
        "Hedef ayırması yeniden kurma sırasında kaybedildi"
    ),
    "member_line": "Package proof line is invalid / Paket kanıt satırı geçersiz",
    "normalized_collision": (
        "Two archive records rebuild one normalized row / "
        "İki arşiv kaydı aynı normalleştirilmiş satırı üretiyor"
    ),
    "normalized_count": (
        "Rebuilt normalized row count differs from the rows written / "
        "Yeniden kurulan satır sayısı yazılan satırlardan farklı"
    ),
    "normalized_write": (
        "Writing rebuilt normalized rows failed / Yeniden kurulan satırlar yazılamadı"
    ),
    "not_empty": ("Candidate already holds derived rows / Aday zaten türetilmiş satırlar içeriyor"),
    "omitted_rows": (
        "The candidate holds rows the location omission would hide from the comparison / "
        "Aday, konum çıkarmasının karşılaştırmadan gizleyeceği satırlar içeriyor"
    ),
    "plugin_replay_required": (
        "Plugin and sample rows need their replay step / "
        "Eklenti ve örnek satırları yeniden oynatma adımını gerektiriyor"
    ),
    # Part J (plugin and sample replay). An unrecognized form is a compatibility refusal.
    "plugin_binding": (
        "A plugin projection input does not match its owner's host binding / "
        "Bir eklenti izdüşüm girdisi sahibinin sunucu bağıyla eşleşmiyor"
    ),
    "plugin_legacy_evidence": (
        "A legacy plugin mapping does not resolve to restored raw evidence / "
        "Bir eski eklenti eşlemesi geri yüklenen ham kanıta çözülmüyor"
    ),
    "plugin_owner": (
        "A recorded plugin output's owner is not a restored inert owner / "
        "Kaydedilmiş bir eklenti çıktısının sahibi geri yüklenmiş etkisiz bir sahip değil"
    ),
    "plugin_projection": (
        "A plugin projection input does not convert through the host / "
        "Bir eklenti izdüşüm girdisi sunucunun dönüşümünden geçmiyor"
    ),
    "plugin_receipt": (
        "A plugin projection input names an archived receipt the candidate does not hold / "
        "Bir eklenti izdüşüm girdisi adayın tutmadığı bir arşiv makbuzunu gösteriyor"
    ),
    "plugin_recipe": (
        "A plugin projection input is not in a form this release replays / "
        "Bir eklenti izdüşüm girdisi bu sürümün yeniden oynattığı biçimde değil"
    ),
    "replay_conflict": (
        "A replayed row's key is already held / Yeniden oynatılan bir satırın anahtarı zaten var"
    ),
    "sample_key": (
        "A sample recipe's key is not what the generator makes at its clock / "
        "Bir örnek veri tarifinin anahtarı üretecin o saatte ürettiği değil"
    ),
    "sample_recipe": (
        "A sample recipe is not in a form this release regenerates / "
        "Bir örnek veri tarifi bu sürümün yeniden ürettiği biçimde değil"
    ),
    "projection_not_ready": ("Projection did not become ready / İzdüşüm hazır duruma gelmedi"),
    "quarantine_shape": "Quarantine entry is invalid / Karantina kaydı geçersiz",
    "quarantine_target": (
        "Quarantine entry has no single rebuilt row / "
        "Karantina kaydının tek bir yeniden kurulan satırı yok"
    ),
    "raw_normalize_failed": (
        "A raw record cannot be normalized / Bir ham kayıt normalleştirilemiyor"
    ),
    "proof_label": (
        "A proof line's readiness contradicts the restored records / "
        "Bir kanıt satırının hazır durumu geri yüklenen kayıtlarla çelişiyor"
    ),
    "rebuild": "Rebuild failed / Yeniden kurma başarısız",
    "route_set": (
        "The rebuilt routes are not those the retained files call for / "
        "Yeniden kurulan rotalar saklanan dosyaların gerektirdikleri değil"
    ),
    "rebuild_keys": (
        "Package rebuild keys differ from the rebuilt keys / "
        "Paketin yeniden kurma anahtarları yeniden kurulan anahtarlardan farklı"
    ),
    "snapshot_proof": (
        "Package proofs contradict its derived rows / "
        "Paketin kanıtları türetilmiş satırlarıyla çelişiyor"
    ),
    "digest_with_unreproducible_keys": (
        "Rebuilt values differ in a table that also holds keys the source marks not "
        "replayable; which keys differ is unknown / Yeniden kurulan değerler, kaynağın "
        "yeniden oynatılamaz dediği anahtarları da içeren bir tabloda farklı; hangi "
        "anahtarların farklı olduğu bilinmiyor"
    ),
    "semantic_digest": (
        "Rebuilt values differ from the package / Yeniden kurulan değerler paketten farklı"
    ),
    "unknown_method": "Unrecognized derived method / Tanınmayan türetme yöntemi",
    "unlisted_cache": (
        "The candidate holds an hour the package does not list and its raw rows do not "
        "explain / Aday, paketin listelemediği ve ham kayıtlarının açıklamadığı bir saat tutuyor"
    ),
    "unverified_fill": (
        "A route the package did not list is not what its retained file derives / "
        "Paketin listelemediği bir rota, saklanan dosyasından türetilenle aynı değil"
    ),
    "temporary_files": (
        "The rebuild's temporary files could not all be closed / "
        "Yeniden kurmanın geçici dosyalarının hepsi kapatılamadı"
    ),
    "unbound_measurement": (
        "A restored plugin measurement has no projection binding / "
        "Geri yüklenen bir eklenti ölçümünün izdüşüm bağı yok"
    ),
    "unknown_provider": (
        "A restored measurement has a provider this release cannot read or replay / "
        "Geri yüklenen bir ölçümün sağlayıcısı bu sürümce okunamıyor ya da yeniden oynatılamıyor"
    ),
    "unknown_raw_type": "Unrecognized raw record type / Tanınmayan ham kayıt türü",
}


class RebuildError(RuntimeError):
    """Fixed diagnostic: a code and, at most, a table name from the local catalogue."""

    def __init__(self, code: str, table: str | None = None):
        self.code = code
        self.table = table if table in TABLE_CATALOG else None
        suffix = f" [{self.table}]" if self.table else ""
        super().__init__(f"{code}: {_MESSAGES[code]}{suffix}")


def _table(name: str) -> Table:
    return Base.metadata.tables[name]


def _key_columns(table: Table) -> tuple[str, ...]:
    return (
        ("data_type", "google_data_point_id")
        if table.name == "scalar_metrics"
        else ("google_data_point_id",)
    )


@contextmanager
def held_while(sessions: async_sessionmaker[AsyncSession], alive: Callable[[], bool] | None):
    """Run ``alive`` (the target reservation's holder check) before every transaction a
    session of ``sessions`` begins; a lost reservation stops the work as ``lock_lost``."""
    if alive is None:
        yield
        return
    engine = sessions.kw["bind"].sync_engine

    def held(_connection: object) -> None:
        if not alive():
            raise RebuildError("lock_lost")

    event.listen(engine, "begin", held)
    try:
        yield
    finally:
        event.remove(engine, "begin", held)


# --- Normalized rows from raw records ---------------------------------------------------------


@dataclass(slots=True)
class RawRebuild:
    """Per normalized table, what the raw rebuild did.

    ``rebuilt``: rows derived now from their raw record (verified derivations, then compared
    with the package's proofs). ``kept_rows``: rows H2 restored as sole measurements of a
    ``--no-derived`` package, kept exactly and not derived again: restored, not verified
    against their raw records. ``kept_records``: the raw records whose row is such a kept
    row (two records sharing one key count as two records, one row)."""

    rebuilt: dict[str, int] = field(default_factory=dict)
    kept_rows: dict[str, int] = field(default_factory=dict)
    kept_records: dict[str, int] = field(default_factory=dict)
    # Raw records the normalizer maps to no row, as at ingestion.
    unnormalized: int = 0


async def provider_rows(session: AsyncSession, providers: Iterable[str]) -> dict[str, int]:
    """Normalized rows per provider over every normalized table."""
    counts = dict.fromkeys(providers, 0)
    for name in NORMALIZED:
        table = _table(name)
        for provider, count in await session.execute(
            select(table.c.provider, func.count())
            .where(table.c.provider.in_(tuple(counts)))
            .group_by(table.c.provider)
        ):
            counts[provider] += count
    return counts


# Providers of normalized rows this release reads (app/core/providers.py), and the prefix of a
# plugin projection's provider (app/core/plugin_sdk.resolve_source_binding).
CORE_PROVIDERS = (*PROVIDERS, DEMO)
PLUGIN_PROVIDER = "PLUGIN:"


async def unknown_provider(session: AsyncSession) -> tuple[str, str] | None:
    """The first restored row this release can neither read nor replay, as (code, table):
    ``unknown_provider`` for a provider outside the core ones and plugin bindings,
    ``unbound_measurement`` for a plugin row no restored projection ledger row binds (same
    kind, normalized key, row and provider, owned by a restored plugin whose host binding is
    that provider). An owner's presence alone binds nothing. Else None."""
    ledger = PluginProjectionOutput.__table__.c
    owners = select(InstalledPlugin.id)
    for name in NORMALIZED:
        table = _table(name)
        provider = table.c.provider
        plugin = provider.startswith(PLUGIN_PROVIDER, autoescape=True)
        unknown = ~or_(provider.in_(CORE_PROVIDERS), plugin)
        if await session.scalar(select(1).select_from(table).where(unknown).limit(1)):
            return "unknown_provider", name
        bound = (
            select(1)
            .where(
                ledger.kind == name,
                ledger.normalized_key == table.c.google_data_point_id,
                ledger.row_id == table.c.id,
                ledger.provider == provider,
                provider == PLUGIN_PROVIDER + ledger.plugin_id,
                ledger.plugin_id.in_(owners),
            )
            .correlate(table)
            .exists()
        )
        unbound = and_(plugin, ~bound)
        if await session.scalar(select(1).select_from(table).where(unbound).limit(1)):
            return "unbound_measurement", name
    return None


_HOUR_MODELS = {"google_heart_hours": HeartHour, "google_step_hours": StepHour}


async def hour_differences(
    sessions: async_sessionmaker[AsyncSession], source: "ProofLedger"
) -> dict[str, tuple[list[datetime], list[datetime]]]:
    """Per heart and step hour cache, the hours only the package lists and those only the
    candidate holds, by one ordered merge of both key lists (hours compare portably)."""
    differences = {}
    for table in HOUR_TABLES:
        listed = source.hours.get(table, array("q"))
        if any(listed[i] >= listed[i + 1] for i in range(len(listed) - 1)):
            # Export lists hours in order; only an unordered package costs a sorted copy.
            listed = array("q", sorted(set(listed)))
        model = _HOUR_MODELS[table]
        source_only, target_only, position = [], [], 0
        async with sessions() as session:
            held = await session.stream_scalars(
                select(model.bucket).order_by(model.bucket).execution_options(yield_per=1000)
            )
            try:
                async for bucket in held:
                    moment = int(as_utc(bucket).timestamp())
                    while position < len(listed) and listed[position] < moment:
                        source_only.append(listed[position])
                        position += 1
                    if position < len(listed) and listed[position] == moment:
                        position += 1
                    else:
                        target_only.append(moment)
            finally:
                await held.close()
        source_only.extend(listed[position:])
        differences[table] = (
            [datetime.fromtimestamp(moment, UTC) for moment in source_only],
            [datetime.fromtimestamp(moment, UTC) for moment in target_only],
        )
    return differences


async def materialise_hours(
    sessions: async_sessionmaker[AsyncSession], table: str, hours: list[datetime]
) -> None:
    """Queue hours the package lists but the candidate never touched, as dirty packets the
    maintenance passes then build from the restored raw rows (only this candidate's)."""
    model = _HOUR_MODELS[table]
    for start in range(0, len(hours), QUARANTINE_BATCH):
        rows = [
            {"bucket": hour, "revision": 1, "built_revision": 0}
            for hour in hours[start : start + QUARANTINE_BATCH]
        ]
        async with sessions.begin() as session:
            await session.execute(
                dialect_insert(session, model.__table__).on_conflict_do_nothing(
                    index_elements=["bucket"]
                ),
                rows,
            )


async def unmatched_links(session: AsyncSession) -> int:
    """Workout links (``garmin_track_sessions``) whose FIT workout no restored or rebuilt
    ``exercise_sessions`` row carries: a link checked against its file, not its workout."""
    link = GarminTrackSession.__table__.c
    workout = select(1).where(ExerciseSession.source_record_id == link.source_record_id)
    query = select(func.count()).select_from(GarminTrackSession).where(~workout.exists())
    return int(await session.scalar(query) or 0)


async def omitted_rows(session: AsyncSession) -> str | None:
    """The first derived table holding a row the location omission filters out of both
    proofs, else None. A location-omitted package proves nothing about such rows, so the
    candidate must hold none: the filters may only ever remove what is absent."""
    for name, predicate in sorted(location_omissions().items()):
        if TABLE_CATALOG[name].category != TableClass.DERIVED:
            continue
        if await session.scalar(select(1).select_from(_table(name)).where(predicate).limit(1)):
            return name
    return None


async def table_counts(session: AsyncSession, names: Iterable[str]) -> dict[str, int]:
    return {
        name: int(await session.scalar(select(func.count()).select_from(_table(name))) or 0)
        for name in names
    }


async def _absent(session: AsyncSession, table: Table, rows: list[dict]) -> list[dict]:
    """Rows whose normalized key is not present yet. A present row is a sole measurement the
    package retained and H2 restored exactly; the rebuild never overwrites it."""
    names = _key_columns(table)
    keys = {tuple(row[name] for name in names) for row in rows}
    columns = tuple(table.c[name] for name in names)
    wanted = (
        columns[0].in_(sorted(key for (key,) in keys))
        if len(columns) == 1
        else tuple_(*columns).in_(sorted(keys))
    )
    present = {tuple(found) for found in await session.execute(select(*columns).where(wanted))}
    return [row for row in rows if tuple(row[name] for name in names) not in present]


def _normalized(row: Any, known: frozenset[str]) -> Any:
    if row.data_type not in known:
        # Never stored by this release's ingestion: an explicit compatibility failure.
        raise RebuildError("unknown_raw_type")
    try:
        return normalize(RecordType(row.data_type), row.raw_json)
    except Exception:
        raise RebuildError("raw_normalize_failed") from None


def _logical(table: Table, values: Mapping[str, Any]) -> tuple:
    return tuple(values[name] for name in _key_columns(table))


@dataclass(slots=True)
class _RawPass:
    """One pass over raw records; ``derived`` is the package mode (no sole rows restored)."""

    sessions: async_sessionmaker[AsyncSession]
    derived: bool
    known: frozenset[str] = KNOWN_RAW_TYPES
    result: RawRebuild = field(default_factory=RawRebuild)

    async def write(self, session: AsyncSession, planned: dict[Any, list[dict]]) -> None:
        for model in sorted(planned, key=lambda item: item.__tablename__):
            table = model.__table__
            name = table.name
            fresh = await _absent(session, table, planned[model])
            kept = len(planned[model]) - len(fresh)
            if kept and self.derived:
                # Nothing derived was restored: a present key was written by another record.
                raise RebuildError("normalized_collision", name)
            for counts in (self.result.kept_rows, self.result.kept_records):
                counts[name] = counts.get(name, 0) + kept  # one record per row here
            if len({_logical(table, row) for row in fresh}) != len(fresh):
                # Two records of this page rebuild one key: the upsert would let one overwrite
                # the other. A collision, found before the write rather than inferred after.
                raise RebuildError("normalized_collision", name)
            fresh.sort(key=lambda row: (row.get("data_type", ""), row["google_data_point_id"]))
            try:
                await write_normalized(session, model, fresh)
            except IntegrityError as error:
                # Only a unique key another record's row already holds is a collision; a
                # CHECK, NOT NULL or foreign key violation is a failed write.
                code = (
                    "normalized_collision"
                    if database(session).unique_violation(error)
                    else "normalized_write"
                )
                raise RebuildError(code, name) from None
            except SQLAlchemyError:
                # Any other database failure (a permission, a lost connection) is no collision.
                raise RebuildError("normalized_write", name) from None
            self.result.rebuilt[name] = self.result.rebuilt.get(name, 0) + len(fresh)

    def plan(self, rows: Iterable[Any]) -> dict[Any, list[dict]]:
        planned: dict[Any, list[dict]] = {}
        for row in rows:
            normalized = _normalized(row, self.known)
            if normalized is None:
                self.result.unnormalized += 1
                continue
            values = {**normalized.values, "google_data_point_id": row.google_data_point_id}
            planned.setdefault(normalized.model, []).append(values)
        return planned

    async def shared(self, session: AsyncSession, identifiers: list) -> None:
        """Records sharing a key. Two of them landing on one normalized row is resolved live
        by whichever store call wrote last, which the archive does not record: refused with
        derived snapshots; without, the package kept the stored winner and H2 restored it."""
        rows = (
            await session.execute(_raw_columns().where(RawHealthData.id.in_(identifiers)))
        ).all()
        planned = self.plan(rows)
        single: dict[Any, list[dict]] = {}
        for model, values in planned.items():
            table = model.__table__
            groups: dict[tuple, list[dict]] = {}
            for value in values:
                groups.setdefault(_logical(table, value), []).append(value)
            for group in groups.values():
                if len(group) == 1:
                    single.setdefault(model, []).append(group[0])
                    continue
                restored = not await _absent(session, table, group[:1])
                if self.derived or not restored:
                    raise RebuildError("normalized_collision", table.name)
                kept = self.result.kept_records
                kept[table.name] = kept.get(table.name, 0) + len(group)
                rows = self.result.kept_rows
                rows[table.name] = rows.get(table.name, 0) + 1
        await self.write(session, single)


def _raw_columns():
    return select(
        RawHealthData.id,
        RawHealthData.data_type,
        RawHealthData.google_data_point_id,
        RawHealthData.raw_json,
    ).where(RawHealthData.data_type != FIT_FILE.name)


async def rebuild_raw_measurements(
    sessions: async_sessionmaker[AsyncSession],
    *,
    derived: bool = True,
    batch: int = RAW_BATCH,
    extra_data_types: Sequence[str] = (),
) -> RawRebuild:
    """Normalize every current raw record again, keyed by its archived resolved key.

    Uses the ingestion normalizer and normalized-only writer (Google records and the FIT
    observations stored as raw records). Pages raw IDs in bounded transactions; stored FIT
    files are track input and normalize to nothing, so their bodies are never read here.
    Records that share a key with another record are handled together (``shared``), once,
    on the page holding the group's first record: memory stays bounded by the page.
    ``extra_data_types``: the installation's configured extras, known as ingestion knows them.
    """
    raw = RawHealthData
    async with sessions() as session:
        before = await table_counts(session, NORMALIZED)
    known = known_raw_types(extra_data_types)
    work = _RawPass(sessions, derived, known)
    cursor = None
    while True:
        async with sessions.begin() as session:
            statement = _raw_columns().order_by(raw.id).limit(batch)
            if cursor is not None:
                statement = statement.where(raw.id > cursor)
            rows = (await session.execute(statement)).all()
            if not rows:
                break
            cursor = rows[-1].id
            groups = await _shared_groups(session, rows, known)
            shared = {identifier for group in groups for identifier in group}
            await work.write(session, work.plan(row for row in rows if row.id not in shared))
            page = {row.id for row in rows}
            first = [identifier for group in groups if group[0] in page for identifier in group]
            if first:
                await work.shared(session, first)
    async with sessions() as session:
        after = await table_counts(session, NORMALIZED)
    for name in NORMALIZED:
        if after[name] - before[name] != work.result.rebuilt.get(name, 0):
            # Every collision is refused where it arises; a count that still differs means
            # rows appeared or vanished beside the rebuild, which no collision explains.
            raise RebuildError("normalized_count", name)
    return work.result


async def _shared_groups(
    session: AsyncSession, rows: Sequence[Any], known: frozenset[str] = KNOWN_RAW_TYPES
) -> list[list]:
    """Every group of records (two or more) sharing a key with a record of this page, each
    in ID order, so its first record decides on which page the group is handled. The raw
    types the rebuild normalizes (``known``, without stored FIT files) bound an indexed probe
    of the (type, key) constraint: no scan and no key list of the whole archive."""
    raw = RawHealthData
    keys = sorted({row.google_data_point_id for row in rows})
    types = sorted(known - {FIT_FILE.name})
    candidates = raw.data_type.in_(types), raw.google_data_point_id.in_(keys)
    shared = (
        select(raw.google_data_point_id)
        .where(*candidates)
        .group_by(raw.google_data_point_id)
        .having(func.count() > 1)
    )
    groups: dict[str, list] = {}
    for key, identifier in await session.execute(
        select(raw.google_data_point_id, raw.id)
        .where(*candidates, raw.google_data_point_id.in_(shared))
        .order_by(raw.google_data_point_id, raw.id)
    ):
        groups.setdefault(key, []).append(identifier)
    return list(groups.values())


# --- Quarantine from the package --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class QuarantineMark:
    table: str
    provider: str
    key: str
    data_type: str | None
    flag: bool
    reason: str | None


def quarantine_mark(line: Mapping[str, object]) -> QuarantineMark:
    name = line.get("table")
    scalar = name == "scalar_metrics"
    expected = {"table", "provider", "google_data_point_id", "is_quarantined", "quarantine_reason"}
    if scalar:
        expected.add("data_type")
    provider, key = line.get("provider"), line.get("google_data_point_id")
    flag, reason = line.get("is_quarantined"), line.get("quarantine_reason")
    data_type = line.get("data_type") if scalar else None
    if (
        name not in NORMALIZED
        or set(line) != expected
        or not isinstance(provider, str)
        or not isinstance(key, str)
        or type(flag) is not bool
        or not (reason is None or isinstance(reason, str))
        or not (data_type is None or isinstance(data_type, str))
        or (scalar and data_type is None)
        or (not flag and reason is None)
    ):
        raise RebuildError("quarantine_shape")
    return QuarantineMark(str(name), provider, key, data_type, flag, reason)


@dataclass(frozen=True, slots=True)
class QuarantineResult:
    applied: int
    already: int


async def apply_quarantine(
    sessions: async_sessionmaker[AsyncSession],
    marks: Iterable[QuarantineMark],
    *,
    batch: int = QUARANTINE_BATCH,
) -> QuarantineResult:
    """Set both fields on exactly one rebuilt row per decision, by its full logical key.

    ``already`` counts rows that carry the decision exactly: sole measurements H2 restored.
    """
    applied = already = 0
    pending = iter(marks)
    while True:
        chunk = [mark for _, mark in zip(range(batch), pending, strict=False)]
        if not chunk:
            return QuarantineResult(applied, already)
        async with sessions.begin() as session:
            for mark in chunk:
                table = _table(mark.table)
                criteria = [
                    table.c.provider == mark.provider,
                    table.c.google_data_point_id == mark.key,
                ]
                if mark.data_type is not None:
                    criteria.append(table.c.data_type == mark.data_type)
                found = (
                    await session.execute(
                        select(table.c.id, table.c.is_quarantined, table.c.quarantine_reason)
                        .where(*criteria)
                        .limit(2)
                    )
                ).all()
                if len(found) != 1:
                    raise RebuildError("quarantine_target", mark.table)
                identifier, flag, reason = found[0]
                if (bool(flag), reason) == (mark.flag, mark.reason):
                    already += 1
                    continue
                await session.execute(
                    update(table)
                    .where(table.c.id == identifier)
                    .values(is_quarantined=mark.flag, quarantine_reason=mark.reason)
                )
                applied += 1


# --- Projection progress ----------------------------------------------------------------------


type Sessions = async_sessionmaker[AsyncSession]


@dataclass(frozen=True, slots=True)
class ProjectionProbes:
    """The readers' own readiness checks and dirty-packet predicate, passed in by the CLI
    composition (the archive layer does not import readers)."""

    heart_ready: Callable[[Sessions], Awaitable[bool]]
    steps_ready: Callable[[Sessions], Awaitable[bool]]
    coverage_ready: Callable[[Sessions, str], Awaitable[bool]]
    step_dirty: Callable[[type[StepHour]], ColumnElement[bool]]


@dataclass(frozen=True, slots=True)
class ProjectionMarks:
    """Cursors and queues of the hour projections (progress between passes) and the
    readers' readiness verdicts."""

    heart: tuple
    steps: tuple
    coverage: tuple
    queues: tuple[int, int, int]
    verdicts: tuple[bool, bool, bool]

    def ready(self) -> bool:
        return all(self.verdicts) and not any(self.queues)

    def unready(self) -> str:
        if not self.verdicts[0] or self.queues[0]:
            return "google_heart_hours"
        if not self.verdicts[1] or self.queues[1]:
            return "google_step_hours"
        return "coverage_hours"


async def projected_types(sessions: Sessions) -> tuple[str, ...]:
    """Every coverage-projected data type the restored archive holds."""
    async with sessions() as session:
        names = await session.scalars(select(RawHealthData.data_type).distinct())
        return tuple(sorted(name for name in names if projected(name)))


async def projection_marks(
    sessions: Sessions, probes: ProjectionProbes, types: tuple[str, ...]
) -> ProjectionMarks:
    async with sessions() as session:
        heart = (
            await session.execute(
                select(HeartProjectionState.ready, HeartProjectionState.next_hour).where(
                    HeartProjectionState.id == 1
                )
            )
        ).first()
        steps = (
            await session.execute(
                select(StepProjectionState.ready, StepProjectionState.filled_from).where(
                    StepProjectionState.id == 1
                )
            )
        ).first()
        coverage = tuple(
            tuple(row)
            for row in await session.execute(
                select(
                    CoverageProjectionState.data_type,
                    CoverageProjectionState.ready,
                    CoverageProjectionState.filled_from,
                ).order_by(CoverageProjectionState.data_type)
            )
        )
        pending = await table_counts(session, ("google_heart_pending", "coverage_dirty"))
        dirty = await session.scalar(
            select(func.count()).select_from(StepHour).where(probes.step_dirty(StepHour))
        )
    covered = True
    for name in types:
        covered = covered and await probes.coverage_ready(sessions, name)
    return ProjectionMarks(
        tuple(heart) if heart else (),
        tuple(steps) if steps else (),
        coverage,
        (pending["google_heart_pending"], int(dirty or 0), pending["coverage_dirty"]),
        (await probes.heart_ready(sessions), await probes.steps_ready(sessions), covered),
    )


# --- Package members ------------------------------------------------------------------------


def jsonl_objects(blocks: Iterable[bytes], *, limit: int = LINE_LIMIT) -> Iterator[dict]:
    """Bounded JSON Lines reader for the package's proof members: one object per line."""
    pending = bytearray()
    for block in blocks:
        pending += block
        while (end := pending.find(b"\n")) >= 0:
            line = bytes(pending[:end])
            del pending[: end + 1]
            yield _object(line)
        if len(pending) > limit:
            raise RebuildError("member_line")
    if pending:
        raise RebuildError("member_line")


def _object(line: bytes) -> dict:
    try:
        value = json.loads(line)
    except ValueError:
        raise RebuildError("member_line") from None
    if not isinstance(value, dict):
        raise RebuildError("member_line")
    return value


async def encoded_object(row: EncodedRow) -> dict:
    """Decode one member row the exporter encoded, from its own wire bytes."""
    wire = bytearray()
    async for chunk, _logical in row.chunks():
        wire += chunk
    return _object(bytes(wire))


# --- Semantic comparison ---------------------------------------------------------------------


def _method_bound(table: str, key: Mapping[str, object], method: str) -> bool:
    """A key that names its own method (a day cache) or method version (a track pack) must
    name the line's method: the line may not claim one method for another key."""
    if "method" in key and key["method"] != method:
        return False
    if table == "garmin_tracks":
        version = key.get("method_version")
        return type(version) is int and method == f"garmin-fit-track/{version}"
    return True


# The readiness labels the exporter's proof code can give each cache table; every other
# derived table is "recorded", or "retained" with a limitation.
CACHE_LABELS = {
    "derived_days": frozenset({"ready", "stale", "error", "retained"}),
    "google_heart_hours": frozenset({"ready", "stale", "retained"}),
    "google_step_hours": frozenset({"ready", "stale", "retained"}),
    "coverage_hours": frozenset({"ready", "stale"}),
}


# Methods the exporter's proof code gives every line of these tables.
FIXED_METHODS = {
    **dict.fromkeys(
        sorted(
            name for name, spec in TABLE_CATALOG.items() if spec.column_policy == SOLE_MEASUREMENTS
        ),
        "normalized/1",
    ),
    "coverage_hours": "google-coverage/1",
    "coverage_sources": "google-coverage/1",
    "garmin_track_sessions": "garmin-fit-track/1",
    "plugin_projection_outputs": "plugin-projection/1",
}


# The limitation reasons the exporter's proof code states with a "retained" or "error" label
# (rebuild_contract.RebuildProofs._proof, providers/package_replay_inputs).
LIMITATION_REASONS = {
    ("derived_days", "retained"): frozenset({"derived_day_method", "derived_day_fallback"}),
    ("derived_days", "error"): frozenset({"derived_day_error"}),
    ("google_heart_hours", "retained"): frozenset({"heart_packet_method"}),
    ("google_step_hours", "retained"): frozenset({"step_packet_method"}),
    ("garmin_tracks", "retained"): frozenset({"garmin_track_method"}),
}


def _label_possible(
    table: str, readiness: str, limitation: object, key: Mapping[str, object]
) -> bool:
    """A label and limitation reason the exporter can give this key: "retained" and "error"
    carry one of their declared reasons, every other label none; outside the caches only a
    track pack of another method version is "retained" (and always is)."""
    labels = CACHE_LABELS.get(
        table, frozenset({"recorded", "retained"} if table == "garmin_tracks" else {"recorded"})
    )
    if readiness not in labels:
        return False
    if table == "garmin_tracks" and (readiness == "retained") != (key.get("method_version") != 1):
        return False
    reasons = LIMITATION_REASONS.get((table, readiness))
    return limitation is None if reasons is None else limitation in reasons


_NO_SOURCES = hashlib.sha256().hexdigest()


def _physical_possible(table: str, readiness: str, physical: object) -> bool:
    """A coverage line's cell index as the exporter writes it: a count and the digest over
    its cells' source digests (the empty digest for none); a ready hour read its cells, so it
    has at least one. No other table's line carries one."""
    if table != "coverage_hours":
        return physical is None
    if not isinstance(physical, dict) or set(physical) != {"source_count", "sources_sha256"}:
        return False
    count, digest = physical["source_count"], physical["sources_sha256"]
    if type(count) is not int or count < 0 or not isinstance(digest, str) or len(digest) != 64:
        return False
    if count == 0:
        return digest == _NO_SOURCES and readiness != "ready"
    return digest != _NO_SOURCES


# Route packs and workout links derived from a retained FIT file. Ingestion derives them in a
# savepoint that may fail and defer the work to a later fill; a package exported before that
# fill lacks them, and the rebuild derives them. Such keys are fills, verified separately.
FILL_TABLES = ("garmin_track_sessions", "garmin_tracks")


def key_hash(
    table: str, key: object, method: str, readiness: str | None = None, physical: object = None
) -> int:
    """One rebuild-key line's identity as a summable hash; ``readiness`` binds its label
    too, and ``physical`` the cell index a coverage line lists."""
    value = {"table": table, "key": key, "method": method}
    if readiness is not None:
        value["source_readiness"] = readiness
    if physical is not None:
        value["physical"] = physical
    return int.from_bytes(value_digest(value))


# Hour caches whose ready labels show where the source's projection had filled.
_READY_FROM = ("google_heart_hours", "google_step_hours")
# Hour caches keyed by their hour alone, whose cache history may differ from the target's
# (finding 4): reconciled by ``hour_differences`` before the comparison.
HOUR_TABLES = ("google_heart_hours", "google_step_hours")


@dataclass(slots=True)
class ProofLedger:
    """Accounting of one side's rebuild keys and semantic digests, order-independent.

    ``keysets`` sums each line's (key, method) hash and ``labelled`` its (key, method,
    readiness) hash, per table, so two ledgers can be held to the same keys without keeping
    them; counts and digests alone would let a line claim another key or method."""

    lines: Counter = field(default_factory=Counter)
    readiness: dict[str, Counter] = field(default_factory=dict)
    limitations: dict[str, Counter] = field(default_factory=dict)
    methods: dict[str, Counter] = field(default_factory=dict)
    digests: dict[str, tuple[int, str]] = field(default_factory=dict)
    versions: set[str] = field(default_factory=set)
    keysets: dict[str, int] = field(default_factory=dict)
    labelled: dict[str, int] = field(default_factory=dict)
    # Key hashes of the tables a rebuild may fill (one per retained FIT file, so bounded).
    listed: dict[str, set[int]] = field(default_factory=dict)
    # Per hour cache, the earliest hour a line labels ready (see ``_READY_FROM``).
    ready_from: dict[str, str] = field(default_factory=dict)
    # Per heart and step hour cache, every listed hour (epoch seconds, 8 bytes each); kept
    # for the package's ledger only.
    hours: dict[str, array] = field(default_factory=dict)
    keep_hours: bool = True
    # Of those, the hours a ``RAW_BY_DESIGN`` table's lines label stale.
    stale_hours: dict[str, array] = field(default_factory=dict)

    def listed_stale(self, table: str, bucket: str) -> bool:
        """Whether the package labels this hour of ``table`` stale (lines come in hour order;
        an unordered package is searched in full)."""
        hours = self.stale_hours.get(table, array("q"))
        moment = int(datetime.fromisoformat(bucket).timestamp())
        position = bisect_left(hours, moment)
        if position < len(hours) and hours[position] == moment:
            return True
        return moment in hours

    def add(self, member: str, line: Mapping[str, object]) -> None:
        if member == REBUILD_KEYS:
            self._key(line)
        elif member == DERIVED_DIGESTS:
            self._digest(line)
        else:
            raise RebuildError("member_line")

    def _key(self, line: Mapping[str, object]) -> None:
        table, readiness, method, key = (
            line.get("table"),
            line.get("source_readiness"),
            line.get("method"),
            line.get("key"),
        )
        limitation = line.get("replay_input_unavailable")
        if (
            not isinstance(table, str)
            or table not in TABLE_CATALOG
            or not isinstance(readiness, str)
            or readiness not in _READINESS
            or not isinstance(method, str)
            or not isinstance(key, dict)
            or not (limitation is None or isinstance(limitation, str))
        ):
            raise RebuildError("member_line")
        if (
            not _method_bound(table, key, method)
            or not _label_possible(table, readiness, limitation, key)
            or not _physical_possible(table, readiness, line.get("physical"))
            or FIXED_METHODS.get(table, method) != method
        ):
            raise RebuildError("member_line", table)
        self.lines[table] += 1
        self.readiness.setdefault(table, Counter())[readiness] += 1
        self.methods.setdefault(table, Counter())[method] += 1
        if limitation is not None:
            self.limitations.setdefault(table, Counter())[limitation] += 1
        if table in FILL_TABLES:
            self.listed.setdefault(table, set()).add(key_hash(table, key, method))
        if table in HOUR_TABLES and self.keep_hours:
            try:
                moment = int(datetime.fromisoformat(str(key["bucket"])).timestamp())
            except (KeyError, ValueError):
                raise RebuildError("member_line", table) from None
            self.hours.setdefault(table, array("q")).append(moment)
            if table in RAW_BY_DESIGN and readiness == "stale":
                self.stale_hours.setdefault(table, array("q")).append(moment)
        if table in _READY_FROM and readiness == "ready":
            bucket = str(key.get("bucket"))
            self.ready_from[table] = min(self.ready_from.get(table, bucket), bucket)
        physical = line.get("physical")
        self.keysets[table] = (
            self.keysets.get(table, 0) + key_hash(table, key, method)
        ) % DIGEST_MODULUS
        self.labelled[table] = (
            self.labelled.get(table, 0) + key_hash(table, key, method, readiness, physical)
        ) % DIGEST_MODULUS

    def _digest(self, line: Mapping[str, object]) -> None:
        table, count, digest = (
            line.get("table"),
            line.get("eligible_key_count"),
            line.get("semantic_digest"),
        )
        version = line.get("comparison_version")
        if (
            not isinstance(table, str)
            or table not in TABLE_CATALOG
            or table in self.digests
            or type(count) is not int
            or count < 0
            or not isinstance(digest, str)
            or len(digest) != 64
            or not isinstance(version, str)
        ):
            raise RebuildError("member_line")
        self.versions.add(version)
        self.digests[table] = (count, digest)

    def keys_for(self, table: str) -> int:
        return self.lines.get(table, 0)


@dataclass(frozen=True, slots=True)
class TableOutcome:
    """One derived table: equal semantic digest over ``keys`` logical keys, plus accounting.

    ``refreshed``: source cache entries that were stale and now read ready with the same
    values; ``refreshed_uncertain``: stale source entries that may instead be physical-only
    keys the rebuild did not recreate (see ``_refreshed``). ``physical_only``: (source,
    target) keys outside the semantic digest, such as retired zero coverage cells.
    ``limitations``: source keys the package marks as not
    replayable, which matched only because the target reproduced them exactly.
    """

    keys: int
    source_readiness: Mapping[str, int]
    target_readiness: Mapping[str, int]
    refreshed: int
    physical_only: tuple[int, int]
    limitations: Mapping[str, int]
    # A lookup table compared through the table that resolves it (see ``DICTIONARIES``).
    compared_through: str | None = None
    # Target keys a reader serves from raw rows for good (see ``RAW_BY_DESIGN``).
    raw_by_design: int = 0
    refreshed_uncertain: int = 0
    # Stale source labels the package cannot show were stale (see ``confirm_refreshes``).
    refreshed_unverified: int = 0
    # Source readiness labels of a cache table the rebuild could not establish
    # (see ``account_labels``).
    labels_unverified: int = 0
    # Source lines no row or rebuilt key backs (slim packages: dictionary lines and retired
    # coverage hours), counted, not checked (see ``account_labels``).
    lines_unverified: int = 0
    # Step hours read raw by design whose source packet a shorter window would have read: in
    # a slim package that packet is not carried, so what those shorter reads returned at the
    # source is unverified (the full-hour label itself is established).
    shorter_reads_unverified: int = 0


# Hour caches a reader may refuse for good while every packet is current and intact: a step
# row longer than the packed span (or unmeasurable) is never packed, so every window it
# reaches is read from raw rows at the source and on the target alike. Its value is still
# compared, as the source's fallback against the target's.
RAW_BY_DESIGN = frozenset({"google_step_hours"})


# Lookup tables no reader reads on their own: ``coverage_sources`` maps a source digest to the
# stored ``dataSource`` and is read only joined to the coverage cells (readers/coverage_cells),
# whose semantic proof carries the resolved ``source`` value of every effective cell, ready or
# through the fallback. Its rows are physical: a source exported before its cells were built
# lacks entries the rebuild fills, and entries only retired zero cells reference are not
# rebuilt. Both sides are counted (``physical_only``), never compared as values on their own.
DICTIONARIES = {"coverage_sources": "coverage_hours"}


def _same_keys(source: ProofLedger, target: ProofLedger) -> None:
    """The package's rebuild-key lines name exactly the keys and methods rebuilt. Lookup
    tables are physical; coverage cells outside the digest (retired zero cells) are physical
    too, so coverage keys are bound only when neither side lists such a cell."""
    for table in sorted(source.digests):
        count = source.digests[table][0]
        if table in DICTIONARIES or (
            table == "coverage_hours"
            and (source.keys_for(table) != count or target.keys_for(table) != count)
        ):
            continue
        if source.keysets.get(table, 0) != target.keysets.get(table, 0):
            raise RebuildError("rebuild_keys", table)


def _refreshed(
    stale: int,
    source: ProofLedger,
    table: str,
    settled: Mapping[str, int],
    retired: Counter[str] | None = None,
) -> tuple[int, int]:
    """Stale-to-ready transitions, and keys whose transition the package cannot show.

    Equal digests and key sets make the source's summed keys the target's, and every target
    key is ready except those read raw by design, which were stale at the source as well.
    A source key listed outside the digest (a coverage hour whose cells all retired) need
    not exist on the target. When each such line was matched individually (``retired``, per
    label, as many as the keys outside the digest), its stale labels are no transition;
    otherwise up to that many stale keys are counted as uncertain, never as refreshed."""
    listed_only = source.keys_for(table) - source.digests[table][0]
    if retired is not None and retired.total() == listed_only:
        return max(0, stale - retired.get("stale", 0) - settled.get(table, 0)), 0
    uncertain = min(stale, listed_only)
    return max(0, stale - uncertain - settled.get(table, 0)), uncertain


def _histogram(counts: Mapping[str, Counter], table: str) -> Mapping[str, int]:
    return MappingProxyType(dict(sorted(counts.get(table, Counter()).items())))


def compare_proofs(
    source: ProofLedger,
    target: ProofLedger,
    settled: Mapping[str, int] = MappingProxyType({}),
    retired: Mapping[str, Counter[str]] = MappingProxyType({}),
) -> Mapping[str, TableOutcome]:
    """Every derived table's count and semantic digest must match; nothing is subset.

    ``settled``: target keys per table still read through the fallback that were proven to
    be so by design (``RAW_BY_DESIGN``), not by a failed fill; any other stale key fails.
    ``retired``: per table, the labels of the source lines no target key matched."""
    if source.versions - {COMPARISON} or target.versions - {COMPARISON}:
        raise RebuildError("comparison_version")
    if set(source.digests) != set(target.digests) or set(source.lines) - set(source.digests):
        different = sorted(set(source.digests) ^ set(target.digests))
        raise RebuildError("derived_tables", different[0] if different else None)
    for ledger in (source, target):
        for table, (count, _digest) in ledger.digests.items():
            # Only retired zero coverage cells may be listed outside the digest.
            extra = ledger.keys_for(table) - count
            if extra < 0 or (extra and table != "coverage_hours"):
                raise RebuildError("member_line", table)
    # Values first, on every table; then readiness. A wrong value is the more specific fault.
    for table in sorted(source.digests):
        if table in DICTIONARIES:
            if DICTIONARIES[table] not in source.digests:
                raise RebuildError("derived_tables", table)
            continue
        if source.digests[table] != target.digests[table]:
            missing = source.limitations.get(table, Counter()) - target.limitations.get(
                table, Counter()
            )
            # The rebuild-key lines carry no per-key hash: a difference in a table that also
            # holds unreproducible source keys cannot be confined to them. Never a "limitation".
            raise RebuildError(
                "digest_with_unreproducible_keys" if missing else "semantic_digest", table
            )
    _same_keys(source, target)
    outcomes = {}
    for table in sorted(source.digests):
        if table in DICTIONARIES:
            # Physical rows, compared through the cells; their labels and limitations are
            # still reported as the package states them, never dropped.
            outcomes[table] = TableOutcome(
                keys=0,
                source_readiness=_histogram(source.readiness, table),
                target_readiness=_histogram(target.readiness, table),
                refreshed=0,
                physical_only=(source.keys_for(table), target.keys_for(table)),
                limitations=_histogram(source.limitations, table),
                compared_through=DICTIONARIES[table],
            )
            continue
        ready = target.readiness.get(table, Counter())
        if ready.get("stale", 0) > settled.get(table, 0):
            raise RebuildError("cache_not_ready", table)
        count = source.digests[table][0]
        before = source.readiness.get(table, Counter())
        refreshed, uncertain = _refreshed(
            before.get("stale", 0), source, table, settled, retired.get(table)
        )
        outcomes[table] = TableOutcome(
            keys=count,
            source_readiness=MappingProxyType(dict(sorted(before.items()))),
            target_readiness=MappingProxyType(dict(sorted(ready.items()))),
            refreshed=refreshed,
            refreshed_uncertain=uncertain,
            physical_only=(source.keys_for(table) - count, target.keys_for(table) - count),
            limitations=MappingProxyType(dict(sorted(source.limitations.get(table, {}).items()))),
            raw_by_design=settled.get(table, 0),
        )
    return MappingProxyType(outcomes)


# Cache tables whose ready hours a reader serves, compared with raw on the candidate.
RAW_CHECKED = ("google_heart_hours", "google_step_hours", "coverage_hours")
_LOW_BITS = (1 << 64) - 1


@dataclass(slots=True)
class ReadyKeys:
    """Every ready heart, step and coverage hour and every ready day the candidate's proof
    stream sums, compactly: 16 bytes an hour (its start and the low 64 bits of its semantic
    hash) in arrays per (table, data type), 4 bytes a day in arrays per (zone, method).
    Compared with raw afterwards, by hash (64 bits) and through the readers."""

    hours: dict[tuple[str, str], tuple[array, array]] = field(default_factory=dict)
    days: dict[tuple[str, str], array] = field(default_factory=dict)

    def add(self, table: str, key: Mapping[str, Any], method: str, hashed: int) -> None:
        if table == "derived_days":
            ordinal = date.fromisoformat(str(key["day"])).toordinal()
            self.days.setdefault((str(key["timezone"]), method), array("l")).append(ordinal)
            return
        moment = int(datetime.fromisoformat(str(key["bucket"])).timestamp())
        name = (table, str(key.get("data_type", "")))
        moments, hashes = self.hours.setdefault(name, (array("q"), array("Q")))
        moments.append(moment)
        hashes.append(hashed & _LOW_BITS)

    def hour_keys(self) -> Iterator[tuple[str, str, datetime, int]]:
        for (table, data_type), (moments, hashes) in sorted(self.hours.items()):
            for moment, hashed in zip(moments, hashes, strict=True):
                yield table, data_type, datetime.fromtimestamp(moment, UTC), hashed

    @staticmethod
    def same(stored: int, hashed: int) -> bool:
        return stored == hashed & _LOW_BITS

    def day_keys(self, method: str) -> Iterator[tuple[date, str]]:
        for (zone, held), ordinals in sorted(self.days.items()):
            if held == method:  # days of another method are retained, not rebuilt
                for ordinal in ordinals:
                    yield date.fromordinal(ordinal), zone


@dataclass(slots=True)
class EffectiveKeys:
    """A set of coverage hours as a count and a sum of key numbers (equal sets give equal
    sums; constant memory, as the key sums of the ledger)."""

    count: int = 0
    total: int = 0

    def add(self, data_type: str, bucket: str) -> None:
        text = json.dumps([data_type, bucket], separators=(",", ":"))
        number = int.from_bytes(hashlib.sha256(text.encode()).digest(), "big")
        self.count += 1
        self.total = (self.total + number) % DIGEST_MODULUS


@dataclass(frozen=True, slots=True)
class Fill:
    """A key the rebuild derived that the package does not list: a FIT route fill
    (``FILL_TABLES``) or an hour proven empty from raw rows (``HOUR_TABLES``)."""

    table: str
    key: Mapping[str, Any]
    method: str
    hashed: int
    readiness: str = "recorded"


@dataclass(slots=True)
class FillObserver:
    """Collects the rebuilt keys of ``FILL_TABLES``, and the hour keys named in ``hours``,
    with their semantic hashes."""

    keys: list[Fill] = field(default_factory=list)
    hours: Mapping[str, frozenset[str]] = field(default_factory=dict)
    found: list[Fill] = field(default_factory=list)
    # Whether the package lists a coverage (key, method): every effective rebuilt coverage
    # hour needs its own line. Retired hours outside the digest are the only surplus allowed.
    covered: Callable[[Mapping[str, Any], str], bool] | None = None
    # Effective rebuilt coverage hours the package does not list: each must equal the raw
    # fallback (an archive exported before its first fill), else ``rebuild_keys``.
    unlisted: list[Fill] = field(default_factory=list)
    # Count and sum of ``coverage_key_number`` over every effective rebuilt coverage hour:
    # the set must equal the hours the raw records fill (``EffectiveKeys``).
    effective: "EffectiveKeys" = field(default_factory=lambda: EffectiveKeys())
    # Ready cache hours and days, compared with raw at the readers' level afterwards.
    ready: ReadyKeys = field(default_factory=ReadyKeys)

    def __call__(self, table: str, key: Mapping[str, Any], proof: Any, hashed: int) -> None:
        if proof.readiness == "ready" and (table in RAW_CHECKED or table == "derived_days"):
            self.ready.add(table, key, proof.method, hashed)
        if table == "coverage_hours":
            self.effective.add(str(key.get("data_type")), str(key.get("bucket")))
        if table == "coverage_hours" and self.covered is not None:
            if not self.covered(key, proof.method):
                self.unlisted.append(Fill(table, key, proof.method, hashed, proof.readiness))
                return
        if table in FILL_TABLES:
            self.keys.append(Fill(table, key, proof.method, hashed))
        elif key.get("bucket") in self.hours.get(table, ()):
            self.found.append(Fill(table, key, proof.method, hashed, proof.readiness))

    def fills(self, source: ProofLedger) -> list[Fill]:
        return [
            item
            for item in self.keys
            if key_hash(item.table, item.key, item.method) not in source.listed.get(item.table, ())
        ]


def without_fills(target: ProofLedger, fills: Iterable[Fill]) -> ProofLedger:
    """The target's proofs with verified fills taken out: what must equal the package's.
    Every key the package lists keeps its value check; a fill only ever adds a key."""
    adjusted = ProofLedger(
        Counter(target.lines),
        {name: Counter(counts) for name, counts in target.readiness.items()},
        {name: Counter(counts) for name, counts in target.limitations.items()},
        {name: Counter(counts) for name, counts in target.methods.items()},
        dict(target.digests),
        set(target.versions),
        dict(target.keysets),
        dict(target.labelled),
    )
    for item in fills:
        count, digest = adjusted.digests[item.table]
        value = (int(digest, 16) - item.hashed) % DIGEST_MODULUS
        adjusted.digests[item.table] = (count - 1, f"{value:064x}")
        adjusted.lines[item.table] -= 1
        adjusted.readiness[item.table][item.readiness] -= 1
        adjusted.methods[item.table][item.method] -= 1
        for sums, label in ((adjusted.keysets, None), (adjusted.labelled, item.readiness)):
            sums[item.table] = (
                sums[item.table] - key_hash(item.table, item.key, item.method, label)
            ) % DIGEST_MODULUS
    for counts in (*adjusted.readiness.values(), *adjusted.methods.values()):
        for name in [name for name, value in counts.items() if not value]:
            del counts[name]
    return adjusted


def confirm_refreshes(
    outcomes: Mapping[str, TableOutcome],
    forced: Mapping[str, set[str]] | None,
    settled: Mapping[str, set[str]],
) -> Mapping[str, TableOutcome]:
    """Split each table's refreshes into confirmed and unverified ones, key by key.

    A refresh is confirmed only for a key whose stale label the packaged row or the restored
    evidence forces (``forced``, from the snapshot check; retired coverage hours excluded)
    and that turned ready: a key still read raw by design (``settled``) did not. Without
    derived snapshots none can be confirmed. Any other transition stays unverified."""
    confirmed = {}
    for table, outcome in outcomes.items():
        turned = (forced or {}).get(table, set()) - settled.get(table, set())
        refreshed = min(outcome.refreshed, len(turned))
        confirmed[table] = replace(
            outcome,
            refreshed=refreshed,
            refreshed_unverified=outcome.refreshed - refreshed,
        )
    return MappingProxyType(confirmed)


def account_labels(
    outcomes: Mapping[str, TableOutcome],
    source: ProofLedger,
    forced: Mapping[str, set[str]] | None,
    settled: Mapping[str, set[str]],
) -> Mapping[str, TableOutcome]:
    """Count, per cache table, the package's readiness labels the rebuild did not establish,
    and the lines no row or rebuilt key backs.

    A label is established when the packaged row fixes it (with derived snapshots: every day,
    and every hour packet retained for its method) or the restored records force it (a stale
    hour whose packet the row shows unusable, a stale coverage hour with an unresolved cell,
    and, in both package modes, a step hour an unpacked row reaches, read raw by design).
    Every other cache label depends on projection state no package carries, so without derived
    snapshots every cache label is unverified except those step hours. A label edit the
    exporter's vocabulary makes impossible is refused when the lines are read; a key or method
    edit is refused by the key sums, the coverage line match or the snapshot check, except on
    a line no row or rebuilt key backs, which is counted in ``lines_unverified``.

    Threat model: this protects against accidents. A package whose rows or
    proof lines were rewritten together with its checksums and manifest digest cannot be told
    apart from a consistent one; only the owner's separately kept manifest digest establishes
    authenticity."""
    accounted = {}
    for table, outcome in outcomes.items():
        if forced is None and (table in DICTIONARIES or table == "coverage_hours"):
            # Without derived snapshots no packaged cell or dictionary row backs a line the
            # comparison cannot match: every dictionary line and every coverage line outside
            # the digest (a retired hour) is unverified.
            surplus = outcome.physical_only[0]
            outcome = replace(outcome, lines_unverified=surplus)
        if forced is None and table in RAW_BY_DESIGN:
            outcome = replace(outcome, shorter_reads_unverified=len(settled.get(table, ())))
        if table not in CACHE_LABELS:
            accounted[table] = outcome
            continue
        if table == "derived_days" and forced is not None:
            established = source.lines.get(table, 0)
        else:
            established = len((forced or {}).get(table, set()) | settled.get(table, set()))
            if forced is not None:  # a retained packet's label follows from its row's method
                established += source.readiness.get(table, Counter()).get("retained", 0)
        unverified = max(0, source.lines.get(table, 0) - established)
        accounted[table] = replace(outcome, labels_unverified=unverified)
    return MappingProxyType(accounted)


def ledger_from_lines(lines: Iterable[tuple[str, Mapping[str, object]]]) -> ProofLedger:
    ledger = ProofLedger()
    for member, line in lines:
        ledger.add(member, line)
    return ledger


async def ledger_from_rows(
    rows: AsyncIterator[tuple[str, EncodedRow]],
    on_stale: Callable[[str, Mapping], Awaitable[None]] | None = None,
) -> ProofLedger:
    """A target ledger; ``on_stale`` sees each key of a ``RAW_BY_DESIGN`` table read through
    the fallback as it is read, so no list of them is kept."""
    ledger = ProofLedger(keep_hours=False)
    async for member, row in rows:
        line = await encoded_object(row)
        ledger.add(member, line)
        if (
            on_stale is not None
            and member == REBUILD_KEYS
            and line["table"] in RAW_BY_DESIGN
            and line["source_readiness"] == "stale"
        ):
            await on_stale(line["table"], line["key"])
    return ledger
