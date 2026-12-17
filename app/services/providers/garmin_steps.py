"""Read daily steps without letting SQL rounding erase a negative source sign."""

from collections.abc import AsyncGenerator
from datetime import date
from decimal import Decimal

from sqlalchemy import String, null, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.daily_operands import OperandIssue
from app.core.providers import GARMIN
from app.core.timeutil import as_utc
from app.db.dialect import PostgreSQL, database
from app.models.garmin import GarminRawRecord
from app.models.health import Steps
from app.parsers.common import daily_number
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
from .garmin_daily_numbers import parsed_leaf
from .garmin_versions import current_row


def negative_steps(value: object) -> bool:
    """Compare the source Decimal before float underflow; signed zero is valid."""
    parsed = daily_number(value)
    return parsed is OperandIssue.NEGATIVE_UNREPRESENTABLE or (
        isinstance(parsed, Decimal) and parsed.is_signed() and not parsed.is_zero()
    )


def _query(
    first: date,
    last: date,
    provider: str,
    *,
    traced: bool,
    adapter: PostgreSQL | None = None,
    ids: tuple[object, ...] | None = None,
):
    adapter = adapter or database(None)
    raw = GarminRawRecord
    eligible = select(
        Steps.source_record_id, Steps.count, Steps.provider, Steps.google_data_point_id
    ).where(
        Steps.provider == provider,
        current_row(Steps),
        Steps.is_quarantined.is_(False),
        Steps.source_record_id >= f"steps:{first.isoformat()}",
        Steps.source_record_id <= f"steps:{last.isoformat()}",
        # A replay intersects the resolved rows with the paid ones; bindings resolve
        # per row by source key, so no filtered row can expose an older binding.
        *((adapter.among(Steps.id, ids),) if ids is not None else ()),
    )
    if traced:
        eligible = eligible.add_columns(Steps.id, Steps.start_time, Steps.end_time)
    if provider == GARMIN:
        eligible = eligible.add_columns(daily_input_publication(Steps).label("publication"))
    inputs = daily_input_rows(eligible, Steps, "steps", ("steps",), first, last).c
    # Return JSON text so the driver cannot underflow a numeric token to -0.0.
    # Decode just this member, never the entire daily body.
    source_steps = sql_cast(raw.body.op("->")("totalSteps"), String)
    publication = inputs.publication if provider == GARMIN else null()
    matching = (inputs.provider == GARMIN) & (raw.id == inputs.input_0)
    if provider == GARMIN:
        matching &= daily_raw_identity(raw, "steps", "steps", inputs.source_record_id)
    query = select(
        inputs.source_record_id, inputs.count, source_steps, raw.id, publication
    ).outerjoin(raw, matching)
    if traced:
        query = query.add_columns(
            inputs.id,
            inputs.start_time,
            inputs.end_time,
            raw.body_sha256,
        )
    return query.order_by(
        adapter.archive_order(inputs.source_record_id),
        adapter.archive_order(inputs.google_data_point_id),
    )


def _step_evidence(
    provider: str, count: Decimal, origin: list, *, published: bool, raw_id: int | None, key: str
) -> InputEvidence:
    identifier, start, end, sha = origin
    archive = provider.lower()
    proof = raw_reference(archive, raw_id, sha) if published else None
    if proof is None:
        proof = projection_id(
            archive, "steps", identifier, (("count", count),), as_utc(start), as_utc(end)
        )
    method = "published_normalized" if published else "legacy_normalized"
    native = boundary.NativeMeasurement(
        count,
        "totalSteps" if published and raw_id is not None else "count",
        (native_origin(Steps.__tablename__, identifier, key, proof, (raw_id, sha)),),
    )
    return InputEvidence(
        f"{archive}/steps/{method}/1",
        (proof,),
        "steps.totalSteps" if raw_id is not None else None,
        definition="daily_step_total",
        native=native,
    )


async def step_values(
    session: AsyncSession,
    first: date,
    last: date,
    provider: str = GARMIN,
    *,
    evidence: dict[str, InputEvidence] | None = None,
    ids: tuple[object, ...] | None = None,
) -> AsyncGenerator[tuple[str, float], None]:
    """Yield current, non-quarantined measurements and retain normalized numeric bounds.

    A completed projection owns its immutable input, even while a newer observation
    awaits normalization. Only archives without projection evidence use the latest
    observed raw version (or legacy max id). Normalized-only archives remain readable.
    Neither an old successful input nor an old normalized value can rescue a negative.
    """
    query = _query(
        first, last, provider, traced=evidence is not None, adapter=database(session), ids=ids
    )
    rows = await session.stream(query.execution_options(yield_per=1000))
    bindings = DailyBindings(evidence, provider == GARMIN)
    try:
        async for key, count, source, raw_id, publication, *origin in rows:
            if provider == GARMIN:
                if publication is not None and not publication_resolves(
                    publication, {"steps": raw_id}
                ):
                    continue
                source = parsed_leaf(source)
                if negative_steps(count) or negative_steps(source):
                    continue
                if not count and raw_id is not None and finite_number(source) is None:
                    continue
            value = finite_number(count)
            if key is None or value is None or binding_day(key, "steps") is None:
                continue
            witness = (
                _step_evidence(
                    provider,
                    count,
                    origin,
                    published=publication is not None,
                    raw_id=raw_id,
                    key=key,
                )
                if evidence is not None
                else None
            )
            if (previous := bindings.add((key, value, witness))) is not None:
                yield previous
        if (previous := bindings.finish()) is not None:
            yield previous
    finally:
        await rows.close()
