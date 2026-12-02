"""A list cut at Google's response maximum is fetched again in halves; alone it shows nothing.

Google may answer a window with one page of exactly its response maximum and no continuation,
older records left out although it still holds them. Taking that page as the complete window
marked those records deleted; the next narrower fetch returned them.
Now the cut round stores what it got and marks nothing, and its halves are fetched as rounds of
their own (app/sync/window_split.py); a half that comes back whole is a complete fetch.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.core.config import Settings
from app.google_health import pagination
from app.google_health.client import Page
from app.google_health.data_types import REGISTRY
from app.models.retrieval import RetrievalEvent, RetrievalReceipt
from app.models.state import RawHealthData
from app.services.providers.ingestion import GoogleSource
from app.sync import window_split
from app.sync.incremental import CUT_SHORT, IncrementalSync

DAY = datetime(2026, 8, 1, tzinfo=UTC)
LIMIT = 4


def steps(name: str, start: datetime) -> dict:
    end = start + timedelta(minutes=1)
    return {
        "name": f"users/1/dataTypes/steps/dataPoints/{name}",
        "steps": {
            "interval": {
                "startTime": start.isoformat().replace("+00:00", "Z"),
                "endTime": end.isoformat().replace("+00:00", "Z"),
            },
            "count": "50",
        },
    }


def start_of(record: dict) -> datetime:
    return datetime.fromisoformat(record["steps"]["interval"]["startTime"].replace("Z", "+00:00"))


class CappedGoogle:
    """Every record it holds is live; a window holding more than LIMIT is answered with the
    newest LIMIT and no continuation."""

    def __init__(self, held: list[dict]):
        self.held = held
        self.requests: list[tuple[datetime, datetime]] = []

    async def list_data_points(self, spec, start, end, page_token=None):
        self.requests.append((start, end))
        found = [record for record in self.held if start <= start_of(record) < end]
        found.sort(key=start_of, reverse=True)
        return Page(found[:LIMIT], None)


class QueueClient:
    def __init__(self, responses: list[Page]):
        self.responses = responses
        self.requests = 0

    async def list_data_points(self, spec, start, end, page_token=None):
        self.requests += 1
        return self.responses.pop(0)


def service_for(sessions, client) -> IncrementalSync:
    return IncrementalSync(Settings(), sessions, GoogleSource(client), {"steps": REGISTRY["steps"]})


async def names(sessions, *, marked: bool) -> set[str]:
    async with sessions() as session:
        rows = (await session.scalars(select(RawHealthData))).all()
    return {
        row.google_data_point_id.rsplit("/", 1)[1]
        for row in rows
        if (row.source_deleted_at is not None) == marked
    }


async def outcomes(sessions) -> list[tuple[timedelta, str, str | None]]:
    """(window span, outcome kind, error type) of every receipt, in request order."""
    async with sessions() as session:
        rows = await session.execute(
            select(
                RetrievalReceipt.requested_from,
                RetrievalReceipt.requested_to,
                RetrievalEvent.kind,
                RetrievalEvent.error_type,
            )
            .join(RetrievalEvent, RetrievalEvent.receipt_id == RetrievalReceipt.id)
            .where(RetrievalEvent.kind != "page")
            .order_by(RetrievalEvent.id)
        )
        return [(end - start, kind, error) for start, end, kind, error in rows]


def held_over_three_days() -> list[dict]:
    return [
        steps(f"d{day}{part}", DAY + timedelta(days=day, hours=hour))
        for day in range(3)
        for part, hour in (("a", 9), ("b", 18))
    ]


ALL = {f"d{day}{part}" for day in range(3) for part in "ab"}


async def test_halves_recover_what_the_cut_answer_left_out(sessions, monkeypatch):
    monkeypatch.setattr(pagination, "RESPONSE_RECORD_LIMIT", LIMIT)
    google = CappedGoogle(held_over_three_days())

    stats = await service_for(sessions, google).run("steps", DAY, DAY + timedelta(days=3))

    assert await names(sessions, marked=False) == ALL
    assert stats.inserted == 6 and stats.source_deleted == 0
    middle = DAY + timedelta(hours=36)
    assert google.requests == [
        (DAY, DAY + timedelta(days=3)),
        (DAY, middle),
        (middle, DAY + timedelta(days=3)),
    ]
    # The cut answer proves no window; each half does.
    assert await outcomes(sessions) == [
        (timedelta(days=3), "failed", CUT_SHORT),
        (timedelta(hours=36), "completed", None),
        (timedelta(hours=36), "completed", None),
    ]


async def test_no_record_flaps_across_nights(sessions, monkeypatch):
    monkeypatch.setattr(pagination, "RESPONSE_RECORD_LIMIT", LIMIT)
    service = service_for(sessions, CappedGoogle(held_over_three_days()))
    for _night in range(3):
        # Before: the two records of the first day were marked by the long window and
        # returned by the narrow one, every night.
        assert (await service.run("steps", DAY, DAY + timedelta(days=3))).source_deleted == 0
        await service.run("steps", DAY, DAY + timedelta(days=1))
        assert await names(sessions, marked=True) == set()


async def test_a_half_marks_a_record_google_no_longer_holds(sessions, monkeypatch):
    monkeypatch.setattr(pagination, "RESPONSE_RECORD_LIMIT", LIMIT)
    held = held_over_three_days()
    google = CappedGoogle(held)
    service = service_for(sessions, google)
    await service.run("steps", DAY, DAY + timedelta(days=3))

    google.held = [record for record in held if not record["name"].endswith("/d0a")]
    assert (await service.run("steps", DAY, DAY + timedelta(days=3))).source_deleted == 1
    assert await names(sessions, marked=True) == {"d0a"}


async def test_a_half_unmarks_a_record_marked_by_a_cut_answer_before(sessions, monkeypatch):
    """The marks the cut answers already made heal on the next long window."""
    monkeypatch.setattr(pagination, "RESPONSE_RECORD_LIMIT", LIMIT)
    service = service_for(sessions, CappedGoogle(held_over_three_days()))
    await service.run("steps", DAY, DAY + timedelta(days=3))
    async with sessions.begin() as session:
        await session.execute(
            update(RawHealthData)
            .where(RawHealthData.google_data_point_id.like("%/d0_"))
            .values(source_deleted_at=DAY + timedelta(days=4))
        )
    assert await names(sessions, marked=True) == {"d0a", "d0b"}

    await service.run("steps", DAY, DAY + timedelta(days=3))

    assert await names(sessions, marked=True) == set()


async def test_a_window_below_the_minimum_span_is_not_split(sessions, monkeypatch):
    monkeypatch.setattr(pagination, "RESPONSE_RECORD_LIMIT", LIMIT)
    held = [steps(f"m{minute}", DAY + timedelta(minutes=minute)) for minute in range(0, 60, 10)]
    google = CappedGoogle(held)
    service = service_for(sessions, google)
    window = (DAY, DAY + timedelta(minutes=119))
    await service.run("steps", *window)
    google.held = held[1:]

    assert (await service.run("steps", *window)).source_deleted == 0
    assert google.requests == [window, window]
    assert [outcome[1:] for outcome in await outcomes(sessions)] == [("failed", CUT_SHORT)] * 2


async def test_the_extra_requests_of_one_round_are_capped(sessions, monkeypatch):
    monkeypatch.setattr(pagination, "RESPONSE_RECORD_LIMIT", LIMIT)
    monkeypatch.setattr(window_split, "MAX_SPLIT_REQUESTS", 2)
    held = [steps(f"h{hour}", DAY + timedelta(hours=hour)) for hour in range(40)]
    google = CappedGoogle(held)
    service = service_for(sessions, google)
    window = (DAY, DAY + timedelta(hours=40))
    await service.run("steps", *window)
    assert len(google.requests) == 3
    google.held = held[1:]
    google.requests.clear()

    stats = await service.run("steps", *window)

    # The round, its older half (cut again, no allowance left to split it), its newer half.
    assert len(google.requests) == 3
    assert stats.source_deleted == 0
    assert await names(sessions, marked=True) == set()


async def test_answers_below_the_maximum_cost_no_extra_request(sessions, monkeypatch):
    """Full pages that carry a continuation are ordinary pagination (heart-rate fetches many)."""
    monkeypatch.setattr(pagination, "RESPONSE_RECORD_LIMIT", 2)
    a, b, c, d = (
        steps(name, DAY + timedelta(hours=hour))
        for name, hour in zip("abcd", (1, 2, 3, 4), strict=True)
    )
    client = QueueClient([Page([a, b], "t2"), Page([c], None), Page([a, b], "t2"), Page([d], None)])
    service = service_for(sessions, client)
    await service.run("steps", DAY, DAY + timedelta(days=1))
    assert client.requests == 2
    stats = await service.run("steps", DAY, DAY + timedelta(days=1))
    assert client.requests == 4
    assert stats.source_deleted == 1
    assert await names(sessions, marked=True) == {"c"}
    assert [outcome[1] for outcome in await outcomes(sessions)] == ["completed"] * 2
