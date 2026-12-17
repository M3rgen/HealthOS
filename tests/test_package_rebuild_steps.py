"""Part I: step hours a reader serves from raw rows by design restore; failed fills do not.

Invented values only. A step row longer than the packed span is never packed: every hour it
reaches is read from raw rows, at the source and on the target, however current the packets
are. Packets and their triggers exist on PostgreSQL only (HEALTHOS_TEST_BACKEND=postgres).
"""

from datetime import timedelta

import pytest
from derived_records import T0, read, steps, store
from sqlalchemy import update
from support.pg_backend import BACKEND
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_rebuild import OPTIONS, _empty_candidate, _package

from app.cli import package_rebuild
from app.cli.package_rebuild import quarantine_marks, rebuild_core
from app.models.step_projection import StepHour
from app.services.archive.package.rebuild_normalized import RebuildError
from app.services.readers import step_packets

pytestmark = pytest.mark.skipif(
    BACKEND != "postgres", reason="step packets exist where their triggers do (PostgreSQL)"
)
QUARTER = timedelta(minutes=15)
HOUR = timedelta(hours=1)


async def _overlap(sessions):
    """A short step inside a 42-day step (4,096 quarters, past the packed span)."""
    start = T0 + 3 * QUARTER
    await store(sessions, "steps", steps("short", 812, start, start + QUARTER))
    await store(sessions, "steps", steps("unpacked", 4096, start, start + 4096 * QUARTER))
    await read(sessions)


async def test_hours_an_unpacked_step_reaches_restore_through_the_raw_reader(package_sessions):
    await _overlap(package_sessions)
    proofs, lines = await _package(package_sessions)
    assert proofs.ledger.readiness["google_step_hours"]["stale"]
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    outcome = report.tables["google_step_hours"]
    assert outcome.raw_by_design == outcome.target_readiness["stale"] > 0


async def test_a_dirty_or_damaged_packet_is_never_raw_by_design(package_sessions):
    await _overlap(package_sessions)
    proofs, lines = await _package(package_sessions)
    await _empty_candidate(package_sessions)
    await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    start = T0
    async with package_sessions() as session:
        assert await step_packets.serves_raw_by_design(session, start, start + HOUR)
    for change in (
        {"revision": StepHour.revision + 1},
        {"digest": "0" * 64},
    ):
        async with package_sessions.begin() as session:
            saved = (await session.get(StepHour, start)).revision
            await session.execute(update(StepHour).where(StepHour.bucket == start).values(**change))
        async with package_sessions() as session:
            assert not await step_packets.serves_raw_by_design(session, start, start + HOUR)
        async with package_sessions.begin() as session:
            await session.execute(
                update(StepHour)
                .where(StepHour.bucket == start)
                .values(built_revision=saved, revision=saved)
            )


@pytest.mark.parametrize("edge", ["start", "end"])
@pytest.mark.parametrize("emptied", [False, True])
async def test_a_packet_read_raw_by_design_must_still_hold_its_raw_entries(
    package_sessions, monkeypatch, edge, emptied
):
    """A shorter window (a civil day ending at :30) passes the gate where the full hour does
    not, and reads the packet: a current, intact packet that lost an entry is refused."""
    from sqlalchemy import cast, literal
    from sqlalchemy.dialects.postgresql import JSONB

    hour = T0 + timedelta(hours=18)
    short = hour if edge == "start" else hour + timedelta(minutes=50)
    long_start = hour + timedelta(minutes=45)
    await store(package_sessions, "steps", steps("short", 10, short, short + timedelta(minutes=10)))
    await store(
        package_sessions, "steps", steps("long", 6000, long_start, long_start + timedelta(days=32))
    )
    await read(package_sessions)
    proofs, lines = await _package(package_sessions)
    await _empty_candidate(package_sessions)

    real = package_rebuild._projections

    async def projections(sessions):
        await real(sessions)
        if not emptied:
            return
        # A faulty writer after the passes: the hour's packet holds no entry, yet is current
        # and intact.
        empty_text = cast(literal("[]"), JSONB)
        async with sessions.begin() as session:
            changed = await session.execute(
                update(StepHour)
                .where(StepHour.bucket == hour)
                .values(samples=empty_text, digest=step_packets.sha256_hex(empty_text))
            )
            assert changed.rowcount == 1

    monkeypatch.setattr(package_rebuild, "_projections", projections)
    options = OPTIONS
    if not emptied:
        report = await rebuild_core(
            package_sessions, proofs, lambda: quarantine_marks(lines), options
        )
        assert report.tables["google_step_hours"].raw_by_design >= 1
        return
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), options)
    assert (caught.value.code, caught.value.table) == ("cache_content", "google_step_hours")
