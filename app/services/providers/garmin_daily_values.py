"""Read daily scalars against committed source signs before SQL/float rounding."""

import json
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException
from enum import Enum
from typing import Any

from sqlalchemy import Select, SQLColumnExpression, String, false, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.daily_operands import Operand
from app.core.daily_validity import eligible_daily
from app.core.normalization import prepare_numeric
from app.core.providers import GARMIN
from app.core.timeutil import as_utc
from app.db.dialect import PostgreSQL, database
from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import HeartRateVariability, OxygenSaturation, RestingHeartRate
from app.services import readers as boundary
from app.services.readers import InputEvidence, projection_id, raw_reference
from app.services.shared import finite_number

from .garmin_daily_input import (
    DailyBindings,
    binding_day,
    daily_input_publication,
    daily_input_rows,
    daily_raw_identity,
    native_origin,
    publication_resolves,
)
from .garmin_daily_numbers import parsed_leaf as _parsed
from .garmin_daily_numbers import resting_choice
from .garmin_versions import current_row

# Read only these source members, never samples, metrics metadata or whole bodies.
SCALARS = {
    "resting_bpm": (
        RestingHeartRate,
        RestingHeartRate.bpm,
        "resting-heart-rate",
        (("daily-summaries", ("heartRate", "restingValue")), ("heart-rate", ("restingHeartRate",))),
    ),
    "hrv_ms": (
        HeartRateVariability,
        HeartRateVariability.rmssd,
        "hrv",
        (("hrv-summaries", ("lastNightAvg",)), ("hrv", ("hrvSummary", "lastNightAvg"))),
    ),
    "spo2": (
        OxygenSaturation,
        OxygenSaturation.spo2,
        "spo2",
        (("spo2", ("averageSpO2",)),),
    ),
}


class _InputState(Enum):
    LEGACY = "legacy"
    PUBLISHED_RESOLVED = "published-resolved"
    PUBLISHED_UNRESOLVED = "published-unresolved"
    UNPUBLISHED_BOUND = "unpublished-bound"


def _input_state(
    publication: str | None,
    inputs: Sequence[tuple[str, tuple[str, ...]]],
    resolved_ids: Sequence[int | None],
) -> _InputState:
    if publication is None:
        if any(identifier is not None for identifier in resolved_ids):
            return _InputState.UNPUBLISHED_BOUND
        return _InputState.LEGACY
    resolved = {
        kind: identifier for (kind, _), identifier in zip(inputs, resolved_ids, strict=True)
    }
    if publication_resolves(publication, resolved):
        return _InputState.PUBLISHED_RESOLVED
    return _InputState.PUBLISHED_UNRESOLVED


def _source_value(metric: str, sources: Sequence[object]) -> tuple[Operand | None, int]:
    # HRV chooses a whole record: a nonempty primary with an unusable
    # average still blocks the alternate.
    if metric == "hrv_ms":
        primary, present, alternate = sources
        if isinstance(present, str) and json.loads(present):
            return _parsed(primary), 0
        return _parsed(alternate), 1
    if metric == "resting_bpm":
        primary, backup = sources
        return resting_choice(_parsed(primary), _parsed(backup))
    return _parsed(sources[0]), 0


def _eligible_bound_scalar(metric: str, source: Operand | None) -> bool:
    if not isinstance(source, Decimal) or not eligible_daily(metric, source):
        return False
    model, column, _, _ = SCALARS[metric]
    fitted = {column.key: source}
    try:
        prepare_numeric(model, fitted)
    except DecimalException:
        return False
    return eligible_daily(metric, fitted[column.key])


def published_projection(source_record_id: SQLColumnExpression[str | None]):
    # The eligibility predicate already requires the newest projection to point to
    # this row when a projection exists. This probe only distinguishes legacy rows.
    return (
        select(GarminDailyProjection.id)
        .where(GarminDailyProjection.source_record_id == source_record_id)
        .exists()
    )


@dataclass(frozen=True)
class ScalarRead:
    """How one scalar query reads: with evidence columns (``traced``) and, for a
    replay, only the paid normalized rows (``ids``)."""

    traced: bool = False
    ids: tuple[object, ...] | None = None


_UNTRACED = ScalarRead()


def _query(
    metric: str,
    first: date,
    last: date,
    provider: str,
    *,
    adapter: PostgreSQL | None = None,
    read: ScalarRead = _UNTRACED,
) -> Select[*tuple[Any, ...]]:
    model, column, kind, inputs = SCALARS[metric]
    traced, ids = read.traced, read.ids
    adapter = adapter or database(None)
    binding_presence = provider == GARMIN
    eligible = select(
        model.source_record_id, column, model.provider, model.google_data_point_id
    ).where(
        model.provider == provider,
        current_row(model),
        model.is_quarantined.is_(False),
        model.source_record_id >= f"{kind}:{first.isoformat()}",
        model.source_record_id <= f"{kind}:{last.isoformat()}",
        # A replay intersects the resolved rows with the paid ones; bindings resolve
        # per row by source key, so no filtered row can expose an older binding.
        *((adapter.among(model.id, ids),) if ids is not None else ()),
    )
    if traced:
        eligible = eligible.add_columns(model.id, model.timestamp)
    if binding_presence:
        # A SQL NULL means no publication. A present empty map is a failed binding.
        eligible = eligible.add_columns(daily_input_publication(model).label("publication"))
    resolved = daily_input_rows(
        eligible, model, kind, [raw_kind for raw_kind, _ in inputs], first, last
    )
    query = select(resolved.c.source_record_id, resolved.c[column.key]).select_from(resolved)
    origins = []
    bindings = []
    for index, (raw_kind, path) in enumerate(inputs):
        raw = aliased(GarminRawRecord, name=f"daily_input_{index}")
        matching = (resolved.c.provider == GARMIN) & (raw.id == resolved.c[f"input_{index}"])
        if binding_presence:
            matching &= daily_raw_identity(raw, raw_kind, kind, resolved.c.source_record_id)
        query = query.outerjoin(raw, matching)
        # Cast the final JSON member to text, bypassing the driver's JSON decoder.
        member = raw.body
        for name in path:
            member = member.op("->")(name)
        query = query.add_columns(sql_cast(member, String))
        if metric == "hrv_ms" and index == 0:
            query = query.add_columns(adapter.json_root_truth(raw.body))
        if traced:
            origins.extend((raw.id, raw.body_sha256))
        if binding_presence:
            bindings.append(raw.id)
    if binding_presence:
        query = query.add_columns(resolved.c.publication, *bindings)
    if traced:
        published = resolved.c.publication.is_not(None) if binding_presence else false()
        query = query.add_columns(
            resolved.c.id,
            resolved.c.timestamp,
            published,
            *origins,
        )
    return query.order_by(
        adapter.archive_order(resolved.c.source_record_id),
        adapter.archive_order(resolved.c.google_data_point_id),
    )


def _scalar_evidence(
    metric: str, provider: str, normalized: Decimal, branch: int, origin: list, key: str
) -> InputEvidence:
    identifier, timestamp, published, *raw = origin
    model, column, kind, inputs = SCALARS[metric]
    archive = provider.lower()
    raw_backup = metric == "resting_bpm" and branch == 1
    raw_id, sha = raw[branch * 2 : branch * 2 + 2]
    source_id = raw_reference(archive, raw_id, sha) if published or raw_backup else None
    raw_kind, path = inputs[branch]
    validation = ".".join((raw_kind, *path)) if raw_id is not None else None
    if raw_backup and source_id is None:
        return InputEvidence("garmin/resting_bpm/raw_backup/1", (), validation)
    witness = source_id or projection_id(
        archive, kind, identifier, ((column.key, normalized),), as_utc(timestamp)
    )
    native = boundary.NativeMeasurement(
        normalized,
        path[-1] if source_id is not None else column.key,
        (native_origin(model.__tablename__, identifier, key, witness, (raw_id, sha)),),
    )
    method = (
        "garmin/resting_bpm/raw_backup/1"
        if raw_backup
        else f"{archive}/{metric}/{'published_normalized' if published else 'legacy_normalized'}/1"
    )
    return InputEvidence(
        method,
        (witness,),
        validation,
        definition="daily_average" if metric == "spo2" else None,
        native=native,
    )


async def scalar_values(
    session: AsyncSession,
    metric: str,
    first: date,
    last: date,
    provider: str = GARMIN,
    *,
    evidence: dict[str, InputEvidence] | None = None,
) -> AsyncGenerator[tuple[str, float], None]:
    """Stream current values; pending observations cannot replace published inputs.

    Without projection evidence, retain observation/legacy version choice. Without
    raw evidence, keep eligible normalized-only rows readable. An eligible resting
    backup supplies its own fitted value and evidence from the chosen raw version.
    """
    read = ScalarRead(evidence is not None)
    query = _query(metric, first, last, provider, adapter=database(session), read=read)
    async for value in _scalar_stream(session, metric, provider, query, evidence):
        yield value


async def paid_scalar_values(
    session: AsyncSession,
    metric: str,
    days: tuple[date, date],
    provider: str,
    *,
    evidence: dict[str, InputEvidence] | None,
    ids: tuple[object, ...],
) -> AsyncGenerator[tuple[str, float], None]:
    """``scalar_values`` of a replay: the resolved rows intersected with the paid ones."""
    read = ScalarRead(evidence is not None, ids)
    query = _query(metric, *days, provider, adapter=database(session), read=read)
    async for value in _scalar_stream(session, metric, provider, query, evidence):
        yield value


async def _scalar_stream(
    session: AsyncSession,
    metric: str,
    provider: str,
    query: Select[*tuple[Any, ...]],
    evidence: dict[str, InputEvidence] | None,
) -> AsyncGenerator[tuple[str, float], None]:
    rows = await session.stream(query.execution_options(yield_per=1000))
    bindings = DailyBindings(evidence, provider == GARMIN)
    try:
        _, _, kind, inputs = SCALARS[metric]
        async for key, normalized, *sources in rows:
            count = len(inputs) + (metric == "hrv_ms")
            origin = count
            branch = 0
            if provider == GARMIN:
                origin += 1 + len(inputs)
                state = _input_state(sources[count], inputs, sources[count + 1 : origin])
                if state == _InputState.PUBLISHED_UNRESOLVED:
                    continue
                if state != _InputState.LEGACY:
                    source, branch = _source_value(metric, sources[:count])
                    if metric == "resting_bpm":
                        if not isinstance(source, Decimal):
                            continue
                        if branch == 1:
                            normalized = source
                    elif not _eligible_bound_scalar(metric, source):
                        continue
                if not eligible_daily(metric, normalized):
                    continue
            value = finite_number(normalized)
            if key is None or value is None or binding_day(key, kind) is None:
                continue
            witness = (
                _scalar_evidence(metric, provider, normalized, branch, sources[origin:], key)
                if evidence is not None
                else None
            )
            if (previous := bindings.add((key, value, witness))) is not None:
                yield previous
        if (previous := bindings.finish()) is not None:
            yield previous
    finally:
        await rows.close()
