"""Coverage source streams count by key exactly what the id probe counted, on PostgreSQL.

The per-source stream query of the coverage report (``retrieval_coverage.presence``) used to
find a raw row's supersession links by its id, among every type's links; it now finds them by
the row's key on its type's index (``raw_counted_of_type``, migration 0041), and heart rate,
which has no such index, keeps the id probe. On randomized synthetic archives (links in and
out of force, holders deleted or quarantined, quarantined and deleted rows, several sources)
the reports are the same with either probe. Synthetic data only; nothing here is a measurement.
"""

from __future__ import annotations

import random
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from derived_records import point

from app.google_health.data_types import supported_data_types
from app.models.eligibility import raw_counted
from app.models.identity_tables import RawHealthDataSupersession
from app.models.state import RawHealthData
from app.services.shared.query_ranges import CivilDateRange
from app.services.synchronization import retrieval_coverage

pytestmark = pytest.mark.integration

FIRST = date(2026, 3, 2)
LAST = date(2026, 3, 29)
KINDS = ("active-energy-burned", "distance", "heart-rate")
SOURCES = (
    {"platform": "FITBIT", "device": {"displayName": "Synthetic band"}},
    {"platform": "GARMIN", "device": {"displayName": "Synthetic watch"}},
    {"platform": "FITBIT"},
)
PAYLOAD = {
    "active-energy-burned": {"energy": {"kcal": 1}},
    "distance": {"distance": {"millimeters": 1000}},
    "heart-rate": {"beatsPerMinute": 61},
}


async def seed(sessions, rng: random.Random) -> None:
    async with sessions.begin() as session:
        rows: dict[str, list[RawHealthData]] = {}
        for kind in KINDS:
            rows[kind] = []
            for index in range(rng.randint(15, 40)):
                name = f"{kind}-{index}"
                at = datetime.combine(FIRST, datetime.min.time(), UTC) + timedelta(
                    days=rng.randint(0, 27), minutes=rng.randint(0, 1439)
                )
                raw = RawHealthData(
                    id=uuid.uuid4(),
                    data_type=kind,
                    google_data_point_id=name,
                    raw_json=point(kind, name, PAYLOAD[kind], rng.choice(SOURCES)),
                    payload_hash=f"h-{name}",
                    source_start_time=at,
                    source_end_time=at + timedelta(minutes=1),
                    first_seen_at=at,
                    last_seen_at=at,
                    is_quarantined=rng.random() < 0.1,
                    source_deleted_at=at + timedelta(days=1) if rng.random() < 0.1 else None,
                )
                session.add(raw)
                rows[kind].append(raw)
        await session.flush()
        for kind, kept in rows.items():
            pairs = {
                (old.id, new.id): (old, new) for old, new in (rng.sample(kept, 2) for _ in kept)
            }
            for old, new in pairs.values():
                # Equal fingerprints are in force; different ones, with no device logged, are not.
                fingerprints = ("fp", "fp") if rng.random() < 0.7 else ("fa", "fb")
                session.add(
                    RawHealthDataSupersession(
                        old_raw_id=old.id,
                        new_raw_id=new.id,
                        data_type=kind,
                        old_google_data_point_id=old.google_data_point_id,
                        new_google_data_point_id=new.google_data_point_id,
                        reason="duplicate",
                        old_fingerprint=fingerprints[0],
                        new_fingerprint=fingerprints[1],
                        same_reading=True,
                        new_payload_hash=new.payload_hash,
                    )
                )


async def reports(sessions) -> dict:
    found = {}
    async with sessions() as session:
        for kind in KINDS:
            found[kind] = await retrieval_coverage.coverage_report(
                session,
                supported_data_types(""),
                kind,
                dates=CivilDateRange(FIRST, LAST, "Europe/Brussels"),
            )
    return found


@pytest.mark.parametrize("seed_value", range(6))
async def test_key_probe_reports_what_the_id_probe_reported(pg_sessions, monkeypatch, seed_value):
    await seed(pg_sessions, random.Random(seed_value))
    by_key = await reports(pg_sessions)
    # The frozen reference: every type probed by row id, as before.
    monkeypatch.setattr(
        retrieval_coverage, "raw_counted_of_type", lambda raw, kind: raw_counted(raw, (kind,))
    )
    by_id = await reports(pg_sessions)
    assert by_key == by_id
    for kind in KINDS:  # not trivial: links hide rows, sources stream, days have values
        (report,) = by_key[kind]["types"]
        assert report["exclusions"]["superseded"], kind
        assert report["source_regimes"], kind
        assert any(day["has_value"] for day in report["days"]), kind
