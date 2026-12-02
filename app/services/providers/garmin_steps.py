"""Read daily steps without letting SQL rounding erase a negative source sign."""

import json
from collections.abc import AsyncGenerator
from datetime import date
from decimal import Decimal

from sqlalchemy import String, false, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.providers import GARMIN
from app.core.timeutil import as_utc
from app.models.garmin import GarminRawRecord
from app.models.health import Steps
from app.parsers.common import number
from app.services.readers import InputEvidence, projection_id, raw_reference
from app.services.shared import finite_number

from .garmin_daily_input import daily_input_rows
from .garmin_daily_values import published_projection
from .garmin_versions import current_row


def negative_steps(value: object) -> bool:
    """Compare the source Decimal before float underflow; signed zero is valid."""
    parsed = number(value)
    return parsed is not None and parsed.is_finite() and parsed < 0


def _query(first: date, last: date, provider: str, *, traced: bool):
    raw = GarminRawRecord
    eligible = select(Steps.source_record_id, Steps.count, Steps.provider).where(
        Steps.provider == provider,
        current_row(Steps),
        Steps.is_quarantined.is_(False),
        Steps.source_record_id >= f"steps:{first.isoformat()}",
        Steps.source_record_id <= f"steps:{last.isoformat()}",
    )
    if traced:
        eligible = eligible.add_columns(Steps.id, Steps.start_time, Steps.end_time)
    inputs = daily_input_rows(eligible, Steps, "steps", ("steps",), first, last).c
    # Return JSON text so the driver cannot underflow a numeric token to -0.0.
    # Decode just this member, never the entire daily body.
    source_steps = sql_cast(raw.body.op("->")("totalSteps"), String)
    query = select(inputs.source_record_id, inputs.count, source_steps).outerjoin(
        raw, (inputs.provider == GARMIN) & (raw.id == inputs.input_0)
    )
    if traced:
        query = query.add_columns(
            inputs.id,
            inputs.start_time,
            inputs.end_time,
            published_projection(inputs.source_record_id) if provider == GARMIN else false(),
            raw.id,
            raw.body_sha256,
        )
    return query


def _step_evidence(provider: str, count: object, origin: list) -> InputEvidence:
    identifier, start, end, published, raw_id, sha = origin
    archive = provider.lower()
    proof = raw_reference(archive, raw_id, sha) if published else None
    if proof is None:
        proof = projection_id(
            archive, "steps", identifier, (("count", count),), as_utc(start), as_utc(end)
        )
    method = "published_normalized" if published else "legacy_normalized"
    return InputEvidence(
        f"{archive}/steps/{method}/1",
        (proof,),
        "steps.totalSteps" if raw_id is not None else None,
        definition="daily_step_total",
    )


async def step_values(
    session: AsyncSession,
    first: date,
    last: date,
    provider: str = GARMIN,
    *,
    evidence: dict[str, InputEvidence] | None = None,
) -> AsyncGenerator[tuple[str, float], None]:
    """Yield current, non-quarantined measurements and retain normalized numeric bounds.

    A completed projection owns its immutable input, even while a newer observation
    awaits normalization. Only archives without projection evidence use the latest
    observed raw version (or legacy max id). Normalized-only archives remain readable.
    Neither an old successful input nor an old normalized value can rescue a negative.
    """
    rows = await session.stream(
        _query(first, last, provider, traced=evidence is not None).execution_options(yield_per=1000)
    )
    try:
        async for key, count, source, *origin in rows:
            if provider == GARMIN:
                source = (
                    json.loads(source, parse_float=Decimal, parse_int=Decimal)
                    if isinstance(source, str)
                    else None
                )
                if negative_steps(count) or negative_steps(source):
                    continue
            value = finite_number(count)
            if key is not None and value is not None:
                if evidence is not None:
                    evidence[key] = _step_evidence(provider, count, origin)
                yield key, value
    finally:
        await rows.close()
