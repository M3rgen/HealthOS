"""Resolve immutable daily inputs through indexed projection and legacy lookups."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import Select, SQLColumnExpression, String, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.util import AliasedClass
from sqlalchemy.sql.selectable import Subquery

from app.models.garmin import GarminDailyProjection, GarminRawRecord
from app.models.health import (
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    SleepSession,
    Steps,
)
from app.services import readers as boundary
from app.services.readers import DailyInputBudget, InputEvidence, daily_input_row, raw_reference

from .garmin_current import current_record_ids
from .garmin_daily_state import decode_publication_ids, published_input_id

type _DailyModel = type[
    Steps | RestingHeartRate | HeartRateVariability | OxygenSaturation | SleepSession
]


def binding_day(key: str | None, kind: str) -> date | None:
    if not isinstance(key, str):
        return None
    prefix, _, spelling = key.partition(":")
    if prefix != kind or len(spelling) != 10:
        return None
    try:
        day = date.fromisoformat(spelling)
    except ValueError:
        return None
    return day if day.isoformat() == spelling else None


type _DailyBinding = tuple[str, float, InputEvidence | None]


@dataclass
class DailyBindings:
    """Hold one eligible row until its entire ordered civil key is checked."""

    evidence: dict[str, InputEvidence] | None
    unique: bool
    pending: _DailyBinding | None = None

    def add(self, binding: _DailyBinding) -> tuple[str, float] | None:
        if not self.unique:
            return self._publish(binding)
        if self.pending is not None and binding[0] == self.pending[0]:
            raise ValueError("Ambiguous Garmin daily binding")
        previous, self.pending = self.pending, binding
        return self._publish(previous)

    def finish(self) -> tuple[str, float] | None:
        return self._publish(self.pending)

    def _publish(self, binding: _DailyBinding | None) -> tuple[str, float] | None:
        if binding is None:
            return None
        key, value, origin = binding
        if self.evidence is not None and origin is not None:
            self.evidence[key] = origin
        return key, value


def native_origin(
    table: str,
    identifier: UUID,
    record: str,
    witness: str,
    raw: tuple[int | None, str | None],
) -> boundary.Origin:
    raw_id, sha = raw
    if raw_id is not None and sha is not None and raw_reference("garmin", raw_id, sha) == witness:
        return boundary.Origin(GarminRawRecord.__tablename__, str(raw_id), sha, record, witness)
    return boundary.Origin(table, str(identifier), witness, record, witness)


def daily_input_publication(model: _DailyModel):
    state = GarminDailyProjection
    return (
        select(cast(state.raw_record_ids, String))
        .where(state.source_record_id == model.source_record_id)
        .order_by(state.id.desc())
        .limit(1)
        .correlate(model)
        .scalar_subquery()
    )


def daily_raw_identity(
    raw: type[GarminRawRecord] | AliasedClass[GarminRawRecord],
    raw_kind: str,
    prefix: str,
    source_record_id: SQLColumnExpression[str | None],
):
    return (raw.kind == raw_kind) & (raw.key == func.substr(source_record_id, len(prefix) + 2))


def publication_resolves(publication: str, resolved: Mapping[str, int | None]) -> bool:
    requested = decode_publication_ids(publication)
    return bool(requested) and requested == {
        kind: identifier for kind, identifier in resolved.items() if identifier is not None
    }


def daily_input_id(
    model: _DailyModel,
    raw_kind: str,
    prefix: str,
    first: date | None = None,
    last: date | None = None,
):
    """Resolve one raw id without joining the entire daily projection archive.

    Probe the newest completed projection through its source/id index. A completed
    projection with no input for this kind must remain missing; it must never fall
    back to a newer, unpublished observation. Only pre-projection rows use the
    observation/max-id selection, with the same optional calendar bounds as before.

    Keep kind and key bare on the indexed side of the legacy equality. Concatenating
    the prefix onto every raw key forces a full archive scan per legacy daily row.
    Each correlated scalar probe ends at one indexed row. The caller joins only
    the selected raw primary key, retaining its JSON-member and presence semantics.
    No projection relation remains for an underestimated outer row count to rescan.
    """
    state, raw = GarminDailyProjection, GarminRawRecord
    completed = (
        select(state.id)
        .where(state.source_record_id == model.source_record_id)
        .order_by(state.id.desc())
        .limit(1)
        .correlate(model)
    )
    published = completed.with_only_columns(published_input_id(raw_kind))
    criteria = [raw.kind == raw_kind]
    if first is not None:
        criteria.append(raw.key >= str(first))
    if last is not None:
        criteria.append(raw.key <= str(last))
    legacy = (
        select(raw.id)
        .where(
            func.substr(model.source_record_id, 1, len(prefix) + 1) == prefix + ":",
            raw.kind == raw_kind,
            raw.key == func.substr(model.source_record_id, len(prefix) + 2),
            raw.id.in_(current_record_ids(*criteria)),
        )
        .correlate(model)
        .scalar_subquery()
    )
    return case(
        (completed.scalar_subquery().is_not(None), published.scalar_subquery()),
        else_=legacy,
    )


def daily_input_rows(
    query: Select,
    model: _DailyModel,
    prefix: str,
    kinds: Iterable[str],
    first: date | None = None,
    last: date | None = None,
):
    """Resolve inputs once per eligible measurement before joining raw primary keys.

    PostgreSQL must materialize these small keys, not substitute correlated scalar
    expressions back into join conditions under a low Garmin cardinality estimate.
    This makes the raw primary-key join parameterizable even in Google-heavy tables.
    Other engines retain normal indexed probes. Nest the CTE in the derived relation
    so callers still select only normalized columns and individual JSON members.
    """
    resolved = (
        query.add_columns(
            *(
                daily_input_id(model, kind, prefix, first, last).label(f"input_{i}")
                for i, kind in enumerate(kinds)
            )
        )
        .cte("daily_inputs", nesting=True)
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    return select(resolved).subquery(model.__tablename__)


async def preflight_daily_inputs(
    session: AsyncSession,
    budget: DailyInputBudget,
    normalized: Select | None,
    inputs: Subquery | None,
) -> None:
    if normalized is not None:
        await budget.preflight(session, normalized)
    if inputs is None:
        return
    raw = GarminRawRecord
    probe = daily_input_row(session, raw.__tablename__, raw.id, raw.body)
    # One physical raw version can be read by several metrics; the window ledger deduplicates it.
    for column in inputs.c:
        if column.key.startswith("input_"):
            await budget.preflight(session, probe.join(inputs, raw.id == column))
