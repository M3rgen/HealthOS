"""A source a complete fetch left out entirely is not marked deleted (source_silence.py).

Invented values only. The shape is the one seen on distance: a twelve-hour window came back
with a watch's minute records and a phone's, then with the phone's alone, then with both again;
each short answer marked the watch's rows and the next long one returned them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.config import Settings
from app.google_health.client import Page
from app.google_health.data_types import REGISTRY
from app.models.state import RawHealthData
from app.services.identities import source_silence
from app.services.providers.ingestion import GoogleSource
from app.sync.incremental import IncrementalSync

SPEC = REGISTRY["distance"]
START = datetime(2026, 8, 1, 6, tzinfo=UTC)
END = START + timedelta(hours=12)
WATCH = {"platform": "FITBIT", "recordingMethod": "DERIVED", "device": {"displayName": "W"}}
PHONE = {"platform": "HEALTH_KIT", "recordingMethod": "PASSIVELY_MEASURED"}


def distance(source: dict, start: datetime, millimeters: int) -> dict:
    def iso(value: datetime) -> str:
        return value.isoformat().replace("+00:00", "Z")

    return {
        "dataSource": source,
        "distance": {
            "interval": {"startTime": iso(start), "endTime": iso(start + timedelta(minutes=1))},
            "millimeters": str(millimeters),
        },
    }


WATCH_RECORDS = [distance(WATCH, START + timedelta(minutes=30 * n), 700 + n) for n in range(20)]
PHONE_RECORDS = [distance(PHONE, START + timedelta(hours=h, minutes=7), 9000) for h in (2, 9)]


class Answers:
    def __init__(self):
        self.next: list[dict] = []

    async def list_data_points(self, spec, start, end, page_token=None):
        return Page(list(self.next), None)


async def marked_by_source(sessions) -> dict[str, int]:
    async with sessions() as session:
        rows = (await session.scalars(select(RawHealthData))).all()
    counts = {"watch": 0, "phone": 0}
    for row in rows:
        if row.source_deleted_at is not None:
            counts["watch" if row.raw_json["dataSource"] == WATCH else "phone"] += 1
    return counts


def sync(sessions, google) -> IncrementalSync:
    return IncrementalSync(Settings(), sessions, GoogleSource(google), {SPEC.name: SPEC})


async def test_a_source_left_out_of_one_answer_is_not_marked(sessions):
    google = Answers()
    service = sync(sessions, google)
    for answer in (WATCH_RECORDS + PHONE_RECORDS, PHONE_RECORDS, WATCH_RECORDS + PHONE_RECORDS):
        google.next = answer
        stats = await service.run(SPEC.name, START, END)
        # Before: 20, then 0 (all returned), the watch's rows flapping with every answer.
        assert stats.source_deleted == 0
        assert await marked_by_source(sessions) == {"watch": 0, "phone": 0}


async def test_a_source_that_answers_still_has_its_missing_record_marked(sessions, moved_clock):
    google = Answers()
    service = sync(sessions, google)
    google.next = WATCH_RECORDS + PHONE_RECORDS
    await service.run(SPEC.name, START, END)

    # The watch answers without one record; the phone is left out. The record is marked on
    # its second complete miss a day later (pending_misses.py), the phone's rows never.
    google.next = WATCH_RECORDS[1:]
    assert (await service.run(SPEC.name, START, END)).source_deleted == 0
    moved_clock.advance(timedelta(days=1))
    assert (await service.run(SPEC.name, START, END)).source_deleted == 1
    assert await marked_by_source(sessions) == {"watch": 1, "phone": 0}


async def test_a_source_silent_for_longer_than_the_grace_is_marked(
    sessions, monkeypatch, moved_clock
):
    google = Answers()
    service = sync(sessions, google)
    google.next = WATCH_RECORDS + PHONE_RECORDS
    await service.run(SPEC.name, START, END)
    # Sightings only widen; a grace of nothing makes the watch's last sighting too old.
    monkeypatch.setattr(source_silence, "SILENCE_GRACE", timedelta(0))

    google.next = PHONE_RECORDS
    assert (await service.run(SPEC.name, START, END)).source_deleted == 0
    moved_clock.advance(timedelta(days=1))
    assert (await service.run(SPEC.name, START, END)).source_deleted == 20
    assert await marked_by_source(sessions) == {"watch": 20, "phone": 0}
