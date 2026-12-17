"""Frozen JSON byte digests captured before the dashboard/window refactor.

Only synthetic archive data. Hash the actual JSON encoding without sorting keys so
field order, numeric representation, assumptions and source metadata stay covered.
"""

import re
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from derived_records import PHONE, point, sleep, snapshot, steps, store, summary
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from starlette.responses import JSONResponse

from app.models.manual import ManualMeasurement
from app.models.state import RawHealthData
from app.services.dashboard_views import dashboard
from app.services.identities.source_precedence import Policy
from app.services.interpretation.canonical_daily import METHOD, canonical_day
from app.services.interpretation.health_windows import bounds
from app.services.readers.dashboard_queries import DashboardQuery

CASES = (
    ("empty", date(2026, 9, 29), "UTC"),
    ("ordinary", date(2026, 9, 29), "UTC"),
    ("spring", date(2026, 3, 29), "Europe/Paris"),
    ("autumn", date(2026, 10, 25), "Europe/Paris"),
    ("fractional", date(2026, 9, 29), "Asia/Kolkata"),
)
# Frozen response includes the HRV definition alongside each measured or empty day.
EXPECTED = {
    ("empty", "live"): "88d2ee0c274abbdb9f9cfba995a118166839052fd83e96ad13c8edb4466f53da",
    ("ordinary", "live"): "6091bc45ea767757256635586e1e8ae8bc28863d28d9a25bf882f7f7e98a383a",
    ("spring", "live"): "9dc7fb7694882ca99b109afd188ee7e3fe4cb48e0131641e174e6eed1abeab87",
    ("autumn", "live"): "b8277947e1a8d473b0f929fe7fe6434cba8f4ea6fdfd9bd9fd2dda18ab9bf914",
    ("fractional", "live"): "d954bf0aafb3cc9eab7c7bfeb6a43a25f984eecd685ef0ae09feabd94b9da581",
    ("empty", "deleted"): "88d2ee0c274abbdb9f9cfba995a118166839052fd83e96ad13c8edb4466f53da",
    ("ordinary", "deleted"): "615206fbbd4ddb003c74da450e5bea12659157e235b4134b905d087b2cd82d16",
    ("spring", "deleted"): "788bb7cabd088a567249a86dca8134341a811bf76fed7cccb4951db95b997e1b",
    ("autumn", "deleted"): "011b4870d3f38da0d6bdae76faa653807a32336667cfa61e38bc2fca031c18c6",
    ("fractional", "deleted"): "1f2a1237011f05ddb97c1fb737b91f9233d4c63a1afd8a656e1b3430f03d8657",
    ("empty", "valid"): "88d2ee0c274abbdb9f9cfba995a118166839052fd83e96ad13c8edb4466f53da",
    ("ordinary", "valid"): "6091bc45ea767757256635586e1e8ae8bc28863d28d9a25bf882f7f7e98a383a",
    ("spring", "valid"): "9dc7fb7694882ca99b109afd188ee7e3fe4cb48e0131641e174e6eed1abeab87",
    ("autumn", "valid"): "b8277947e1a8d473b0f929fe7fe6434cba8f4ea6fdfd9bd9fd2dda18ab9bf914",
    ("fractional", "valid"): "d954bf0aafb3cc9eab7c7bfeb6a43a25f984eecd685ef0ae09feabd94b9da581",
}


async def seed(sessions, day, zone):
    first, stop = bounds(day, zone)
    hour = timedelta(hours=1)
    await store(
        sessions,
        "steps",
        steps("cross", 101, first - hour / 2, first + hour / 2),
        steps("whole", 1234.5, first, stop),
        steps("zero", 0, first + hour, first + 2 * hour, PHONE),
        steps("deleted", 77, first + 2 * hour),
        steps("quarantined", 999, first + 3 * hour),
        steps("missing", 88, first + 4 * hour),
    )
    # Retain normalized evidence while the current raw count becomes missing.
    await store(sessions, "steps", steps("missing", None, first + 4 * hour))
    await store(
        sessions,
        "sleep",
        sleep("boundary", first - 8 * hour, first, summary={"minutesAsleep": 420}),
        sleep("overlap", first - 4 * hour, first + hour, summary={"minutesAsleep": 240}),
        sleep("upper", first + hour, first + 2 * hour),
        sleep("next", stop - 8 * hour, stop, summary={"minutesAsleep": 400}),
    )
    for kind, values in (
        ("daily-resting-heart-rate", {"beatsPerMinute": 61}),
        (
            "daily-heart-rate-variability",
            {"rmssd": 28, "averageHeartRateVariabilityMilliseconds": 30},
        ),
        ("daily-oxygen-saturation", {"averagePercentage": 97.5}),
    ):
        await store(sessions, kind, summary(kind, day=day, **values))
    for kind, value in (
        ("weight", {"weightGrams": 72500}),
        ("height", {"heightMillimeters": 1750}),
        ("body-fat", {"percentage": 21}),
        ("heart-rate", {"beatsPerMinute": 72}),
    ):
        await store(
            sessions,
            kind,
            point(kind, "one", {"sampleTime": {"physicalTime": first.isoformat()}, **value}),
        )
    async with sessions.begin() as session:
        for name, field in (("deleted", "source_deleted_at"), ("quarantined", "is_quarantined")):
            raw = await session.scalar(
                select(RawHealthData).where(
                    RawHealthData.google_data_point_id == f"synthetic/steps/{name}"
                )
            )
            setattr(raw, field, first if field == "source_deleted_at" else True)
        session.add_all(
            ManualMeasurement(
                id=UUID(int=index),
                metric=metric,
                value=value,
                measured_at=first,
                created_at=first,
                updated_at=first,
            )
            for index, (metric, value) in enumerate(
                (("weight", 70), ("height", 176), ("body_fat", 20), ("muscle", 40)), 1
            )
        )


@pytest.mark.parametrize("name,day,zone", CASES)
@pytest.mark.parametrize("mode", ["live", "deleted", "valid"])
async def test_frozen_dashboard_and_canonical_json(sessions, monkeypatch, name, day, zone, mode):
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(day, datetime.min.time(), UTC).astimezone(tz)

    monkeypatch.setattr(dashboard, "datetime", Fixed)
    if name != "empty":
        await seed(sessions, day, zone)
    async with sessions() as session:
        before = await snapshot(session)
        legacy = await dashboard.dashboard_data(
            session,
            policy=Policy(),
            include_source_deleted=mode != "live",
            valid_sources_only=mode == "valid",
            query=DashboardQuery(day, 3, zone),
            include_selected_sources=True,
        )
        canonical = [
            await canonical_day(session, day - timedelta(days=offset), zone) for offset in (2, 1, 0)
        ]
        assert all(day["method_version"] == METHOD for day in canonical)
        selection_key = legacy.pop("selection_key")
        assert isinstance(selection_key, str) and re.fullmatch(r"[0-9a-f]{16}", selection_key)
        strip_displayed_selections(legacy, providers={"GOOGLE"})
        if name == "spring":
            # 1234.5 / 23 plus 50.5 crossing midnight, rounded only at the end.
            assert legacy["charts"]["steps"][0] == 104.17391304347827
            legacy["charts"]["steps"][0] = 104.17391304347825
        body = JSONResponse(jsonable_encoder({"dashboard": legacy, "canonical": canonical})).body
        # Assert today's method above; keep the remaining bytes pinned to the /6 baseline.
        assert b"source-daily/6" not in body
        body = body.replace(METHOD.encode(), b"source-daily/6")
        assert sha256(body).hexdigest() == EXPECTED[name, mode]
        assert await snapshot(session) == before


def strip_displayed_selections(dashboard, *, providers):
    for day in dashboard["days"]:
        for metric, details in day["sources"].items():
            if day[metric] is None:
                assert "selected" not in details
                continue
            selected = details.pop("selected")
            assert selected.keys() == {"source", "provider", "evidence_digest", "observation_id"}
            assert re.fullmatch(r"[0-9a-f]{64}", selected["observation_id"])
            assert re.fullmatch(r"[0-9a-f]{64}", selected["evidence_digest"])
            assert selected["provider"] in providers
            assert selected["source"] == details["source"] or re.fullmatch(
                r"OTHER\.[0-9a-f]{16}", selected["source"]
            )
