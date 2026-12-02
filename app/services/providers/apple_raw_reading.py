"""Link an Apple projection to the existing immutable HAE metric versions."""

from sqlalchemy import func, select
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.selectable import ScalarSelect

from app.apple.records import HAE, HAE_METRIC
from app.core.providers import apple_record_key
from app.models.apple import AppleRawRecord

_PREFIX = apple_record_key(HAE, HAE_METRIC, "")


def latest_hae_metric(projection_id: InstrumentedAttribute[str]) -> ScalarSelect[int]:
    """Find the latest raw ID with the projection's full, namespaced metric identity."""
    raw = AppleRawRecord.__table__.alias("hae_version")
    return (
        select(raw.c.id)
        .where(
            func.substr(projection_id, 1, len(_PREFIX)) == _PREFIX,
            raw.c.channel == HAE,
            raw.c.kind == HAE_METRIC,
            raw.c.key == func.substr(projection_id, len(_PREFIX) + 1),
        )
        .order_by(raw.c.id.desc())
        .limit(1)
        .correlate_except(raw)
        .scalar_subquery()
    )
