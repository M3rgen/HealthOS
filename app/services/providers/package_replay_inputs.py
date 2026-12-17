"""Reconstruct data-only replay inputs from host-owned normalized rows."""

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import (
    JSON,
    Integer,
    NotNullable,
    Numeric,
    Select,
    Table,
    Text,
    and_,
    func,
    literal_column,
    select,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.types import TypeEngine

from app.core.plugin_sdk import resolve_source_binding
from app.core.plugin_types import ArchivedRecord, ProjectionKind, ProjectionOutput, ProjectionValues
from app.core.plugin_validation import PROJECTION_UNITS, SLEEP_NUMBERS, validate_projection_output
from app.core.timeutil import as_utc
from app.db.base import Base
from app.db.dialect import database
from app.models.coverage_projection import CoverageHour
from app.models.derived import DerivedDay
from app.models.health import HeartRate, Steps
from app.models.heart_projection import HeartHour, HeartProjectionState
from app.models.state import RawHealthData
from app.models.step_projection import StepHour, packable
from app.services.archive import (
    ByteSource,
    CacheProof,
    JsonText,
    RebuildContractError,
    ReplayAdapters,
    ReplayInputUnavailable,
    array_items,
    json_digest,
    value_digest,
)
from app.services.readers import DashboardSources

from .demo_archive import sample_identity
from .demo_data import SEED, TABLES, generate
from .plugin_projection import TARGETS, projected_fields
from .plugin_sources import normalized_key

_SAMPLE_TABLES = {model.__tablename__: model for model in TABLES}
_EXERCISE = ("exercise_type", "duration_seconds", "calories_kcal", "distance_meters")
_RESTORED_SEPARATELY = frozenset(
    {"id", "created_at", "updated_at", "is_quarantined", "quarantine_reason"}
)


def _number(value: object) -> object:
    if isinstance(value, Decimal) and value.is_finite():
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def _value_input(kind: ProjectionKind, row: Mapping[str, Any], value_column: str | None):
    values: dict[str, Any] = {}
    if value_column is not None:
        value = row[value_column]
        if kind != "heart_rate_variability" or value is not None:
            values.update(value=value, unit=PROJECTION_UNITS.get(kind))
    if kind == "scalar_metrics":
        values.update(unit=row["unit"], metric_type=row["data_type"], attributes=row["attributes"])
    elif kind in {"vo2_max", "temperature", "respiratory_rate"}:
        values["metric_type"] = row["metric_type"]
    elif kind == "heart_rate_variability" and row["metrics"]:
        values["metrics"] = row["metrics"]
    elif kind == "sleep_sessions":
        values.update((name, row[name]) for name in SLEEP_NUMBERS)
    elif kind == "exercise_sessions":
        values.update((name, row[name]) for name in _EXERCISE if row[name] is not None)
    return values


def _projection_values(kind: ProjectionKind, row: Mapping[str, Any], extra: Mapping[str, Any]):
    _, value_column = TARGETS[kind]
    values = _value_input(kind, row, value_column)
    values["start_time"] = as_utc(row["start_time"] if "start_time" in row else row["timestamp"])
    end = row.get("end_time")
    if "end_time" in extra:
        end = datetime.fromisoformat(extra["end_time"])
    if end is not None:
        values["end_time"] = as_utc(end)
    values.update((key, val) for key, val in extra.items() if key != "end_time")
    return cast(ProjectionValues, {key: _number(val) for key, val in values.items()})


def _as_decimal(value: object) -> Decimal | None:
    if type(value) in (int, float, Decimal):
        return Decimal(str(value))
    return None


def same_value(column: TypeEngine[Any] | None, expected: object, stored: object) -> bool:
    """Typed equality, where Python's would take ``1 == True == 1.0``.

    JSON values compare by their semantic digest (``true`` is not ``1``); a boolean equals only
    a boolean; numbers of a numeric column compare as decimals (``1``, ``1.0`` and
    ``Decimal("1.0")`` stay equal); instants compare in UTC."""
    if expected is None or stored is None:
        return expected is None and stored is None
    if isinstance(column, JSON):
        try:
            return value_digest(expected) == value_digest(stored)
        except (KeyError, TypeError, ValueError):
            return False
    if isinstance(expected, bool) or isinstance(stored, bool):
        return type(expected) is bool and type(stored) is bool and expected == stored
    if isinstance(column, (Numeric, Integer)):
        left, right = _as_decimal(expected), _as_decimal(stored)
        return left is not None and left == right
    if isinstance(expected, datetime) or isinstance(stored, datetime):
        return (
            isinstance(expected, datetime)
            and isinstance(stored, datetime)
            and as_utc(expected) == as_utc(stored)
        )
    return type(expected) is type(stored) and expected == stored


def same_json(expected: object, stored: object) -> bool:
    """Two JSON documents by their semantic digest (``same_value`` for a JSON column)."""
    return same_value(JSON(), expected, stored)


def _matches(table: Table, expected: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    for key in row.keys() - _RESTORED_SEPARATELY:
        column = table.c[key].type if key in table.c else None
        if not same_value(column, expected.get(key), row[key]):
            return False
    return True


def projection_input(
    ledger: Mapping[str, Any], row: Mapping[str, Any], receipt: ArchivedRecord
) -> dict[str, object]:
    """Bind the output to the archived version even if a newer receipt now wins."""
    kind = cast(ProjectionKind, ledger["kind"])
    binding = resolve_source_binding(ledger["plugin_id"])
    key = ledger["output_key"]
    legacy = receipt["record_id"].startswith("legacy:")
    source_record_id = ledger["source_record_id"]
    if (
        binding.provider != ledger["provider"]
        or binding.source_code != ledger["source_code"]
        or normalized_key(binding, key) != ledger["normalized_key"]
        or (not legacy and receipt["record_id"] != source_record_id)
    ):
        raise ReplayInputUnavailable("plugin_binding")
    try:
        values = _projection_values(kind, row, ledger["extra_fields"])
        output = ProjectionOutput(kind, key, receipt["record_id"], values)
        validate_projection_output(output)
        fields, extra = projected_fields(output, receipt)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        raise ReplayInputUnavailable("plugin_projection_values") from None
    fields.update(
        provider=binding.provider,
        source_record_id=source_record_id,
        google_data_point_id=ledger["normalized_key"],
    )
    table = Base.metadata.tables[kind]
    if not same_json(extra, ledger["extra_fields"]) or not _matches(table, fields, row):
        raise ReplayInputUnavailable("plugin_projection_roundtrip")
    recipe = {
        "plugin_id": binding.plugin_id,
        "provider": binding.provider,
        "source_code": binding.source_code,
        "channel": ledger["channel"],
        "raw_kind": receipt["kind"],
        "source_key": receipt["key"],
        "content_hash": receipt["content_hash"],
        "normalized_key": ledger["normalized_key"],
        "kind": kind,
        "key": key,
        "record_id": output.record_id,
        "values": {
            name: value.isoformat(timespec="microseconds") if isinstance(value, datetime) else value
            for name, value in values.items()
        },
    }
    if legacy:
        recipe["legacy_labels"] = {
            "source_record_id": source_record_id,
            "source_timezone": row["source_timezone"],
            "device": row["device"],
        }
    return recipe


def _sample_at(
    model: type[Base], day: date, zone: ZoneInfo, cutoff: datetime, key: str
) -> dict[str, Any] | None:
    rows = generate(day, zone, cutoff, days=1, seed=SEED).rows.get(model, ())
    return next((row for row in rows if row["google_data_point_id"] == key), None)


def sample_recipe(table: str, row: Mapping[str, Any]) -> dict[str, object]:
    try:
        model = _SAMPLE_TABLES[table]
        zone = ZoneInfo(row["source_timezone"])
        day = datetime.fromisoformat(row["source_record_id"].split(":", 1)[1]).date()
        cutoff = as_utc(row["created_at"])
        key = row["google_data_point_id"]
        if sample_identity(key, cutoff) != row["id"]:
            raise ReplayInputUnavailable("sample_clock_unavailable")
        expected = _sample_at(model, day, zone, cutoff, key)
    except ReplayInputUnavailable:
        raise
    except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
        raise ReplayInputUnavailable("sample_generator") from None
    if expected is None or not _matches(Base.metadata.tables[table], expected, row):
        raise ReplayInputUnavailable("sample_roundtrip")
    return {
        "generator": "demo/1",
        "seed": SEED,
        "timezone": zone.key,
        "first_day": day.isoformat(),
        "last_day": day.isoformat(),
        "as_of": cutoff.isoformat(timespec="microseconds"),
        "table": table,
        "key": {"provider": row["provider"], "google_data_point_id": key},
        "row_id": str(row["id"]),
    }


@dataclass(frozen=True, slots=True)
class CacheReaders:
    day_method: str
    canonical_day: Callable[[AsyncSession, date, str], Awaitable[dict]]
    day_error_reason: str
    heart_method: str
    unpack_heart: Callable[[HeartHour, datetime, datetime], list | None]
    heart_sample: Callable[[object, datetime, dict], list | None]
    step_method: str
    step_entries: Callable[[datetime, datetime], Select]
    step_gate: Callable[[datetime, datetime, datetime, datetime], Select]
    coverage_gate: Callable[[str, datetime, datetime], Select]
    coverage_contents: Callable[
        [str, list[tuple[datetime | None, datetime | None]]],
        Select[Any, Any, str, datetime | None, int, int, int, int],
    ]
    # Whether an unpacked step row reaches a window (the gate's evidence-only probe).
    step_unpacked: Callable[[datetime, datetime], Select] | None = None


_LAST_INSTANT = datetime.max.replace(tzinfo=UTC)


def hour_stop(start: datetime) -> datetime:
    """An hour's exclusive end, bounded as the fills bound it: the year-9999 hour ends at
    the largest datetime (``heart_maintenance._after``, ``step_maintenance._shift``)."""
    try:
        return start + timedelta(hours=1)
    except OverflowError:
        return _LAST_INSTANT


def _hour_window(row: Mapping[str, Any]) -> tuple[datetime, datetime]:
    start = as_utc(row["bucket"])
    return start, hour_stop(start)


async def _day_outcome(session: AsyncSession, row: Mapping[str, Any]) -> str:
    if row["result"] is None or getattr(row["result"], "data", None) == b"null":
        return "stale"
    if row["built_revision"] != row["revision"]:
        return "stale"
    result = DerivedDay.__table__.c.result
    failed = await session.scalar(
        select(database(session).archive_json_key(result, "build_error")).where(
            DerivedDay.day == row["day"],
            DerivedDay.timezone == row["timezone"],
            DerivedDay.method == row["method"],
        )
    )
    return "error" if failed else "ready"


def _has_key(value: object, key: str) -> bool:
    """PostgreSQL's ``jsonb ? key``, the exporter's build-error probe, on a decoded value."""
    if isinstance(value, dict):
        return key in value
    if isinstance(value, list):
        return any(item == key for item in value)
    return value == key


def packaged_day_outcome(row: Mapping[str, Any]) -> str:
    """The readiness ``_day_outcome`` gives a day row, read from the row itself (a packaged
    snapshot row, which is not in the database it is proven on)."""
    result = row["result"]
    if result is None or getattr(result, "data", None) == b"null":
        return "stale"
    if row["built_revision"] != row["revision"]:
        return "stale"
    return "error" if _has_key(json.loads(result.data), "build_error") else "ready"


async def _day_proof(
    session: AsyncSession,
    row: Mapping[str, Any],
    readers: CacheReaders,
    outcome: str | None = None,
) -> CacheProof:
    windows = {
        name: as_utc(row[name]).isoformat(timespec="microseconds")
        for name in ("window_start", "window_stop", "civil_start", "civil_stop")
    }
    method = row["method"]
    if method != readers.day_method:
        result = await json_digest(row["result"]) if row["result"] is not None else None
        return CacheProof(
            method, "retained", windows | {"result_sha256": result}, "derived_day_method"
        )
    state = outcome or await _day_outcome(session, row)
    if state == "error":
        return CacheProof(
            method,
            "error",
            windows
            | {"state": "error", "reason_codes": [readers.day_error_reason], "result": None},
            "derived_day_error",
        )
    if state == "ready":
        return CacheProof(
            method, "ready", windows | {"result_sha256": await json_digest(row["result"])}
        )
    try:
        fallback = await readers.canonical_day(session, row["day"], row["timezone"])
    except (ValueError, KeyError, OverflowError):
        result = await json_digest(row["result"]) if row["result"] is not None else None
        return CacheProof(
            method, "retained", windows | {"result_sha256": result}, "derived_day_fallback"
        )
    return CacheProof(method, "stale", windows | {"result_sha256": value_digest(fallback).hex()})


def heart_fallback_rows(start: datetime, stop: datetime) -> Select:
    """The heart reader's raw fallback rows of ``[start, stop)``: (raw id, time, document)
    of every eligible normalized pulse, in the reader's order."""
    raw = aliased(RawHealthData)
    return (
        select(raw.id, NotNullable(raw.source_start_time), raw.raw_json)
        .select_from(HeartRate)
        .join(
            raw,
            and_(
                raw.data_type == "heart-rate",
                raw.google_data_point_id == HeartRate.google_data_point_id,
            ),
        )
        .where(
            raw.source_start_time >= start,
            raw.source_start_time < stop,
            HeartRate.is_quarantined.is_(False),
            DashboardSources().normalized(HeartRate, "heart-rate"),
        )
        .order_by(raw.source_start_time, raw.id)
    )


async def _heart_fallback_digest(
    session: AsyncSession, start: datetime, stop: datetime, readers: CacheReaders
) -> str:
    statement = heart_fallback_rows(start, stop)
    rows = await session.stream(statement.execution_options(yield_per=1))
    digest = hashlib.sha256(b"a")
    try:
        async for identifier, source_time, body in rows:
            if entry := readers.heart_sample(identifier, as_utc(source_time), body):
                digest.update(value_digest(entry))
    finally:
        await rows.close()
    return digest.hexdigest()


async def _heart_packet_digest(row: Mapping[str, Any], readers: CacheReaders) -> str | None:
    start, stop = _hour_window(row)
    digest = hashlib.sha256(b"[")
    semantic = hashlib.sha256(b"a")
    separator = b""
    try:
        async with aclosing(array_items(row["samples"], exact=False)) as samples:
            async for entry in samples:
                encoded = json.dumps(
                    entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True
                ).encode()
                packet = HeartHour(
                    bucket=start,
                    method=row["method"],
                    revision=row["revision"],
                    built_revision=row["built_revision"],
                    samples=[entry],
                    digest=hashlib.sha256(b"[" + encoded + b"]").hexdigest(),
                )
                if readers.unpack_heart(packet, start, stop) is None:
                    return None
                digest.update(separator + encoded)
                semantic.update(value_digest(entry))
                separator = b","
    except (TypeError, ValueError, OverflowError):
        return None
    digest.update(b"]")
    return semantic.hexdigest() if digest.hexdigest() == row["digest"] else None


async def _heart_proof(
    session: AsyncSession,
    row: Mapping[str, Any],
    readers: CacheReaders,
    ready: bool | None = None,
) -> CacheProof:
    start, stop = _hour_window(row)
    if row["method"] not in (None, readers.heart_method):
        return await _retained_packet(row, "heart_packet_method")
    if ready is None:
        ready = await session.scalar(
            select(HeartProjectionState.ready).where(HeartProjectionState.id == 1)
        )
    if (
        ready
        and row["method"] == readers.heart_method
        and row["built_revision"] == row["revision"]
        and row["samples"] is not None
        and row["digest"] is not None
        and (digest := await _heart_packet_digest(row, readers)) is not None
    ):
        return CacheProof(readers.heart_method, "ready", {"digest": digest})
    digest = await _heart_fallback_digest(session, start, stop, readers)
    return CacheProof(readers.heart_method, "stale", {"digest": digest})


async def unpacked_steps_digest(session: AsyncSession, start: datetime, stop: datetime) -> str:
    raw = aliased(RawHealthData)
    statement = (
        select(raw.id, raw.payload_hash)
        .select_from(Steps)
        .join(
            raw,
            and_(raw.data_type == "steps", raw.google_data_point_id == Steps.google_data_point_id),
        )
        .where(
            raw.source_start_time < stop,
            raw.source_end_time > start,
            ~packable(raw.source_start_time, raw.source_end_time),
            Steps.is_quarantined.is_(False),
            DashboardSources().normalized(Steps, "steps"),
        )
        .order_by(raw.id)
    )
    rows = await session.stream(statement.execution_options(yield_per=1000))
    digest = hashlib.sha256()
    try:
        async for identifier, payload_hash in rows:
            digest.update(
                json.dumps([str(identifier), payload_hash], separators=(",", ":")).encode() + b"\n"
            )
    finally:
        await rows.close()
    return digest.hexdigest()


async def _retained_packet(row: Mapping[str, Any], reason: str) -> CacheProof:
    samples = await json_digest(row["samples"]) if row["samples"] is not None else None
    return CacheProof(
        row["method"],
        "retained",
        {"samples_sha256": samples, "digest": row["digest"]},
        reason,
    )


async def _step_packet_digest(
    session: AsyncSession, row: Mapping[str, Any], readers: CacheReaders
) -> str | None:
    start, stop = _hour_window(row)
    gate = readers.step_gate(start, stop, start, stop)
    status = (
        await session.execute(
            gate.with_only_columns(gate.selected_columns.ok, gate.selected_columns.intact)
        )
    ).one()
    if not status.ok or not status.intact or row["samples"] is None:
        return None
    return await _step_samples_digest(row["samples"])


async def _step_samples_digest(samples: Any) -> str | None:
    """The semantic digest of a step packet's ordered entries, or None if one is malformed."""
    digest = hashlib.sha256(b"a")
    try:
        async with aclosing(array_items(samples)) as entries:
            async for entry in entries:
                _, _, left, right, _ = entry
                datetime.fromisoformat(left)
                datetime.fromisoformat(right)
                digest.update(value_digest(entry))
    except (TypeError, ValueError):
        return None
    return digest.hexdigest()


async def step_packet_matches_raw(
    session: AsyncSession, start: datetime, readers: CacheReaders
) -> bool:
    """Whether the hour's packet holds exactly, in order, the entries the readers derive from
    the raw rows (no packet: none). A packet the gate refuses for the full hour can still serve
    a shorter window, so its content is checked on its own.

    The packet is read in slices (a ``ByteSource``), as the exporter reads a wide value:
    one entry at a time is decoded, so memory is bounded by the largest entry, not the packet.
    """
    stop = hour_stop(start)
    data = func.convert_to(sql_cast(StepHour.samples, Text), literal_column("'UTF8'"))
    size = await session.scalar(select(func.octet_length(data)).where(StepHour.bucket == start))
    if size is None:
        packed = hashlib.sha256(b"a").hexdigest()
    else:

        async def read(offset: int, length: int) -> bytes:
            piece = select(func.substr(data, offset + 1, length)).where(StepHour.bucket == start)
            return bytes(await session.scalar(piece) or b"")

        packed = await _step_samples_digest(ByteSource(size, read))
    return packed == await _step_entries_digest(session, start, stop, readers)


async def _step_entries_digest(
    session: AsyncSession, start: datetime, stop: datetime, readers: CacheReaders
) -> str:
    digest = hashlib.sha256(b"a")
    rows = await session.stream_scalars(
        readers.step_entries(start, stop).execution_options(yield_per=1)
    )
    try:
        async for entry in rows:
            digest.update(value_digest(json.loads(entry, parse_float=Decimal)))
    finally:
        await rows.close()
    return digest.hexdigest()


async def _step_proof(
    session: AsyncSession, row: Mapping[str, Any], readers: CacheReaders
) -> CacheProof:
    start, stop = _hour_window(row)
    if row["method"] not in (None, readers.step_method):
        return await _retained_packet(row, "step_packet_method")
    if (digest := await _step_packet_digest(session, row, readers)) is not None:
        return CacheProof(
            readers.step_method,
            "ready",
            {"digest": digest, "unpacked_digest": NO_UNPACKED_STEPS},
        )
    return CacheProof(
        readers.step_method,
        "stale",
        {
            "digest": await _step_entries_digest(session, start, stop, readers),
            "unpacked_digest": await unpacked_steps_digest(session, start, stop),
        },
    )


_COVERAGE_COUNTS = ("counted", "quarantined", "source_deleted", "superseded")


async def _coverage_digest(rows: AsyncIterator, *, fallback: bool):
    digest = hashlib.sha256()
    count = 0
    async for cell in rows:
        counts = {name: cell[name] for name in _COVERAGE_COUNTS}
        if not any(counts.values()):
            continue  # Retired zero cells belong to the physical index, not the reader result.
        start = cell["first_counted"]
        source = cell["source"]
        if source is not None:
            source = json.loads(source, parse_float=Decimal)
        digest.update(
            value_digest(
                counts
                | {
                    "source_digest": cell["digest" if fallback else "source_digest"],
                    "source": source,
                    "first_counted": as_utc(start).isoformat(timespec="microseconds")
                    if start is not None
                    else None,
                }
            )
        )
        count += 1
    return {"source_count": count, "sources_sha256": digest.hexdigest()}


async def _coverage_physical(session: AsyncSession, data_type: str, start: datetime):
    statement = (
        select(CoverageHour.source_digest)
        .where(CoverageHour.data_type == data_type, CoverageHour.bucket == start)
        .order_by(CoverageHour.source_digest)
    )
    rows = await session.stream_scalars(statement.execution_options(yield_per=100))
    digest = hashlib.sha256()
    count = 0
    try:
        async for identifier in rows:
            digest.update(value_digest(identifier))
            count += 1
    finally:
        await rows.close()
    return {"source_count": count, "sources_sha256": digest.hexdigest()}


async def _coverage_proof(
    session: AsyncSession, row: Mapping[str, Any], readers: CacheReaders
) -> CacheProof:
    start, stop = _hour_window(row)
    data_type = row["data_type"]
    gate = readers.coverage_gate(data_type, start, stop).subquery()
    rejected = (~gate.c.ok) | (~gate.c.has_source & (gate.c.counted > 0))
    stale = bool(await session.scalar(select(1).where(rejected).limit(1)))
    if stale:
        contents = readers.coverage_contents(data_type, [(start, stop)]).subquery()
        statement = select(contents).order_by(contents.c.digest)
    else:
        fields = [column for column in gate.c if column.name != "source"]
        statement = select(*fields, sql_cast(gate.c.source, Text).label("source")).order_by(
            gate.c.source_digest
        )
    rows = await session.stream(statement.execution_options(yield_per=1))
    try:
        values = await _coverage_digest(rows.mappings(), fallback=stale)
    finally:
        await rows.close()
    return CacheProof(
        "google-coverage/1",
        "stale" if stale else "ready",
        values,
        physical=await _coverage_physical(session, data_type, start),
    )


async def cache_proof(
    session: AsyncSession, table: str, row: Mapping[str, Any], *, readers: CacheReaders
) -> CacheProof:
    return await _CACHE_ADAPTERS[table](session, row, readers)


async def cache_limitation(
    session: AsyncSession, table: str, row: Mapping[str, Any], *, readers: CacheReaders
) -> str | None:
    if table == "derived_days":
        if row["method"] != readers.day_method:
            return "derived_day_method"
        state = await _day_outcome(session, row)
        if state == "error":
            return "derived_day_error"
        if state == "stale":
            try:
                await readers.canonical_day(session, row["day"], row["timezone"])
            except (ValueError, KeyError, OverflowError):
                return "derived_day_fallback"
    if table == "google_heart_hours" and row["method"] not in (None, readers.heart_method):
        return "heart_packet_method"
    if table == "google_step_hours" and row["method"] not in (None, readers.step_method):
        return "step_packet_method"
    return None


_EMPTY_ENTRIES = hashlib.sha256(b"a").hexdigest()


async def raw_hour(
    session: AsyncSession, table: str, start: datetime, readers: CacheReaders
) -> tuple[CacheProof, bool]:
    """The proof the readers' raw fallback gives an hour (what a correct packet or cell set
    for it must also give), and whether the raw rows leave the hour empty."""
    stop = hour_stop(start)
    if table == "google_heart_hours":
        digest = await _heart_fallback_digest(session, start, stop, readers)
        proof = CacheProof(readers.heart_method, "stale", {"digest": digest})
        return proof, digest == _EMPTY_ENTRIES
    if table == "google_step_hours":
        entries = await _step_entries_digest(session, start, stop, readers)
        unpacked = await unpacked_steps_digest(session, start, stop)
        values = {"digest": entries, "unpacked_digest": unpacked}
        proof = CacheProof(readers.step_method, "stale", values)
        return proof, (entries, unpacked) == (_EMPTY_ENTRIES, NO_UNPACKED_STEPS)
    raise RebuildContractError("raw_hour / Ham saat")


async def raw_coverage_hour(
    session: AsyncSession, data_type: str, start: datetime, readers: CacheReaders
) -> CacheProof:
    """A coverage hour's proof through the readers' raw fallback, as for a stale hour."""
    stop = hour_stop(start)
    contents = readers.coverage_contents(data_type, [(start, stop)]).subquery()
    rows = await session.stream(
        select(contents).order_by(contents.c.digest).execution_options(yield_per=1)
    )
    try:
        values = await _coverage_digest(rows.mappings(), fallback=True)
    finally:
        await rows.close()
    return CacheProof("google-coverage/1", "stale", values)


def jsonb_text(compact: bytes) -> bytes:
    """PostgreSQL's jsonb output for a document the package writer compacted: the writer only
    removed the space jsonb prints after each separator, never touching a string."""
    output = bytearray()
    quoted = escaped = False
    for byte in compact:
        output.append(byte)
        if quoted:
            quoted = escaped or byte != 0x22
            escaped = not escaped and byte == 0x5C
        elif byte == 0x22:
            quoted = True
        elif byte in (0x2C, 0x3A):
            output.append(0x20)
    return bytes(output)


@dataclass(slots=True)
class SnapshotContext:
    """What the package's own lines say about projection state it does not carry.

    ``ready_from``: per hour table, the earliest hour a line labels ready (a fill cursor only
    moves back in time, and a ready hour needs the projection ready), or None if no line
    does. ``forced``: per table, the keys whose stale label the row or the restored evidence
    forces, retired coverage hours (outside the digest) included: these labels are
    established. ``retired``: the stale keys with no effective key on any side, so no
    transition (``transitions`` leaves them out); ``unforced`` counts the stale labels only
    the missing projection state could explain."""

    ready_from: Mapping[str, str]
    forced: dict[str, set[str]] = field(default_factory=dict)
    retired: dict[str, set[str]] = field(default_factory=dict)
    unforced: dict[str, int] = field(default_factory=dict)

    def stale(
        self, table: str, key: Mapping[str, Any], *, forced: bool, effective: bool = True
    ) -> None:
        name = json.dumps(key, sort_keys=True)
        if not effective:
            self.retired.setdefault(table, set()).add(name)
        if forced:
            self.forced.setdefault(table, set()).add(name)
        else:
            self.unforced[table] = self.unforced.get(table, 0) + 1

    def transitions(self) -> dict[str, set[str]]:
        """The forced stale keys that exist on the candidate: the refreshes that can be
        confirmed."""
        return {table: keys - self.retired.get(table, set()) for table, keys in self.forced.items()}


def _hour_key(row: Mapping[str, Any]) -> dict[str, str]:
    return {"bucket": as_utc(row["bucket"]).isoformat(timespec="microseconds")}


async def _snapshot_heart(
    session: AsyncSession, row: Mapping[str, Any], readers: CacheReaders, context: SnapshotContext
) -> CacheProof:
    ready = "google_heart_hours" in context.ready_from
    proof = await _heart_proof(session, row, readers, ready)
    if proof.readiness == "stale":
        # Forced when the projection was ready, or when the packet itself is not usable.
        forced = ready or (await _heart_proof(session, row, readers, True)).readiness == "stale"
        context.stale("google_heart_hours", _hour_key(row), forced=forced)
    return proof


async def _snapshot_step(
    session: AsyncSession, row: Mapping[str, Any], readers: CacheReaders, context: SnapshotContext
) -> CacheProof:
    start, stop = _hour_window(row)
    if row["method"] not in (None, readers.step_method):
        return await _retained_packet(row, "step_packet_method")
    samples, digest = row["samples"], row["digest"]
    current = (
        row["method"] == readers.step_method
        and row["built_revision"] == row["revision"]
        and isinstance(samples, JsonText)
        and digest == hashlib.sha256(jsonb_text(samples.data)).hexdigest()
    )
    if readers.step_unpacked is None:
        raise RebuildContractError("snapshot_cache / Anlık görüntü önbelleği")
    unpacked = bool(await session.scalar(readers.step_unpacked(start, stop)))
    since = context.ready_from.get("google_step_hours")
    filled = since is not None and as_utc(row["bucket"]).isoformat(timespec="microseconds") >= since
    if current and filled and not unpacked:
        if (packed := await _step_samples_digest(samples)) is not None:
            return CacheProof(
                readers.step_method,
                "ready",
                {"digest": packed, "unpacked_digest": NO_UNPACKED_STEPS},
            )
    if current and unpacked:
        # The full hour reads raw, but a shorter window passes the gate and reads this packet
        # once the fill reaches it (which no line need show): a current packet must hold
        # exactly the entries the raw rows give, or the package contradicts them.
        packed = await _step_samples_digest(samples)
        if packed != await _step_entries_digest(session, start, stop, readers):
            return CacheProof(readers.step_method, "stale", {"packet_contradicts_raw": True})
    context.stale("google_step_hours", _hour_key(row), forced=not current or unpacked)
    return CacheProof(
        readers.step_method,
        "stale",
        {
            "digest": await _step_entries_digest(session, start, stop, readers),
            "unpacked_digest": await unpacked_steps_digest(session, start, stop),
        },
    )


async def _snapshot_coverage(
    session: AsyncSession, row: Mapping[str, Any], readers: CacheReaders, context: SnapshotContext
) -> CacheProof:
    """A coverage hour from its packaged cells, each resolved through the packaged
    dictionary: the line's label decides between the cells and the restored fallback, and
    the cells must support it (a counted cell without a source can only be stale)."""
    start, stop = _hour_window(row)
    cells = row["_cells"]
    # The reader asks whether the dictionary holds the digest; a held entry whose source is
    # SQL NULL or JSON null still resolves.
    unresolved = any(cell["counted"] and not cell["has_source"] for cell in cells)
    physical = hashlib.sha256()
    for cell in cells:
        physical.update(value_digest(cell["source_digest"]))
    counted = {"source_count": len(cells), "sources_sha256": physical.hexdigest()}
    if row["_label"] == "ready" and not unresolved:

        async def resolved():
            for cell in cells:
                yield cell

        values = await _coverage_digest(resolved(), fallback=False)
        return CacheProof("google-coverage/1", "ready", values, physical=counted)
    contents = readers.coverage_contents(row["data_type"], [(start, stop)]).subquery()
    rows = await session.stream(
        select(contents).order_by(contents.c.digest).execution_options(yield_per=1)
    )
    try:
        values = await _coverage_digest(rows.mappings(), fallback=True)
    finally:
        await rows.close()
    # Stale is forced by an unresolved counted cell or by no cell at all (a ready hour read
    # its cells, so it has one). A retired hour (no effective cell) is outside the digest:
    # its label is still established, but it is no transition.
    key = {"data_type": row["data_type"], "bucket": _hour_key(row)["bucket"]}
    effective = bool(values["source_count"])
    context.stale("coverage_hours", key, forced=unresolved or not cells, effective=effective)
    return CacheProof("google-coverage/1", "stale", values, physical=counted)


async def snapshot_cache_proof(
    session: AsyncSession, table: str, row: Mapping[str, Any], *, readers: CacheReaders
) -> CacheProof:
    """A packaged cache row's proof, as the exporter proved it at the source.

    A day: readiness from the row. An hour packet: structure, revision, method and checksum
    from the row, the projection's readiness from what the package's lines show of it
    (``SnapshotContext``), an unpacked step row from the restored evidence. A coverage hour:
    its packaged cells through the packaged dictionary. A stale entry is proven through the
    readers' fallback over the restored evidence."""
    context = row.get("_context")
    if table == "derived_days":
        proof = await _day_proof(session, row, readers, packaged_day_outcome(row))
        if proof.readiness == "stale" and isinstance(context, SnapshotContext):
            key = {"day": row["day"].isoformat(), "timezone": row["timezone"]}
            context.stale(table, key | {"method": row["method"]}, forced=True)  # The row.
        return proof
    if not isinstance(context, SnapshotContext):
        raise RebuildContractError("snapshot_cache / Anlık görüntü önbelleği")
    build = _SNAPSHOT_ADAPTERS[table]
    return await build(session, row, readers, context)


def snapshot_adapters(readers: CacheReaders) -> ReplayAdapters:
    return ReplayAdapters(
        projection_input, sample_recipe, partial(snapshot_cache_proof, readers=readers)
    )


def replay_adapters(readers: CacheReaders) -> ReplayAdapters:
    return ReplayAdapters(
        projection_input,
        sample_recipe,
        partial(cache_proof, readers=readers),
        cache_limitation=partial(cache_limitation, readers=readers),
    )


NO_UNPACKED_STEPS = hashlib.sha256().hexdigest()
_SNAPSHOT_ADAPTERS = {
    "google_heart_hours": _snapshot_heart,
    "google_step_hours": _snapshot_step,
    "coverage_hours": _snapshot_coverage,
}
_CACHE_ADAPTERS = {
    "derived_days": _day_proof,
    "google_heart_hours": _heart_proof,
    "google_step_hours": _step_proof,
    "coverage_hours": _coverage_proof,
}
