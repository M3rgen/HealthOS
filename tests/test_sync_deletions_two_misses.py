"""A record is marked deleted only on its second complete miss a day later (pending_misses.py).

Invented values only. The shape: complete, paginated answers sometimes leave out minute records
Google still holds, the missing ones spread through the span the pages covered, and a later fetch
returns them. Each answer here leaves out another share of records Google still holds.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.config import Settings
from app.core.timeutil import as_utc
from app.google_health.client import Page
from app.google_health.data_types import REGISTRY
from app.models.raw_pending_miss import RawHealthDataPendingMiss
from app.models.raw_seen import unseen_since
from app.models.state import RawHealthData
from app.services.archive import pending_misses, source_deletions
from app.services.identities import source_silence
from app.services.providers import ingestion
from app.services.providers.ingestion import GoogleSource
from app.sync.incremental import IncrementalSync

SPEC = REGISTRY["activity-level"]
START = datetime(2026, 8, 1, 6, tzinfo=UTC)
END = START + timedelta(hours=12)
WATCH = {"platform": "FITBIT", "recordingMethod": "DERIVED", "device": {"displayName": "W"}}
PHONE = {"platform": "HEALTH_KIT", "recordingMethod": "PASSIVELY_MEASURED"}
HOUR = timedelta(hours=1)
DAY = timedelta(hours=24)


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def level(n: int, source: dict = WATCH, kind: str = "LIGHT") -> dict:
    start = START + timedelta(minutes=17 * n)
    return {
        "dataSource": source,
        "activityLevel": {
            "interval": {"startTime": iso(start), "endTime": iso(start + timedelta(minutes=1))},
            "activityLevelType": kind,
        },
    }


RECORDS = [level(n) for n in range(16)]


class Answers:
    """Each answer: the records listed, in pages of ``page_size`` with continuation tokens."""

    def __init__(self, page_size: int = 5):
        self.page_size = page_size
        self.records: list[dict] = []
        self.requests = 0

    def answer(self, records: list[dict]) -> None:
        self.records = list(records)

    async def list_data_points(self, spec, start, end, page_token=None):
        self.requests += 1
        offset = int(page_token or 0)
        page = self.records[offset : offset + self.page_size]
        following = offset + self.page_size
        return Page(page, str(following) if following < len(self.records) else None)


def sync(sessions, google) -> IncrementalSync:
    return IncrementalSync(Settings(), sessions, GoogleSource(google), {SPEC.name: SPEC})


def start_of(row: RawHealthData) -> datetime:
    return as_utc(row.source_start_time)


async def marked(sessions) -> list[int]:
    """The marked records, by their number in ``RECORDS``."""
    async with sessions() as session:
        rows = (await session.scalars(select(RawHealthData))).all()
    return sorted(
        (start_of(row) - START) // timedelta(minutes=17)
        for row in rows
        if row.source_deleted_at is not None
    )


async def notes(sessions) -> dict[int, datetime]:
    """Noted first misses that hold (nothing returned the record since), by record number:
    the start of the fetch that noted each."""
    note = RawHealthDataPendingMiss
    async with sessions() as session:
        rows = await session.execute(
            select(RawHealthData.source_start_time, note.first_missed_at)
            .join(note, note.raw_id == RawHealthData.id)
            .where(unseen_since(RawHealthData, note.first_missed_at))
        )
        return {
            (as_utc(start) - START) // timedelta(minutes=17): as_utc(first) for start, first in rows
        }


def without(quarter: int) -> list[dict]:
    """An answer that leaves out a quarter of the records Google still holds."""
    return [record for n, record in enumerate(RECORDS) if n % 4 != quarter]


async def flapping(sessions, moved_clock, google) -> list[list[int]]:
    """Answers an hour apart, each leaving out another quarter; a night between the third and
    fourth one. The marked records after each answer."""
    service = sync(sessions, google)
    google.answer(RECORDS)
    await service.run(SPEC.name, START, END)
    states = []
    for step, quarter in enumerate((0, 1, 2, 0, 3, 1)):
        moved_clock.advance(DAY if step == 3 else HOUR)
        google.answer(without(quarter))
        await service.run(SPEC.name, START, END)
        states.append(await marked(sessions))
    return states


async def test_one_complete_miss_marked_and_the_next_answer_returned_before(
    sessions, moved_clock, monkeypatch
):
    """The behavior this replaces (one complete miss marks), kept by a direct marking call:
    every answer marks the quarter it left out and the next one returns it."""

    async def one_miss(session, spec, start, end, fetched_since, *, rules):
        assert rules.confirm_misses  # the sync path asks for two misses
        one = source_deletions.SyncRules(silent=rules.silent, confirm_misses=False)
        return await source_deletions.mark_source_deletions(
            session, spec, start, end, fetched_since, rules=one
        )

    monkeypatch.setattr(ingestion, "mark_source_deletions", one_miss)
    states = await flapping(sessions, moved_clock, Answers())
    assert states == [[n for n in range(16) if n % 4 == q] for q in (0, 1, 2, 0, 3, 1)]


async def test_records_left_out_of_complete_answers_are_never_marked(sessions, moved_clock):
    google = Answers()
    assert await flapping(sessions, moved_clock, google) == [[]] * 6
    # Every answer was complete and paginated (16 records or 12, in pages of 5).
    assert google.requests == 4 + 6 * 3
    # Only the last answer's misses are noted, at the start of its fetch.
    assert sorted(await notes(sessions)) == [1, 5, 9, 13]


async def test_a_record_gone_is_marked_on_its_second_complete_miss_a_day_later(
    sessions, moved_clock
):
    google = Answers()
    service = sync(sessions, google)
    google.answer(RECORDS)
    await service.run(SPEC.name, START, END)

    google.answer(RECORDS[1:])
    moved_clock.advance(HOUR)
    assert (await service.run(SPEC.name, START, END)).source_deleted == 0
    [(number, first)] = (await notes(sessions)).items()
    assert number == 0
    # Missed again within the day: still waiting, its first miss unchanged.
    for delta in (HOUR, DAY - 2 * HOUR):
        moved_clock.advance(delta)
        assert (await service.run(SPEC.name, START, END)).source_deleted == 0
        assert await notes(sessions) == {0: first}
    moved_clock.advance(HOUR)  # this fetch begins a day and a little more after the first miss
    started = moved_clock.now()
    assert (await service.run(SPEC.name, START, END)).source_deleted == 1
    assert await marked(sessions) == [0]
    assert await notes(sessions) == {}
    async with sessions() as session:
        deleted_at = as_utc(
            await session.scalar(
                select(RawHealthData.source_deleted_at).where(
                    RawHealthData.source_deleted_at.is_not(None)
                )
            )
        )
    # The mark carries the time of the pass that confirmed it, like every mark.
    assert first + DAY <= started <= deleted_at

    # It comes back: unmarked by the writer, as before; a later miss starts over.
    google.answer(RECORDS)
    moved_clock.advance(HOUR)
    await service.run(SPEC.name, START, END)
    assert await marked(sessions) == []
    google.answer(RECORDS[1:])
    moved_clock.advance(HOUR)
    await service.run(SPEC.name, START, END)
    assert await marked(sessions) == [] and list(await notes(sessions)) == [0]


async def test_a_return_between_two_misses_starts_the_count_over(sessions, moved_clock):
    google = Answers()
    service = sync(sessions, google)
    google.answer(RECORDS)
    await service.run(SPEC.name, START, END)

    google.answer(RECORDS[1:])
    moved_clock.advance(HOUR)
    await service.run(SPEC.name, START, END)
    first = (await notes(sessions))[0]
    # Returned two hours later (the note stays, but no longer holds) ...
    google.answer(RECORDS)
    moved_clock.advance(2 * HOUR)
    await service.run(SPEC.name, START, END)
    assert await notes(sessions) == {}
    # ... so a miss a day after the first is a first miss again, not a second one.
    google.answer(RECORDS[1:])
    moved_clock.advance(DAY)
    assert (await service.run(SPEC.name, START, END)).source_deleted == 0
    again = (await notes(sessions))[0]
    assert again >= first + DAY
    moved_clock.advance(DAY)
    assert (await service.run(SPEC.name, START, END)).source_deleted == 1
    assert await marked(sessions) == [0]


async def test_a_first_miss_left_waiting_too_long_starts_over(sessions, moved_clock):
    google = Answers()
    service = sync(sessions, google)
    google.answer(RECORDS)
    await service.run(SPEC.name, START, END)
    google.answer(RECORDS[1:])
    moved_clock.advance(HOUR)
    await service.run(SPEC.name, START, END)
    first = (await notes(sessions))[0]

    moved_clock.advance(pending_misses.FIRST_MISS_KEPT + HOUR)
    assert (await service.run(SPEC.name, START, END)).source_deleted == 0
    assert (await notes(sessions))[0] > first + pending_misses.FIRST_MISS_KEPT
    moved_clock.advance(DAY)
    assert (await service.run(SPEC.name, START, END)).source_deleted == 1


async def test_a_silent_stream_notes_nothing_and_a_stream_silent_too_long_is_confirmed(
    sessions, moved_clock, monkeypatch
):
    """Composes with source_silence.py: rows held back as a silent stream's are neither marked
    nor noted; once the stream has been silent longer than the grace, its rows take two misses
    like any other."""
    phone = [level(n, PHONE, "SEDENTARY") for n in (3, 11)]
    watch = [level(n) for n in range(16) if n not in (3, 11)]
    google = Answers()
    service = sync(sessions, google)
    google.answer(watch + phone)
    await service.run(SPEC.name, START, END)

    google.answer(phone)  # the watch's whole stream left out
    for delta in (HOUR, DAY, DAY):
        moved_clock.advance(delta)
        assert (await service.run(SPEC.name, START, END)).source_deleted == 0
        assert await notes(sessions) == {}

    monkeypatch.setattr(source_silence, "SILENCE_GRACE", timedelta(0))
    moved_clock.advance(HOUR)
    assert (await service.run(SPEC.name, START, END)).source_deleted == 0
    assert sorted(await notes(sessions)) == [n for n in range(16) if n not in (3, 11)]
    moved_clock.advance(DAY)
    assert (await service.run(SPEC.name, START, END)).source_deleted == 14


class Capped(Answers):
    """Google's cut answer: a window holding more than ``limit`` records comes back with the
    newest ``limit`` of them, without a continuation (test_sync_deletions_cut_short.py)."""

    def __init__(self, limit: int):
        super().__init__(page_size=limit)
        self.limit = limit

    async def list_data_points(self, spec, start, end, page_token=None):
        self.requests += 1
        inside = [
            record
            for record in self.records
            if start <= datetime.fromisoformat(record["activityLevel"]["interval"]["startTime"])
            and datetime.fromisoformat(record["activityLevel"]["interval"]["startTime"]) < end
        ]
        return Page(inside[-self.limit :], None)


async def test_a_cut_answer_notes_nothing_and_its_halves_take_two_misses(
    sessions, moved_clock, monkeypatch
):
    """Composes with the split of a cut answer (window_split.py): the cut round notes nothing,
    each half that comes back whole is a complete fetch and notes its own misses."""
    from app.google_health import pagination

    monkeypatch.setattr(pagination, "RESPONSE_RECORD_LIMIT", 10)
    google = Capped(10)
    service = sync(sessions, google)
    google.answer(RECORDS)
    await service.run(SPEC.name, START, END)
    assert len(await marked(sessions)) == 0

    google.answer(RECORDS[1:])  # still more than the limit: cut, then split
    moved_clock.advance(HOUR)
    assert (await service.run(SPEC.name, START, END)).source_deleted == 0
    assert list(await notes(sessions)) == [0]
    moved_clock.advance(DAY)
    assert (await service.run(SPEC.name, START, END)).source_deleted == 1
    assert await marked(sessions) == [0]


async def test_an_unsplittable_cut_answer_notes_nothing(sessions, moved_clock, monkeypatch):
    from app.google_health import pagination

    monkeypatch.setattr(pagination, "RESPONSE_RECORD_LIMIT", 2)
    google = Capped(2)
    service = sync(sessions, google)
    short_end = START + timedelta(minutes=119)  # too short to split (window_split.MIN_SPLIT_SPAN)
    inside = [record for record in RECORDS[:7]]
    google.answer(inside)
    await service.run(SPEC.name, START, short_end)
    google.answer(inside[1:])
    for delta in (HOUR, DAY, DAY):
        moved_clock.advance(delta)
        assert (await service.run(SPEC.name, START, short_end)).source_deleted == 0
    assert await notes(sessions) == {}


async def note_ids(sessions) -> set:
    async with sessions() as session:
        return set((await session.scalars(select(RawHealthDataPendingMiss.raw_id))).all())


async def test_a_row_kept_as_returned_under_another_row_loses_its_note(sessions, clock):
    """The identity rules keep a row whose record this fetch returned under another row (here a
    twin an older parser stored with another start): it was returned, so its first miss no
    longer holds, although its own last sighting is old."""
    from identity_records import SWIM, T0, legacy, store, swim

    stale = await legacy(sessions, SWIM, swim(12), T0, start=T0 + timedelta(seconds=30))
    window = (T0, T0 + HOUR)
    clock.now = T0 + 2 * HOUR
    async with sessions.begin() as session:
        missed = await source_deletions.mark_source_deletions(
            session, SWIM, *window, clock.now, rules=source_deletions.SyncRules()
        )
    assert missed == 0 and await note_ids(sessions) == {stale}

    clock.now = T0 + 5 * HOUR
    await store(sessions, SWIM, swim(12, civil=True))
    async with sessions.begin() as session:
        kept = await source_deletions.mark_source_deletions(
            session, SWIM, *window, clock.now, rules=source_deletions.SyncRules()
        )
    assert kept == 0 and await note_ids(sessions) == set()


async def test_a_record_with_a_google_id_is_marked_on_its_first_complete_miss(sessions):
    """Sleep and exercise records carry their own Google id: their deletion is the owner's act,
    announced by a DELETE notification whose re-fetch marks it at once (test_sync_deletions.py
    test_webhook_delete_of_one_session_marks_it)."""
    named = [
        dict(record, name=f"users/1/dataTypes/activity-level/dataPoints/a{n}")
        for n, record in enumerate(RECORDS[:4])
    ]
    hollow = dict(RECORDS[4], name="users/1/dataTypes/activity-level/dataPoints/")
    google = Answers()
    service = sync(sessions, google)
    google.answer([*named, hollow])
    await service.run(SPEC.name, START, END)
    google.answer(named[1:])
    assert (await service.run(SPEC.name, START, END)).source_deleted == 1
    assert await marked(sessions) == [0]
    # A hollow name names the data type, not the record: it takes two misses.
    assert list(await notes(sessions)) == [4]
