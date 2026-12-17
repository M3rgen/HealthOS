"""Link an Apple projection to its current immutable quantity inputs."""

from sqlalchemy import func, select
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.selectable import ScalarSelect

from app.apple.records import EXPORT, HAE, HAE_METRIC, QUANTITY
from app.core.providers import apple_record_key
from app.models.apple import AppleRawRecord


def _latest(
    projection_id: InstrumentedAttribute[str], channel: str, kind: str
) -> ScalarSelect[int]:
    prefix = apple_record_key(channel, kind, "")
    raw = AppleRawRecord.__table__.alias(f"{channel}_version")
    return (
        select(raw.c.id)
        .where(
            func.substr(projection_id, 1, len(prefix)) == prefix,
            raw.c.channel == channel,
            raw.c.kind == kind,
            raw.c.key == func.substr(projection_id, len(prefix) + 1),
        )
        .order_by(raw.c.id.desc())
        .limit(1)
        .correlate_except(raw)
        .scalar_subquery()
    )


def latest_hae_metric(projection_id: InstrumentedAttribute[str]) -> ScalarSelect[int]:
    """Find the latest raw ID with the projection's full, namespaced metric identity."""
    return _latest(projection_id, HAE, HAE_METRIC)


def latest_quantity(projection_id: InstrumentedAttribute[str]) -> ScalarSelect[int]:
    """Find the latest export quantity independently of HAE metadata and witnesses."""
    return _latest(projection_id, EXPORT, QUANTITY)
