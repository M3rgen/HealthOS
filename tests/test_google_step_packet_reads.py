"""Step reads from hour packets give the raw reader's result for the same documents.

Packets exist on PostgreSQL only (their triggers do); the SQLite adapter makes every packet
read unusable. Here the packet store is replaced by the archive's own documents, in the raw
reader's order and filtered by the reader's ``keep`` window, so the packet consumers'
allocation and totals are compared with ``read_steps`` on the same synthetic archive.
"""

from datetime import date, timedelta
from zoneinfo import ZoneInfo

from derived_records import BAND, PHONE, T0, steps, store
from sqlalchemy import select

from app.models.state import RawHealthData
from app.services.interpretation import google_step_packets
from app.services.interpretation.google_daily_readers import read_steps
from app.services.readers import CalendarRead, PacketsUnusable
from app.services.readers.dashboard_sources import DashboardSources
from app.services.readers.dashboard_window import civil_window

ZONE = ZoneInfo("Europe/Brussels")
FIRST = date(2026, 9, 28)
END = date(2026, 9, 30)
DOCUMENTS = (
    steps("a", 120, T0 + timedelta(hours=1)),
    steps("b", 60, T0 + timedelta(hours=1, minutes=30), source=PHONE),
    steps("c", 90, T0 - timedelta(hours=2), T0 + timedelta(hours=1)),  # crosses midnight
    steps("far", 30, T0 + timedelta(days=9)),  # outside the window
    steps("negative", -5, T0 + timedelta(hours=3)),  # no valid allocation
)


def packet_store(monkeypatch, documents, calls):
    """Serve ``documents`` as the packet reader would: the window's rows in raw order."""

    async def packed(session, lo, start, stop, keep):
        calls.append((lo, start, stop))
        for document in documents:
            interval = document["steps"]["interval"]
            left, right = (T0.fromisoformat(interval[name]) for name in ("startTime", "endTime"))
            if keep(left, right):
                yield document

    monkeypatch.setattr(google_step_packets, "packed_documents", packed)


def as_plain(reads):
    return {source: (read.days, read.step_hours) for source, read in reads.items()}


async def test_packet_steps_equal_the_raw_read_of_the_same_documents(sessions, monkeypatch):
    await store(sessions, "steps", *DOCUMENTS)
    window = civil_window(FIRST, END + timedelta(days=1), ZONE)
    calendar = CalendarRead(end_date=END, zone=ZONE, sources=DashboardSources())
    raw = {}
    async with sessions() as session:
        await read_steps(session, window, raw, calendar=calendar)
        stored = list(
            await session.scalars(
                select(RawHealthData.raw_json).order_by(
                    RawHealthData.source_start_time, RawHealthData.google_data_point_id
                )
            )
        )
    calls = []
    packet_store(monkeypatch, stored, calls)
    packed = {}
    async with sessions() as session:
        assert await google_step_packets.packed_steps(session, window, packed, calendar)
    assert as_plain(packed) == as_plain(raw)
    assert len(packed) == 2  # the band and the phone
    # One packet read from the hour holding the window's start.
    assert calls == [(window.start.replace(minute=0), window.start, window.stop)]


async def test_a_source_deleted_read_never_uses_packets(monkeypatch):
    monkeypatch.setattr(google_step_packets, "packed_documents", None)
    window = civil_window(FIRST, END, ZONE)
    calendar = CalendarRead(END, ZONE, DashboardSources(include_source_deleted=True))
    reads = {}
    assert not await google_step_packets.packed_steps(None, window, reads, calendar)
    assert reads == {}


async def test_unusable_packets_leave_the_reads_untouched(monkeypatch):
    async def unusable(session, lo, start, stop, keep):
        yield steps("a", 10, T0 + timedelta(hours=1), source=BAND)
        raise PacketsUnusable

    monkeypatch.setattr(google_step_packets, "packed_documents", unusable)
    window = civil_window(FIRST, END, ZONE)
    reads = {}
    calendar = CalendarRead(END, ZONE, DashboardSources())
    assert not await google_step_packets.packed_steps(None, window, reads, calendar)
    assert reads == {}


class Tail:
    def __init__(self, stop):
        self.stop, self.consumed = stop, None

    async def consume(self, records):
        self.consumed = [record async for record in records]


async def test_a_tail_window_reads_packets_only_from_known_hours(monkeypatch):
    calls = []
    stop = T0 + timedelta(days=2)
    packet_store(monkeypatch, DOCUMENTS, calls)
    bound = T0 + timedelta(hours=1, minutes=30)
    tail = Tail(stop)
    assert await google_step_packets.packed_tail(None, tail, bound, T0)
    # Rows ending at or after the bound and starting before the tail's stop.
    assert [doc["name"].rsplit("/", 1)[1] for doc in tail.consumed] == ["a", "b", "negative"]
    assert calls == [(T0 + timedelta(hours=1), bound, stop)]
    # Hours before the fill's reach are never read from packets.
    later = Tail(stop)
    assert not await google_step_packets.packed_tail(None, later, bound, T0 + timedelta(hours=2))
    assert later.consumed is None and len(calls) == 1
    # A bound at the first representable instant has no preceding hour.
    first = T0.min.replace(tzinfo=T0.tzinfo)
    assert not await google_step_packets.packed_tail(None, Tail(stop), first, first)


async def test_an_unusable_tail_packet_discards_the_tail(monkeypatch):
    async def unusable(session, lo, start, stop, keep):
        raise PacketsUnusable
        yield  # an async generator, as the packet reader

    monkeypatch.setattr(google_step_packets, "packed_documents", unusable)
    tail = Tail(T0 + timedelta(days=1))
    assert not await google_step_packets.packed_tail(None, tail, T0 + timedelta(hours=1), T0)
    assert tail.consumed is None
