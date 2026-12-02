"""Archive import: records only a dump has, their later sightings, and unreadable dump rows."""

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from support.raw_versions import SPEC, chain, heart_rate, store

from app.parsers.common import payload_hash
from app.services.archive import raw_history_import, raw_history_writing
from app.services.archive.raw_history_import import import_versions
from app.services.archive.raw_history_types import Candidate
from app.services.archive.storage import store_records

GONE = "users/1/dataTypes/heart-rate/dataPoints/only-in-dumps"
LIVE = "users/1/dataTypes/heart-rate/dataPoints/live"
COLUMNS = (
    "id TEXT, data_type TEXT, google_data_point_id TEXT, raw_json TEXT, payload_hash TEXT, "
    "source_start_time TEXT, source_end_time TEXT, source_timezone TEXT, "
    "first_seen_at TEXT, last_seen_at TEXT"
)


def dump(tmp_path, name, rows, table="raw_health_data"):
    """A minimal restored dump: (google id, payload text, hash, last seen) per row."""
    path = tmp_path / f"{name}.db"
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as connection:
        connection.execute(text(f"CREATE TABLE {table} ({COLUMNS})"))
        for google_id, raw, digest, seen in rows:
            connection.execute(
                text(
                    f"INSERT INTO {table} VALUES (:id, 'heart-rate', :gid, :raw, :hash, "
                    "NULL, NULL, NULL, '2026-07-01 00:00:00', :seen)"
                ),
                {
                    "id": uuid.uuid4().hex,
                    "gid": google_id,
                    "raw": raw,
                    "hash": digest,
                    "seen": seen,
                },
            )
    engine.dispose()
    return f"sqlite+aiosqlite:///{path}"


def sighting(bpm, seen, google_id=GONE):
    record = heart_rate(bpm, google_id)
    return google_id, json.dumps(record), payload_hash(record), seen


async def run(sessions, url, **options):
    source = create_async_engine(url)
    try:
        return await import_versions(sessions, source, **options)
    finally:
        await source.dispose()


async def test_a_dump_without_the_raw_table_is_refused(sessions, tmp_path):
    url = dump(tmp_path, "other", [], table="something_else")
    with pytest.raises(ValueError, match="no raw_health_data table"):
        await run(sessions, url)


async def test_a_newer_dump_sighting_becomes_the_restored_records_current_payload(
    sessions, tmp_path
):
    first = dump(tmp_path, "first", [sighting(1, "2026-08-02 00:00:00")])
    preview = await run(sessions, first, dry_run=True)
    assert preview.restored_records == {"heart-rate": 1}
    assert await chain(sessions, GONE) == []
    restored = await run(sessions, first, batch_size=10)
    assert restored.restored_records == {"heart-rate": 1}
    assert await chain(sessions, GONE) == [(1, True, 1, "archive-import")]
    later = dump(
        tmp_path,
        "later",
        [sighting(1, "2026-08-02 00:00:00"), sighting(2, "2026-08-05 00:00:00")],
    )
    preview = await run(sessions, later, batch_size=1, dry_run=True)
    assert (preview.imported, preview.already_present, preview.restored_records) == (1, 1, {})
    assert await chain(sessions, GONE) == [(1, True, 1, "archive-import")]  # nothing written
    promoted = await run(sessions, later, batch_size=1)  # one record: never cut in two
    assert (promoted.imported, promoted.already_present) == (1, 1)
    assert await chain(sessions, GONE) == [
        (1, False, 1, "archive-import"),
        (2, True, 2, "archive-import"),
    ]
    # The same payload seen again later is only a sighting: present, nothing new.
    again = dump(tmp_path, "again", [sighting(2, "2026-08-09 00:00:00")])
    seen = await run(sessions, again, dry_run=True)
    assert (seen.imported, seen.already_present) == (0, 1)
    seen = await run(sessions, again)
    assert (seen.imported, seen.already_present, seen.records) == (0, 1, set())
    assert [item[2] for item in await chain(sessions, GONE)] == [1, 2]


async def test_a_live_record_is_never_promoted_by_a_dump(sessions, tmp_path):
    await store(sessions, heart_rate(70, LIVE))
    url = dump(tmp_path, "newer", [sighting(71, "2099-01-01 00:00:00", LIVE)])
    stats = await run(sessions, url)
    # Imported as history around the live payload, which stays current.
    assert stats.imported == 1 and stats.restored_records == {}
    current = [item for item in await chain(sessions, LIVE) if item[1]]
    assert [item[2] for item in current] == [70]


async def test_unreadable_dump_text_is_reported_and_skipped(sessions, tmp_path):
    record = heart_rate(5)
    rows = [
        (GONE, "{not json", payload_hash(record), "2026-08-02 00:00:00"),
        sighting(6, "2026-08-03 00:00:00", LIVE),
    ]
    stats = await run(sessions, dump(tmp_path, "broken", rows), batch_size=10)
    assert stats.source_rows == 2
    assert stats.source_hash_mismatches == [f"heart-rate/{GONE}"]
    assert stats.restored_records == {"heart-rate": 1}
    assert await chain(sessions, GONE) == []


async def test_a_record_written_live_meanwhile_takes_the_dump_history(
    sessions, tmp_path, monkeypatch
):
    original = raw_history_import.restore_record

    async def raced(session, latest):
        # A sync stores the record in the same instant: the restore must not win.
        await store_records(session, SPEC, [heart_rate(9, GONE)])
        return await original(session, latest)

    monkeypatch.setattr(raw_history_import, "restore_record", raced)
    stats = await run(sessions, dump(tmp_path, "raced", [sighting(1, "2026-08-02 00:00:00")]))
    assert stats.restored_records == {} and stats.imported == 1
    assert [(item[2], item[3]) for item in await chain(sessions, GONE)] == [
        (1, "archive-import"),
        (9, "sync"),
    ]


def candidate(value, digest):
    moment = datetime(2026, 8, 2, tzinfo=UTC)
    return Candidate(
        "heart-rate",
        GONE,
        json.dumps(value),
        digest,
        moment,
        None,
        None,
        None,
        moment,
        None,
        value=value,
    )


async def test_a_restore_that_would_not_read_back_unchanged_is_refused(sessions):
    record = heart_rate(3, GONE)
    async with sessions() as session:
        with pytest.raises(RuntimeError, match="would not read back unchanged"):
            await raw_history_writing.restore_record(session, candidate(record, "0" * 64))
        await session.rollback()


class RoundTrips:
    """Scripted jsonb round trips: each call's texts, the answer or a refusal."""

    def __init__(self, refuse=(), alter=()):
        self.refuse, self.alter, self.calls = set(refuse), dict(alter), []

    @asynccontextmanager
    async def begin_nested(self):
        yield

    async def execute(self, statement, parameters):
        texts = parameters["texts"]
        self.calls.append(texts)
        if self.refuse & set(texts):
            raise DBAPIError("SELECT", None, Exception("synthetic jsonb refusal"))
        rows = [(index + 1, self.alter.get(raw, raw)) for index, raw in enumerate(texts)]

        class Rows:
            def all(self):
                return list(reversed(rows))  # any order: the ordinality sorts them

        return Rows()


async def test_jsonb_rejects_checks_the_batch_then_each_row_after_a_refusal():
    rejects = raw_history_writing.jsonb_rejects.__wrapped__
    values = [heart_rate(bpm, f"{GONE}/{bpm}") for bpm in (1, 2, 3)]
    items = [candidate(value, payload_hash(value)) for value in values]
    texts = [json.dumps(value) for value in values]
    changed = RoundTrips(alter={texts[1]: json.dumps(heart_rate(20, f"{GONE}/2"))})
    assert await rejects(changed, items) == {1}
    assert changed.calls == [texts]
    refused = RoundTrips(refuse={texts[0]}, alter={texts[2]: json.dumps(heart_rate(30))})
    assert await rejects(refused, items) == {0, 2}
    assert refused.calls == [texts, [texts[0]], [texts[1]], [texts[2]]]
