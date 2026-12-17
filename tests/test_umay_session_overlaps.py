"""Round 3, B2: a session summary's ``overlaps[]`` goes through the same record mapping as every
other id Umay receives (invented values only).

``overlaps`` lists the records of every other session that intersects a selected one, also a
neighbour that a source filter or a page boundary leaves out of the reply. Such a neighbour's id
is a Google record id, which the form table checks like any ``record``: a bare digest (a value a
recipient could test guesses against) refuses the read instead of leaving plain."""

import hashlib
import logging
from datetime import timedelta

import pytest
from derived_records import BAND, T0, store
from interpretation_records import call, exercise

from app.models.manual import ManualWorkout
from app.parsers.common import payload_hash

FIRST_SOURCE = "kaynak-" + payload_hash(BAND)
# A Google-supplied name that is itself a guessable digest (of an invented weight).
GUESSABLE = hashlib.sha256(b"70.5").hexdigest()


def neighbour(name: str) -> dict:
    """A second source's session that starts 20 minutes after the first one (page order)."""
    record = exercise("two") | {"name": name, "dataSource": {"platform": "SECOND"}}
    [key] = [k for k, value in record.items() if isinstance(value, dict) and "interval" in value]
    interval = record[key]["interval"] | {"startTime": (T0 - timedelta(minutes=10)).isoformat()}
    return record | {key: record[key] | {"interval": interval}}


async def seed(sessions, name: str) -> None:
    await store(sessions, "exercise", exercise("one"), neighbour(name))


def assert_refused(reply: dict, secret: str) -> None:
    assert reply.get("code") == "evidence_form_unsupported", reply
    assert secret.lower() not in str(reply).lower()


@pytest.mark.parametrize("name", [GUESSABLE, GUESSABLE.upper()], ids=["lower", "upper"])
async def test_filtered_neighbour_with_a_digest_name_refuses(sessions, name, caplog):
    await seed(sessions, name)
    with caplog.at_level(logging.WARNING):
        filtered = await call(sessions, "sessions", source=FIRST_SOURCE)
    assert_refused(filtered, name)
    assert "field summaries[].overlaps[]," in caplog.text
    assert name.lower() not in caplog.text.lower()
    assert_refused(await call(sessions, "sessions"), name)


async def test_paged_neighbour_with_a_digest_name_refuses(sessions):
    """The first page holds only the first session; its overlap names the second one."""
    await seed(sessions, GUESSABLE)
    first_page = await call(sessions, "sessions", limit=1)
    assert_refused(first_page, GUESSABLE)


async def test_overlaps_equal_the_mapped_records_of_the_neighbours(sessions):
    """Accepted forms (a Google resource name, a manual workout's row id) pass unchanged, and
    each overlap equals the neighbour's own ``evidence[].record`` in the unfiltered reply."""
    name = "users/me/dataTypes/exercise/dataPoints/synthetic-two"
    await seed(sessions, name)
    async with sessions.begin() as session:
        workout = ManualWorkout(
            start_time=T0 - timedelta(minutes=10),
            end_time=T0 + timedelta(minutes=20),
            exercise_type="yürüyüş",
        )
        session.add(workout)
    whole = await call(sessions, "sessions")
    rows = whole["summaries"]
    records = {row["evidence"][0]["record"] for row in rows}
    assert len(rows) == 3 and str(workout.id) in records and name in records
    for row in rows:
        assert set(row["overlaps"]) == records - {row["evidence"][0]["record"]}
    filtered = await call(sessions, "sessions", source=FIRST_SOURCE)
    [row] = filtered["summaries"]
    assert set(row["overlaps"]) == {name, str(workout.id)}
    page = await call(sessions, "sessions", limit=1)
    [first] = page["summaries"]
    assert set(first["overlaps"]) == records - {first["evidence"][0]["record"]}
    assert page["next_cursor"]


def test_witness_maps_overlaps_as_records():
    from app.core.archive_evidence import ArchiveEvidence
    from app.services.umay.selection_witness import SelectionWitness, UnsendableForm

    witness = SelectionWitness(ArchiveEvidence(bytes(range(32))))
    reply = {"summaries": [{"kind": "session", "evidence": [], "overlaps": [f"s.{'ab' * 32}"]}]}
    with pytest.raises(UnsendableForm) as error:
        witness.interpretation(reply)
    assert error.value.path == "summaries[].overlaps[]"
