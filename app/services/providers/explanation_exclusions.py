"""Normalized quarantine candidates in direct-provider daily read windows."""

from datetime import datetime, timedelta

from sqlalchemy import (
    DateTime,
    Select,
    SQLColumnExpression,
    String,
    cast,
    false,
    func,
    literal,
    null,
    select,
    union_all,
)

from app.core.providers import APPLE, DEMO, GARMIN
from app.models.health import SleepSession, Steps
from app.services.readers import DashboardWindow

from .apple_normalize_values import NIGHT
from .apple_steps import apple_step_exclusion_query
from .garmin_daily_values import SCALARS
from .garmin_versions import current_row


def _direct_candidate(
    base: Select,
    metric: str,
    left: SQLColumnExpression[datetime | None],
    right: SQLColumnExpression[datetime | None],
    key: SQLColumnExpression[str | None],
) -> Select:
    return base.add_columns(
        literal(metric).label("metric"),
        left.label("first_at"),
        right.label("last_at"),
        key.label("civil_day"),
        false().label("source_day"),
        cast(null(), String).label("offset"),
        cast(null(), String).label("timezone"),
        cast(null(), String).label("alternate_timezone"),
        cast(null(), DateTime(timezone=True)).label("raw_start"),
    )


def _garmin_candidates(window: DashboardWindow, providers: set[str]):
    last = window.following - timedelta(days=1)
    readings = (
        ("steps", Steps, "steps"),
        *((metric, model, key) for metric, (model, _, key, _) in SCALARS.items()),
    )
    for metric, model, kind in readings:
        base = select(model.id, model.provider).where(
            model.provider.in_(providers),
            current_row(model),
            model.is_quarantined.is_(True),
            model.source_record_id >= f"{kind}:{window.first.isoformat()}",
            model.source_record_id <= f"{kind}:{last.isoformat()}",
        )
        at = cast(null(), DateTime(timezone=True))
        day = func.substr(model.source_record_id, len(kind) + 2)
        yield _direct_candidate(base, metric, at, at, day)
    base = select(SleepSession.id, SleepSession.provider).where(
        SleepSession.provider.in_(providers),
        current_row(SleepSession),
        SleepSession.is_quarantined.is_(True),
        SleepSession.end_time >= window.start,
        SleepSession.end_time < window.stop,
    )
    yield _direct_candidate(
        base, "sleep_seconds", SleepSession.start_time, SleepSession.end_time, cast(null(), String)
    )


def _apple_candidates(window: DashboardWindow):
    found = apple_step_exclusion_query(window).subquery()
    yield select(
        *tuple(found.c)[:2],
        literal("steps").label("metric"),
        *tuple(found.c)[2:4],
        cast(null(), String),
        *tuple(found.c)[4:],
    )
    for metric, (model, _, _, _) in SCALARS.items():
        base = select(model.id, model.provider).where(
            model.provider == APPLE,
            model.is_quarantined.is_(True),
            model.timestamp >= window.start,
            model.timestamp < window.stop,
        )
        yield _direct_candidate(
            base, metric, model.timestamp, model.timestamp, cast(null(), String)
        )
    # A summary has its own wake time. A stage may have contributed to a grouped
    # session ending on another day; its individual end is not that group's wake time.
    model = SleepSession
    base = select(model.id, model.provider).where(
        model.provider == APPLE,
        model.is_quarantined.is_(True),
        model.source_record_id.endswith(f":{NIGHT}"),
        model.end_time > model.start_time,
        model.end_time >= window.start,
        model.end_time < window.stop,
    )
    yield _direct_candidate(
        base, "sleep_seconds", model.start_time, model.end_time, cast(null(), String)
    )


def excluded_daily_rows(window: DashboardWindow, archives: frozenset[str]):
    providers = {name.upper() for name in archives} & {GARMIN, DEMO}
    queries = list(_garmin_candidates(window, providers)) if providers else []
    if "apple" in archives:
        queries.extend(_apple_candidates(window))
    if not queries:
        return None
    candidates = union_all(*queries).subquery()
    return select(candidates).order_by(candidates.c.provider, candidates.c.metric, candidates.c.id)
