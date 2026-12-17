"""Bound the metadata examined for a board. This ledger never carries archive bodies."""

from dataclasses import dataclass, field
from datetime import date

from pydantic import ValidationError
from sqlalchemy import Select, String, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plugin_evidence_codec import encode_json
from app.models.derived import DerivedDay
from app.schemas.dashboard_explanation import ExplanationEvent, Metric
from app.services.interpretation import (
    MAX_INPUT_BYTES,
    MAX_INPUT_RECORDS,
    SELECTED_METHOD,
    CandidateScope,
)
from app.services.readers import DailyInputBudget, DailyInputLimit

type CellKey = tuple[date, Metric]
type EventOrder = tuple[int, str, str, str]
MAX_HISTORY = 32
WITNESS_RESERVATION = "explanation.witness"


@dataclass
class Timeline:
    entries: dict[EventOrder, ExplanationEvent] = field(default_factory=dict)
    more: bool = False

    def add(self, item: ExplanationEvent, native_id: str) -> None:
        # Fixed width UTC timestamps sort by instant. Invert the timestamp only.
        at = "".join(chr(127 - ord(char)) for char in item.at) if item.at else ""
        key = (int(item.at is None), at, item.kind, native_id)
        self.entries[key] = item
        if len(self.entries) > MAX_HISTORY:
            del self.entries[max(self.entries)]
            self.more = True

    def output(self) -> tuple[ExplanationEvent, ...]:
        return tuple(self.entries[key] for key in sorted(self.entries))


@dataclass
class Metadata:
    budget: DailyInputBudget = field(
        default_factory=lambda: DailyInputBudget(MAX_INPUT_RECORDS, MAX_INPUT_BYTES)
    )
    timelines: dict[CellKey, Timeline] = field(default_factory=dict)
    refused: set[tuple[str, CellKey]] = field(default_factory=set)
    partial_corrections: set[CellKey] = field(default_factory=set)

    def add(self, cell: CellKey, entry: ExplanationEvent, native_id: str) -> None:
        self.timelines.setdefault(cell, Timeline()).add(entry, native_id)

    async def read(
        self, session: AsyncSession, query: Select, table: str, *, identity_columns: int = 1
    ) -> list[tuple] | None:
        """Read a bounded batch ordered by its caller. The first column is its unique input ID."""
        # Repeated inputs across metadata reads are charged once for rows. Allow the
        # remaining distinct inputs plus any possible repeats and one sentinel.
        limit = self.budget.max_rows - sum(family != table for family, _ in self.budget.inputs) + 1
        rows = await session.stream(
            query.prefix_with("/* dashboard_explanation_metadata */").limit(limit),
            execution_options={"yield_per": 64},
        )
        accepted = []
        try:
            with self.budget.atomic() as staged:
                async for row in rows:
                    values = tuple(row)
                    identity = values[:identity_columns]
                    size = len(encode_json(tuple(map(str, values))))
                    if WITNESS_RESERVATION in staged.memberships.get((table, identity), ()):
                        staged.add_encoding(table, identity, size)
                    else:
                        staged.add(table, identity, size)
                    accepted.append(values)
        except DailyInputLimit:
            return None
        finally:
            await rows.close()
        return accepted


async def cache_scopes(
    session: AsyncSession, meta: Metadata, dates: set[date], timezone: str, selection: str
) -> dict[date, CandidateScope]:
    stored = DerivedDay
    # A failed build has no scope; a dirty revision must not supply one.
    raw = await meta.read(
        session,
        select(stored.day, stored.result["scope"])
        .where(
            stored.day.in_(dates),
            stored.timezone == timezone,
            stored.method == f"{SELECTED_METHOD}:{selection}",
            stored.revision == stored.built_revision,
            stored.result["selection_key"].as_string() == selection,
            stored.result["timezone"].as_string() == timezone,
            stored.result["method_version"].as_string() == SELECTED_METHOD,
            stored.result["date"].as_string() == stored.day.cast(String),
        )
        .order_by(stored.day),
        stored.__tablename__,
    )
    current = {}
    for day, scope in raw or ():
        if scope is None:
            continue
        try:
            current[day] = CandidateScope.model_validate(scope)
        except ValidationError:
            continue
    return current
