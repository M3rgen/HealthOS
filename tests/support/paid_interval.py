"""The paid interval read as it was first written: paid raw rows joined with the window's
candidates (``canonical_daily._interval_candidates``). Kept as the reference the per-row
form is compared with (tests/test_daily_replay_paid_interval.py) and as the measure's
control (tests/integration/test_pg_daily_paid_interval_work.py)."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import aliased

from app.db.dialect import database
from app.models.eligibility import raw_counted
from app.models.health import SleepSession, Steps
from app.models.state import RawHealthData
from app.services.interpretation.canonical_daily import _interval_candidates


def joined_paid_interval_statement(
    session,
    model: type[Steps] | type[SleepSession],
    kind: str,
    first: datetime,
    stop: datetime,
    paid_ids: tuple[UUID, ...],
):
    raw = aliased(RawHealthData)
    candidates = _interval_candidates(model, kind, first, stop)
    return (
        select(
            raw.google_data_point_id,
            raw.source_start_time,
            raw.source_end_time,
            raw.source_timezone,
            raw.id,
            raw.payload_hash,
        )
        .join(candidates, raw.google_data_point_id == candidates.c.google_data_point_id)
        .where(
            raw.data_type == kind,
            raw_counted(raw, (kind,)),
            raw.source_start_time.is_not(None),
            raw.source_end_time.is_not(None),
            database(session).among(raw.id, paid_ids),
        )
        .order_by(raw.source_start_time, raw.google_data_point_id, raw.id)
    )
