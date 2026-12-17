"""Find version families from exact, trace-proven normalized row identities."""

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    String,
    Uuid,
    and_,
    cast,
    func,
    literal,
    null,
    or_,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import CTE

from app.apple.records import CATEGORY, EXPORT, HAE, HAE_METRIC, QUANTITY
from app.core.providers import APPLE, apple_record_key
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminRawRecord
from app.models.health import (
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    SleepSession,
    Steps,
)
from app.schemas.dashboard_explanation import Metric

from .explanation_metadata import CellKey

type Family = tuple[str, ...]
_METRIC_MODELS = {
    "steps": Steps,
    "sleep_seconds": SleepSession,
    "resting_bpm": RestingHeartRate,
    "hrv_ms": HeartRateVariability,
    "spo2": OxygenSaturation,
}
_GARMIN_FAMILIES = {
    "steps": ("steps", ("steps",)),
    "sleep_seconds": ("sleep", ("sleep", "sleep-summaries")),
    "resting_bpm": ("resting-heart-rate", ("daily-summaries", "heart-rate")),
    "hrv_ms": ("hrv", ("hrv-summaries", "hrv")),
    "spo2": ("spo2", ("spo2",)),
}
_APPLE_KINDS = {
    "steps": "steps",
    "sleep_seconds": "sleep",
    "resting_bpm": "daily-resting-heart-rate",
    "hrv_ms": "daily-heart-rate-variability",
    "spo2": "oxygen-saturation",
}
_GARMIN_KINDS = {metric: kind for metric, (kind, _) in _GARMIN_FAMILIES.items()}


@dataclass(frozen=True)
class ProjectionWitness:
    provider: str
    metric: Metric
    identifier: UUID


def is_daily_projection(provider: str, metric: Metric, kind: str) -> bool:
    kinds = _APPLE_KINDS if provider == APPLE else _GARMIN_KINDS
    return kind == kinds[metric]


def version_family(model: type[AppleRawRecord] | type[GarminRawRecord]):
    return (
        (AppleRawRecord.channel, model.kind, model.key)
        if model is AppleRawRecord
        else (model.kind, model.key)
    )


def _normalized_keys(
    session: AsyncSession, provider: str, projections: Mapping[ProjectionWitness, list[CellKey]]
):
    parts = []
    for metric, model in _METRIC_MODELS.items():
        ids = tuple(
            witness.identifier
            for witness in projections
            if (witness.provider, witness.metric) == (provider, metric)
        )
        if not ids:
            continue
        key = model.google_data_point_id if provider == APPLE else model.source_record_id
        parts.append(
            select(
                model.id.label("projection_id"),
                literal(metric).label("metric"),
                key.label("native_key"),
            ).where(model.provider == provider, database(session).among(model.id, ids))
        )
    if not parts:
        return None
    return (parts[0] if len(parts) == 1 else union_all(*parts)).cte("board_projection_keys")


def _garmin_link(keys: CTE):
    raw = GarminRawRecord
    return or_(
        *(
            and_(
                keys.c.metric == metric,
                keys.c.native_key == literal(f"{prefix}:") + raw.key,
                raw.kind.in_(kinds),
            )
            for metric, (prefix, kinds) in _GARMIN_FAMILIES.items()
        )
    )


def _apple_link(keys: CTE):
    raw = AppleRawRecord
    export_kind = or_(
        and_(keys.c.metric == "sleep_seconds", raw.kind == CATEGORY),
        and_(keys.c.metric != "sleep_seconds", raw.kind == QUANTITY),
    )
    return or_(
        and_(
            raw.channel == HAE,
            raw.kind == HAE_METRIC,
            keys.c.native_key == literal(apple_record_key(HAE, HAE_METRIC, "")) + raw.key,
        ),
        and_(
            raw.channel == EXPORT,
            export_kind,
            keys.c.native_key
            == literal(apple_record_key(EXPORT, "", "")[:-1]) + raw.kind + ":" + raw.key,
        ),
    )


def projection_links(
    session: AsyncSession,
    provider: str,
    projections: Mapping[ProjectionWitness, list[CellKey]],
):
    """Project the known family independently of any version behind the value."""
    keys = _normalized_keys(session, provider, projections)
    if keys is None:
        return None
    model = AppleRawRecord if provider == APPLE else GarminRawRecord
    return (
        select(keys.c.projection_id, keys.c.metric, *version_family(model))
        .select_from(keys)
        .join(model, _apple_link(keys) if provider == APPLE else _garmin_link(keys))
        .distinct()
        .cte("board_version_families")
    )


def version_rows(
    session: AsyncSession,
    model: type[AppleRawRecord] | type[GarminRawRecord],
    anchors: Mapping[UUID | int, object],
    links: CTE | None,
):
    family = version_family(model)
    bound = model.__table__.alias("bound_input")
    family_match = and_(*(field == bound.c[field.key] for field in family))
    belongs = (
        select(bound.c.id)
        .where(family_match, database(session).among(bound.c.id, tuple(anchors)))
        .exists()
    )
    if links is not None:
        belongs = or_(
            belongs,
            select(links.c.projection_id)
            .where(*(field == links.c[field.key] for field in family))
            .exists(),
        )
    raw = select(
        cast(model.id, String).label("record"),
        model.body_sha256.label("digest"),
        model.first_seen_at.label("at"),
        cast(null(), Uuid).label("projection"),
        cast(null(), String).label("metric"),
        model.id.label("ordinal"),
        *family,
    ).where(belongs)
    if links is None:
        return raw.order_by(model.id)
    families = tuple(links.c[field.key] for field in family)
    bindings = select(
        func.replace(cast(links.c.projection_id, String), "-", ""),
        cast(null(), String),
        cast(null(), model.first_seen_at.type),
        links.c.projection_id,
        links.c.metric,
        cast(null(), BigInteger),
        *families,
    )
    combined = union_all(raw, bindings).subquery()
    return select(combined).order_by(combined.c.ordinal, combined.c.record)
