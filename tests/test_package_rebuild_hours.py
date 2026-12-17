"""Part I: heart and step hours whose cache history differs between source and candidate.

Invented values only. PostgreSQL only: packets exist where their triggers do. An hour the
source's packets list but the candidate never touches (its only point moved away) is built on
the candidate from raw rows and compared; an hour only the candidate holds is left out only if
raw rows and its packet are both empty; any other addition is refused.
"""

from datetime import timedelta

import pytest
from derived_records import T0, read, steps, store
from sqlalchemy import delete, select
from support.pg_backend import BACKEND
from test_heart_corrections import heart
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_rebuild import OPTIONS, _empty_candidate, _package

from app.cli import package_rebuild
from app.cli.package_rebuild import RebuildOptions, quarantine_marks, rebuild_core
from app.models.heart_projection import HeartHour
from app.models.state import RawHealthData
from app.services.archive.package.rebuild_contract import REBUILD_KEYS
from app.services.archive.package.rebuild_normalized import RebuildError
from app.services.providers.package_reader_parity import VERIFICATION
from app.services.readers import heart_fill
from app.services.readers import heart_projection as projection

pytestmark = pytest.mark.skipif(
    BACKEND != "postgres", reason="hour packets exist where their triggers do (PostgreSQL)"
)
HEART, STEP = "google_heart_hours", "google_step_hours"
COV = "coverage_hours"
MOVED = T0 + timedelta(hours=2)


async def _moved(sessions, kind):
    """One record whose only point moves from T0's hour to two hours later, after both hours
    were built: the source keeps T0's packet, empty."""
    record = (
        (lambda at: heart("moved", at=at, beatsPerMinute=63))
        if kind == HEART
        else (lambda at: steps("moved", 40, at, at + timedelta(minutes=5)))
    )
    await store(sessions, "heart-rate" if kind == HEART else "steps", record(T0))
    await package_rebuild._projections(sessions)
    await store(sessions, "heart-rate" if kind == HEART else "steps", record(MOVED))
    await package_rebuild._projections(sessions)
    await read(sessions)


@pytest.mark.parametrize("kind", [HEART, STEP])
async def test_an_hour_left_empty_by_a_moved_point_is_built_and_compared(package_sessions, kind):
    await _moved(package_sessions, kind)
    proofs, lines = await _package(package_sessions)
    assert proofs.ledger.lines[kind] == 2  # two ready keys at the source
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.materialised == {kind: 1}
    assert report.tables[kind].keys == 2


async def test_an_unlisted_hour_the_raw_rows_explain_is_a_counted_fill(package_sessions):
    """The converse: a reset dropped a built hour without queueing it again, so the package
    does not list it; the candidate builds it with data. Its packet gives what the raw rows
    give, so it is accepted, counted as prefilled; the source's cache state for it is
    unverified, so the result is partial."""
    await store(package_sessions, "heart-rate", heart("pulse", at=T0, beatsPerMinute=63))
    await package_rebuild._projections(package_sessions)
    async with package_sessions.begin() as session:
        await session.execute(delete(HeartHour).where(HeartHour.bucket == T0))
    proofs, lines = await _package(package_sessions)
    assert not proofs.ledger.lines[HEART]
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.prefilled == {HEART: 1} and report.partially_verified
    assert report.tables[HEART].keys == 0


def _packet(hour, samples):
    return HeartHour(
        bucket=hour,
        revision=1,
        built_revision=1,
        method=projection.METHOD,
        samples=samples,
        digest=projection.digest(samples),
    )


@pytest.mark.parametrize("holds", ["nothing", "a sample", "a damaged sample"])
async def test_an_unlisted_hour_counts_only_when_raw_rows_and_packet_are_empty(
    package_sessions, holds
):
    await store(package_sessions, "heart-rate", heart("pulse", at=T0, beatsPerMinute=63))
    await package_rebuild._projections(package_sessions)
    proofs, lines = await _package(package_sessions)
    async with package_sessions() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
        stray = T0 + timedelta(hours=5)
        sample = heart_fill.sample(raw.id, stray, raw.raw_json)
    await _empty_candidate(package_sessions)

    async def write(sessions):
        # An hour no raw row reaches, written current by a writer.
        async with sessions.begin() as session:
            packet = _packet(stray, [] if holds == "nothing" else [sample])
            if holds == "a damaged sample":
                packet.digest = "0" * 64  # unusable: reads through the (empty) fallback
            session.add(packet)

    options = RebuildOptions(device="Garmin", plugin_replay=write)
    if holds == "nothing":
        report = await rebuild_core(
            package_sessions, proofs, lambda: quarantine_marks(lines), options
        )
        assert report.empty_unlisted == {HEART: 1}
        assert report.tables[HEART].keys == 1
        return
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), options)
    assert (caught.value.code, caught.value.table) == ("unlisted_cache", HEART)


# --- Round 8: archives exported before their first fill ------------------------------------


async def _before_first_fill(sessions, kind):
    """What migrations 0036, 0050 and 0052 leave for data already archived: empty caches, no
    dirty marker, no queued hour, the projection not filled."""
    from app.models.coverage_projection import (
        CoverageDirty,
        CoverageHour,
        CoverageProjectionState,
        CoverageSource,
    )
    from app.models.heart_projection import HeartPending, HeartProjectionState
    from app.models.step_projection import StepHour, StepPending, StepProjectionState

    tables = {
        HEART: (HeartHour, HeartPending, HeartProjectionState),
        STEP: (StepHour, StepPending, StepProjectionState),
        "coverage_hours": (CoverageHour, CoverageSource, CoverageDirty, CoverageProjectionState),
    }[kind]
    async with sessions.begin() as session:
        for model in tables:
            await session.execute(delete(model))


async def _prefill_source(sessions, kind):
    """One record at 10:00 of ``kind``'s data, archived before that cache's first fill."""
    from derived_records import BAND
    from test_package_rebuild import _distance_point

    at = T0 + timedelta(hours=10)
    if kind == HEART:
        await store(sessions, "heart-rate", heart("pulse", at=at, beatsPerMinute=63))
    elif kind == STEP:
        await store(sessions, "steps", steps("walk", 300, at, at + timedelta(minutes=5)))
    else:
        await store(sessions, "distance", _distance_point("leg", 1000, BAND))
    await _before_first_fill(sessions, kind)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("kind", [HEART, STEP, "coverage_hours"])
async def test_an_archive_exported_before_its_first_fill_restores_counted(
    package_sessions, kind, derived
):
    await _prefill_source(package_sessions, kind)
    proofs, lines = await _package(package_sessions, derived=derived)
    assert not proofs.ledger.lines.get(kind)  # no packet, cell or marker: no proof line
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.prefilled.get(kind, 0) >= 1 and report.partially_verified
    assert report.tables[kind].keys == 0


_DAMAGE = {
    ("coverage_hours", "flipped"): "the sole cell's counted 1 -> 0 (readiness untouched)",
    ("coverage_hours", "deleted"): "the sole cell deleted",
    (HEART, "deleted"): "the packet deleted",
    (STEP, "deleted"): "the packet deleted",
}


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize(("kind", "damage"), sorted(_DAMAGE))
async def test_a_failed_prefill_on_the_candidate_is_refused(
    package_sessions, monkeypatch, kind, damage, derived
):
    """The package lists nothing for the 10:00 record (exported before the first fill), so
    no proof line is compared. On the ready candidate the projection then loses the hour:
    the readers would return nothing for a raw record. The hours the raw records fill are
    derived independently and each is required on the candidate."""
    from sqlalchemy import update

    from app.models.coverage_projection import CoverageHour
    from app.models.step_projection import StepHour

    await _prefill_source(package_sessions, kind)
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    real = package_rebuild._projections

    async def losing(sessions):
        await real(sessions)
        async with sessions.begin() as session:
            if damage == "flipped":
                await session.execute(update(CoverageHour).values(counted=0))
            else:
                model = {HEART: HeartHour, STEP: StepHour}.get(kind, CoverageHour)
                await session.execute(delete(model))

    monkeypatch.setattr(package_rebuild, "_projections", losing)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert (caught.value.code, caught.value.table) == ("incomplete_cache", kind)


# --- Round 10: undated raw rows and the expected hours -------------------------------------

# Before year 1 in UTC: archived with NULL bounds, never normalized (tests/test_storage.py).
OVERFLOWING = "0001-01-01T00:00:00+01:00"


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("lost", [None, HEART, STEP, "coverage_hours"])
async def test_undated_raw_rows_are_not_expected_hours(
    package_sessions, monkeypatch, derived, listed, lost
):
    """An undated heart sample and an undated step are archived with NULL bounds and skipped
    by normalization; no fill visits them, so they call for no hour. Beside dated records the
    correct rebuild passes; losing a dated record's hour is still refused."""
    from derived_records import BAND
    from retrieval_records import point
    from test_package_rebuild import _distance_point

    from app.google_health.data_types import REGISTRY
    from app.models.coverage_projection import CoverageHour
    from app.models.step_projection import StepHour
    from app.services.archive import store_records

    at = T0 + timedelta(hours=10)
    async with package_sessions.begin() as session:
        for kind in ("heart-rate", "steps"):
            stats = await store_records(session, REGISTRY[kind], [point(OVERFLOWING, kind)])
            assert stats.inserted == stats.normalization_skipped == 1
    await store(package_sessions, "heart-rate", heart("pulse", at=at, beatsPerMinute=63))
    await store(package_sessions, "steps", steps("walk", 300, at, at + timedelta(minutes=5)))
    dated = _distance_point("leg", 1000, BAND)
    undated = _distance_point("lost-leg", 900, BAND)
    undated["distance"]["interval"] = dict.fromkeys(("startTime", "endTime"), OVERFLOWING)
    await store(package_sessions, "distance", dated, undated)
    await package_rebuild._projections(package_sessions)
    async with package_sessions() as session:
        missing = select(RawHealthData).where(RawHealthData.source_start_time.is_(None))
        assert len((await session.scalars(missing)).all()) == 3
    if not listed:
        # Exported before that cache's first fill: no line names the dated hour.
        for kind in (HEART, STEP, "coverage_hours") if lost is None else (lost,):
            await _before_first_fill(package_sessions, kind)
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    real = package_rebuild._projections

    async def losing(sessions):
        await real(sessions)
        if lost is not None:
            model = {HEART: HeartHour, STEP: StepHour}.get(lost, CoverageHour)
            async with sessions.begin() as session:
                await session.execute(delete(model))

    monkeypatch.setattr(package_rebuild, "_projections", losing)
    run = rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    if lost is None:
        report = await run
        if listed:
            assert report.tables[HEART].keys == report.tables[STEP].keys == 1
        else:
            assert report.prefilled == {HEART: 1, STEP: 1, "coverage_hours": 1}
        return
    with pytest.raises(RebuildError) as caught:
        await run
    # A listed hour the candidate lost is a value difference; the completeness check names
    # the cache when nothing listed it.
    code = "semantic_digest" if listed else "incomplete_cache"
    assert (caught.value.code, caught.value.table) == (code, lost)


# --- Round 10: ready content checked against the raw records --------------------------------


async def _same_fault(sessions, kind):
    """The faulty maintenance pass, run at the source and again on the candidate: the ready
    hour stays current and correctly checksummed, but holds less than its raw records."""
    from sqlalchemy import cast, literal, update
    from sqlalchemy.dialects.postgresql import JSONB

    from app.models.coverage_projection import CoverageHour
    from app.models.step_projection import StepHour
    from app.services.readers import step_packets

    async with sessions.begin() as session:
        if kind == "coverage_hours":
            await session.execute(update(CoverageHour).values(counted=1))
        elif kind == HEART:
            await session.execute(
                update(HeartHour).values(samples=[], digest=projection.digest([]))
            )
        else:
            empty = cast(literal("[]"), JSONB)
            await session.execute(
                update(StepHour).values(samples=empty, digest=step_packets.sha256_hex(empty))
            )


async def _ready_source(sessions, kind):
    from derived_records import BAND
    from test_package_rebuild import _distance_point

    at = T0 + timedelta(hours=10)
    if kind == HEART:
        await store(sessions, "heart-rate", heart("pulse", at=at, beatsPerMinute=63))
    elif kind == STEP:
        await store(sessions, "steps", steps("walk", 300, at, at + timedelta(minutes=5)))
    else:  # two 10:00 rows from one source: one cell
        await store(
            sessions,
            "distance",
            _distance_point("leg", 1000, BAND),
            _distance_point("other-leg", 2000, BAND),
        )
    await package_rebuild._projections(sessions)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("faulty", [False, True])
@pytest.mark.parametrize("kind", [HEART, STEP, "coverage_hours"])
async def test_a_repeated_fill_error_in_a_ready_hour_is_refused(
    package_sessions, monkeypatch, kind, faulty, derived
):
    """The same faulty pass before export and on the rebuild: source and candidate agree, the
    package comparison passes, but the readers would return less than the raw records hold.
    The candidate's ready content is compared with the raw records themselves."""
    await _ready_source(package_sessions, kind)
    if faulty:
        await _same_fault(package_sessions, kind)
    proofs, lines = await _package(package_sessions, derived=derived)
    labels = [line["source_readiness"] for line in lines(REBUILD_KEYS) if line["table"] == kind]
    assert labels == ["ready"]
    await _empty_candidate(package_sessions)
    real = package_rebuild._projections

    async def repeated(sessions):
        await real(sessions)
        if faulty:
            await _same_fault(sessions, kind)

    monkeypatch.setattr(package_rebuild, "_projections", repeated)
    run = rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    if not faulty:
        report = await run
        assert report.raw_checked.get(kind) == 1
        return
    with pytest.raises(RebuildError) as caught:
        await run
    assert (caught.value.code, caught.value.table) == ("cache_content", kind)


# --- Round 11: the first and last representable hours ---------------------------------------


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("edge", ["last", "first"])
async def test_the_edge_hours_of_time_restore(package_sessions, derived, listed, edge):
    """The last representable hour (9999-12-31 23:00 UTC): a pulse, a step and a distance up
    to its last instant the driver stores as a time; the first (0001-01-01 00:00 UTC): a
    distance. Every hour's exclusive stop is the fill's bounded one (the largest datetime for
    the last hour). Not covered, both from before part I: the largest
    datetime itself, which asyncpg writes as PostgreSQL's infinity, and heart or step packets
    of the first hour, which the fills key at datetime.min, written as minus infinity."""
    from datetime import UTC, datetime

    from derived_records import BAND
    from test_package_rebuild import _distance_point

    if edge == "last":
        at = datetime(9999, 12, 31, 23, 10, tzinfo=UTC)
        # The last instant short of datetime.max (which asyncpg sends as infinity).
        until = datetime.max.replace(tzinfo=UTC) - timedelta(microseconds=1)
    else:
        at = datetime(1, 1, 1, 0, 10, tzinfo=UTC)
        until = at + timedelta(minutes=5)
    if edge == "last":
        await store(package_sessions, "heart-rate", heart("pulse", at=at, beatsPerMinute=63))
        await store(package_sessions, "heart-rate", heart("last", at=until, beatsPerMinute=64))
        await store(package_sessions, "steps", steps("walk", 300, at, until))
    leg = _distance_point("leg", 1000, BAND)
    leg["distance"]["interval"] = {"startTime": at.isoformat(), "endTime": until.isoformat()}
    await store(package_sessions, "distance", leg)
    await package_rebuild._projections(package_sessions)
    if not listed:
        for kind in (HEART, STEP, "coverage_hours"):
            await _before_first_fill(package_sessions, kind)
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    tables = (HEART, STEP, "coverage_hours") if edge == "last" else ("coverage_hours",)
    if listed:
        assert all(report.tables[table].keys == 1 for table in tables)
    else:
        assert report.prefilled == dict.fromkeys(tables, 1)
    # One distance cell, bound to raw by the per-cell check either way.
    expected = dict.fromkeys(tables, 1) | {"coverage_windows": 1, "coverage_cells": 1}
    if edge == "last":  # the distance hour 23:00 UTC: no coverage window reaches it
        expected = dict.fromkeys(tables, 1) | {"coverage_unread_hours": 1, "coverage_cells": 1}
    assert dict(report.raw_checked) == expected


# --- Round 11: the reader rule (reader output from the cache equals raw) -------------------


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("faulty", [False, True])
async def test_a_dictionary_source_the_reader_labels_differently_is_refused(
    package_sessions, monkeypatch, faulty, derived
):
    """Two 10:00 distance rows from a source {"version": 1}, exported while dirty. On the
    candidate the dictionary entry keeps the source digest but holds {"version": 1.0}: the
    proofs hash both alike, the reader fingerprints the decoded JSON and labels another
    source than the raw rows give."""
    from sqlalchemy import text
    from test_package_rebuild import _distance_point

    source = {"version": 1}
    await store(
        package_sessions,
        "distance",
        _distance_point("leg", 1000, source),
        _distance_point("other-leg", 2000, source),
    )
    proofs, lines = await _package(package_sessions, derived=derived)
    labels = [line["source_readiness"] for line in lines(REBUILD_KEYS) if line["table"] == COV]
    assert labels == ["stale"]
    await _empty_candidate(package_sessions)
    real = package_rebuild._projections

    async def relabelled(sessions):
        await real(sessions)
        if faulty:
            async with sessions.begin() as session:
                fault = text("""UPDATE coverage_sources SET source = '{"version": 1.0}'::jsonb""")
                await session.execute(fault)

    monkeypatch.setattr(package_rebuild, "_projections", relabelled)
    run = rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    if not faulty:
        report = await run
        assert report.raw_checked.get(COV) == 1
        return
    with pytest.raises(RebuildError) as caught:
        await run
    assert (caught.value.code, caught.value.table) == ("cache_content", COV)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("faulty", [False, True])
async def test_a_canonical_day_stored_unlike_its_fresh_build_is_refused(
    package_sessions, monkeypatch, faulty, derived
):
    """One daily resting pulse of 61. A writer fault saves 88 in the stored stream value at
    the current revision after each real build, before export and again during the rebuild:
    both proofs hash the stored result, derived_range serves 88 while canonical_day gives 61."""
    import copy

    from derived_records import read, summary
    from sqlalchemy import update

    from app.models.derived import DerivedDay
    from app.services.interpretation import derived as days

    kind = "daily-resting-heart-rate"
    await store(package_sessions, kind, summary(kind, beatsPerMinute=61))
    real = days.rebuild_day

    async def build(session, *args, **kwargs):
        result = await real(session, *args, **kwargs)
        if faulty and result.get("result"):
            written = copy.deepcopy(result["result"])
            assert written["streams"][0]["value"] == 61
            written["streams"][0]["value"] = 88
            await session.execute(update(DerivedDay).values(result=written))
        return result

    monkeypatch.setattr(days, "rebuild_day", build)
    await read(package_sessions)
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    run = rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    if not faulty:
        report = await run
        assert report.raw_checked.get("derived_days") == 1
        return
    with pytest.raises(RebuildError) as caught:
        await run
    assert (caught.value.code, caught.value.table) == ("cache_content", "derived_days")


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("hour", [23, 22])
async def test_a_last_hour_read_raw_by_design_restores(package_sessions, derived, hour):
    """A 32-day step ending 9999-12-31 at half past ``hour`` and a short step five minutes past
    it, both deleted at the source: the empty packet is current, the long row still reaches
    the hour, so it is read raw by design and its line says stale. In the last hour (23:00
    UTC) the hour's end must be the bounded one; 22:00 is the control."""
    from datetime import UTC, datetime

    from sqlalchemy import update

    end = datetime(9999, 12, 31, hour, 30, tzinfo=UTC)
    short = end.replace(minute=5)
    await store(
        package_sessions,
        "steps",
        steps("long", 6000, end - timedelta(days=32), end),
        steps("short", 10, short, short + timedelta(minutes=5)),
    )
    async with package_sessions.begin() as session:
        await session.execute(update(RawHealthData).values(source_deleted_at=T0))
    await package_rebuild._projections(package_sessions)
    proofs, lines = await _package(package_sessions, derived=derived)
    bucket = end.replace(minute=0).isoformat(timespec="microseconds")
    labels = {
        line["key"]["bucket"]: line["source_readiness"]
        for line in lines(REBUILD_KEYS)
        if line["table"] == STEP
    }
    assert labels[bucket] == "stale"
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.tables[STEP].raw_by_design >= 1


async def test_the_heart_chart_reads_the_last_hour(package_sessions):
    """The chart walks UTC hours; past the last one there is none, so its walk ends there
    (the reader's own bounded hour, as the fill's) instead of overflowing."""
    from datetime import UTC, datetime

    from app.models.health import HeartRate
    from app.services.readers import DashboardSources, chart_heart_rate_samples

    at = datetime(9999, 12, 31, 23, 10, tzinfo=UTC)
    await store(package_sessions, "heart-rate", heart("pulse", at=at, beatsPerMinute=63))
    await package_rebuild._projections(package_sessions)
    source_filter = DashboardSources().normalized(HeartRate, "heart-rate")
    async with package_sessions() as session:
        found = await chart_heart_rate_samples(
            session, at.replace(minute=0), datetime.max.replace(tzinfo=UTC), source_filter
        )
    assert [bpm for _moment, bpm, _platform in found] == [63]


# --- Round 12: the rule reads through the real raw read paths -------------------------------


def _faulty_cells(real):
    """coverage_maintenance.cells counting two rows as one (a shared builder defect)."""
    from sqlalchemy import func, select

    def cells(data_type, ranges):
        found = real(data_type, ranges).subquery()
        counted = func.least(found.c.counted, 1).label("counted")
        names = ("bucket", "digest", "source", "first_counted")
        rest = ("quarantined", "source_deleted", "superseded")
        return select(*(found.c[n] for n in names), counted, *(found.c[n] for n in rest))

    return cells


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("kind", [HEART, COV])
async def test_a_builder_defect_shared_by_export_and_rebuild_is_caught_by_the_raw_reader(
    package_sessions, monkeypatch, kind, derived
):
    """Class 2 under the boundary (the product's code is trusted), but it shows the rule
    reads through the real raw path: a defect in the shared builder (a pulse of 63 encoded
    as 88; two distance rows counted as one) runs at export and at rebuild, so the package,
    the exporter's fallback and the exact hash all agree, while the reader's raw path does
    not."""
    from dataclasses import replace

    from derived_records import BAND
    from sqlalchemy import update
    from test_package_rebuild import _distance_point

    from app.cli import package_checks
    from app.services.readers import coverage_maintenance, heart_fill

    readers = package_checks.CACHE_READERS
    if kind == HEART:
        real = heart_fill.sample

        def sample(raw_id, source_time, record):
            entry = real(raw_id, source_time, record)
            return None if entry is None else [*entry[:3], float(88).hex(), entry[4]]

        monkeypatch.setattr(heart_fill, "sample", sample)
        monkeypatch.setattr(package_checks, "CACHE_READERS", replace(readers, heart_sample=sample))
        at = T0 + timedelta(hours=10)
        await store(package_sessions, "heart-rate", heart("pulse", at=at, beatsPerMinute=63))
        await package_rebuild._projections(package_sessions)
        async with package_sessions.begin() as session:  # stale: exported through the fallback
            await session.execute(update(HeartHour).values(built_revision=0))
    else:
        cells = _faulty_cells(coverage_maintenance.cells)
        monkeypatch.setattr(coverage_maintenance, "cells", cells)
        monkeypatch.setattr(
            package_checks, "CACHE_READERS", replace(readers, coverage_contents=cells)
        )
        legs = [_distance_point(name, 1000, BAND) for name in ("leg", "other-leg")]
        await store(package_sessions, "distance", *legs)  # exported while dirty
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert (caught.value.code, caught.value.table) == ("cache_content", kind)


# Per table the rule covers: a fault in its stored state, made at the source and again on the
# candidate (so the package comparison passes), that only the rule can refuse.
@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize(
    "table",
    sorted(name for name, entry in VERIFICATION.items() if entry.reader_parity),
)
async def test_the_rule_runs_for_every_table_the_map_says_it_covers(
    package_sessions, monkeypatch, table, derived
):
    if table == "derived_days":
        await test_a_canonical_day_stored_unlike_its_fresh_build_is_refused(
            package_sessions, monkeypatch, True, derived
        )
        return
    await test_a_repeated_fill_error_in_a_ready_hour_is_refused(
        package_sessions, monkeypatch, table, True, derived
    )


# --- Round 13: configured extra types, ties, dense days --------------------------------------


def _extra_points(kind, source):
    """Two 10:00 intervals of a configured extra type, shaped as the product ingests them."""
    from app.google_health.data_types import supported_data_types

    spec = supported_data_types([kind])[kind]
    points = []
    for name, millimeters in (("leg", 1000), ("other-leg", 2000)):
        at = T0 + timedelta(hours=10)
        points.append(
            {
                "name": f"synthetic/{kind}/{name}",
                "dataSource": source,
                spec.payload_key: {
                    "interval": {
                        "startTime": at.isoformat(),
                        "endTime": (at + timedelta(minutes=30)).isoformat(),
                    },
                    "millimeters": millimeters,
                },
            }
        )
    return spec, points


def _configured(monkeypatch, *kinds):
    """This installation's settings with ``kinds`` configured as extra data types."""
    from app.core.config import Settings

    settings = Settings(_env_file=None, extra_data_types=list(kinds))
    monkeypatch.setattr(package_rebuild, "get_settings", lambda: settings, raising=False)


@pytest.mark.parametrize("derived", [True, False])
async def test_a_configured_extra_type_restores(package_sessions, monkeypatch, derived):
    """Two intervals of a configured extra type, ingested through the product's write path:
    the rebuild knows the type as the installation does, and a type no configuration names
    is still refused."""
    from app.services.archive import store_records

    spec, points = _extra_points("test-distance", {"version": 1})
    async with package_sessions.begin() as session:
        await store_records(session, spec, points)
    await package_rebuild._projections(package_sessions)
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    _configured(monkeypatch, "test-distance")
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    # As ingestion does, the extra intervals normalize to scalar metrics.
    assert report.raw.rebuilt == {"scalar_metrics": 2} and report.tables["scalar_metrics"].keys == 2
    await _empty_candidate(package_sessions)
    _configured(monkeypatch)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert caught.value.code == "unknown_raw_type"


async def _dictionary_fault(sessions):
    from sqlalchemy import text

    async with sessions.begin() as session:
        fault = text("""UPDATE coverage_sources SET source = '{"version": 1.0}'::jsonb""")
        await session.execute(fault)


async def _coverage_rebuild(sessions, monkeypatch, derived, faulty):
    """Export while dirty (the line is stale), rebuild; with ``faulty`` the candidate's
    dictionary entry holds {"version": 1.0} under the digest of {"version": 1}."""
    proofs, lines = await _package(sessions, derived=derived)
    await _empty_candidate(sessions)
    real = package_rebuild._projections

    async def projections(candidate):
        await real(candidate)
        if faulty:
            await _dictionary_fault(candidate)

    monkeypatch.setattr(package_rebuild, "_projections", projections)
    return rebuild_core(sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("faulty", [False, True])
async def test_a_configured_extra_types_coverage_is_read_as_the_api_reads_it(
    package_sessions, monkeypatch, faulty, derived
):
    from app.services.archive import store_records

    spec, points = _extra_points("test-distance", {"version": 1})
    async with package_sessions.begin() as session:
        await store_records(session, spec, points)
    _configured(monkeypatch, "test-distance")
    run = await _coverage_rebuild(package_sessions, monkeypatch, derived, faulty)
    if not faulty:
        report = await run
        assert report.raw_checked.get("coverage_windows") == 1
        assert "coverage_unread_hours" not in report.raw_checked
        return
    with pytest.raises(RebuildError) as caught:
        await run
    assert (caught.value.code, caught.value.table) == ("cache_content", COV)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("hour", [1, 13])
async def test_the_calendars_last_day_is_read_through_the_window_that_reaches_it(
    package_sessions, monkeypatch, hour, derived
):
    """9999-12-31 has no UTC coverage window, but the westernmost zone's 9999-12-30 reaches
    its hours up to 12:00 UTC. From 12:00 UTC no coverage window can reach the hour (every
    window ends at a local midnight no later than 9999-12-31 00:00 local, at most twelve
    hours behind UTC): it is counted unread there. The dictionary fault is refused in both,
    by the per-cell binding check, which needs no window."""
    from datetime import UTC, datetime

    from test_package_rebuild import _distance_point

    at = datetime(9999, 12, 31, hour, 10, tzinfo=UTC)
    legs = []
    for name in ("leg", "other-leg"):
        leg = _distance_point(name, 1000, {"version": 1})
        leg["distance"]["interval"] = {
            "startTime": at.isoformat(),
            "endTime": (at + timedelta(minutes=5)).isoformat(),
        }
        legs.append(leg)
    await store(package_sessions, "distance", *legs)
    run = await _coverage_rebuild(package_sessions, monkeypatch, derived, True)
    with pytest.raises(RebuildError) as caught:
        await run
    # Read at 01:10 (the reader's labels differ first); at 13:10 the dictionary entry is found
    # filed under another source's digest.
    table = COV if hour == 1 else "coverage_sources"
    assert (caught.value.code, caught.value.table) == ("cache_content", table)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("faulty", [False, True])
async def test_a_dense_day_past_the_readers_limit_restores(
    package_sessions, monkeypatch, faulty, derived
):
    """More rows in one day than the coverage reader's limit (lowered here from 100,000 to 2,
    with three rows): both of its reads report the limit, which is agreement on that read; the
    per-cell binding check does not depend on the limit, so the dictionary fault is
    still refused, and a healthy dense day restores."""
    from test_package_rebuild import _distance_point

    from app.services.synchronization import retrieval_coverage

    monkeypatch.setattr(retrieval_coverage, "MAX_RECORDS", 2)
    names = ("leg", "other-leg", "third-leg")
    await store(
        package_sessions, "distance", *(_distance_point(n, 1000, {"version": 1}) for n in names)
    )
    run = await _coverage_rebuild(package_sessions, monkeypatch, derived, faulty)
    if not faulty:
        report = await run
        assert report.raw_checked.get("coverage_windows") == 1
        return
    with pytest.raises(RebuildError) as caught:
        await run
    # Both reads stop at the limit (agreement): the dictionary entry is checked on its own.
    assert (caught.value.code, caught.value.table) == ("cache_content", "coverage_sources")


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("descending", [False, True])
async def test_heart_samples_at_one_instant_restore_whatever_their_ids(
    package_sessions, monkeypatch, descending, derived
):
    """Two pulses at the same instant, written through the product's ingestion with raw ids
    ascending or descending: the packet and the raw read order them alike (time, then id)."""
    from uuid import UUID

    from app.services.archive import storage

    make = storage._raw_row
    ids = iter([2, 1] if descending else [1, 2])

    def numbered(*args, **kwargs):
        return {**make(*args, **kwargs), "id": UUID(int=next(ids))}

    monkeypatch.setattr(storage, "_raw_row", numbered)
    at = T0 + timedelta(hours=10, minutes=5)
    await store(package_sessions, "heart-rate", heart("first", at=at, beatsPerMinute=63))
    await store(package_sessions, "heart-rate", heart("second", at=at, beatsPerMinute=81))
    monkeypatch.setattr(storage, "_raw_row", make)
    await package_rebuild._projections(package_sessions)
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.raw_checked.get(HEART) == 1


# --- Round 13: healthy archives at the rule's corners (the sweep's table) --------------------


async def _rebuilt(sessions, derived):
    proofs, lines = await _package(sessions, derived=derived)
    await _empty_candidate(sessions)
    return await rebuild_core(sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)


@pytest.mark.parametrize("derived", [True, False])
async def test_steps_starting_at_one_instant_restore_whatever_their_ids(
    package_sessions, monkeypatch, derived
):
    """Two steps starting at the same instant, raw ids descending, written by ingestion."""
    from uuid import UUID

    from app.services.archive import storage

    make = storage._raw_row
    ids = iter([2, 1])
    monkeypatch.setattr(
        storage, "_raw_row", lambda *a, **k: {**make(*a, **k), "id": UUID(int=next(ids))}
    )
    at = T0 + timedelta(hours=10, minutes=5)
    await store(package_sessions, "steps", steps("first", 30, at, at + timedelta(minutes=5)))
    await store(package_sessions, "steps", steps("second", 70, at, at + timedelta(minutes=9)))
    monkeypatch.setattr(storage, "_raw_row", make)
    await package_rebuild._projections(package_sessions)
    report = await _rebuilt(package_sessions, derived)
    assert report.raw_checked.get(STEP) == 1


@pytest.mark.parametrize("derived", [True, False])
async def test_hours_holding_only_deleted_records_restore_empty_on_both_paths(
    package_sessions, derived
):
    """A pulse, a step and a distance, each deleted at the source: the packets are empty, the
    cell holds only the deleted class, and every reader returns nothing on both paths."""
    from sqlalchemy import update
    from test_package_rebuild import _distance_point

    at = T0 + timedelta(hours=10, minutes=5)
    await store(package_sessions, "heart-rate", heart("pulse", at=at, beatsPerMinute=63))
    await store(package_sessions, "steps", steps("walk", 30, at, at + timedelta(minutes=5)))
    await store(package_sessions, "distance", _distance_point("leg", 1000, {"version": 1}))
    async with package_sessions.begin() as session:
        await session.execute(update(RawHealthData).values(source_deleted_at=T0))
    await package_rebuild._projections(package_sessions)
    report = await _rebuilt(package_sessions, derived)
    assert {name: report.raw_checked.get(name) for name in (HEART, STEP, COV)} == {
        HEART: 1,
        STEP: 1,
        COV: 1,
    }


@pytest.mark.parametrize("derived", [True, False])
async def test_registered_days_without_records_and_tied_summaries_restore(
    package_sessions, derived
):
    """Three registered days with no record (an empty result on both paths), one of them
    holding two resting summaries from two sources (a tie on the day)."""
    from datetime import date

    from derived_records import read, summary

    from app.services.interpretation.derived import register_range

    kind = "daily-resting-heart-rate"
    other = {"platform": "OTHER", "device": {"displayName": "Synthetic watch"}}
    await store(
        package_sessions,
        kind,
        summary(kind, "one", beatsPerMinute=61),
        summary(kind, "two", source=other, beatsPerMinute=63),
    )
    day = date.fromisoformat(T0.date().isoformat())
    async with package_sessions.begin() as session:
        await register_range(session, day - timedelta(days=2), day, "UTC")
    await read(package_sessions, first=day - timedelta(days=2), last=day)
    report = await _rebuilt(package_sessions, derived)
    assert report.raw_checked.get("derived_days") == 3


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("edge", ["first", "last"])
async def test_the_calendars_edge_days_restore(package_sessions, derived, edge):
    """Days 0001-01-01 and 0001-01-02, or 9999-12-29 and 9999-12-30, in UTC, registered and
    built by the product; both are compared with a fresh build. (9999-12-31 cannot be
    registered: register_range overflows on the day after it.)"""
    from datetime import date

    from derived_records import read

    from app.services.interpretation.derived import register_range

    first, last = (date(1, 1, 1), date(1, 1, 2))
    if edge == "last":
        first, last = date(9999, 12, 29), date(9999, 12, 30)
    async with package_sessions.begin() as session:
        await register_range(session, first, last, "UTC")
    await read(package_sessions, first=first, last=last)
    report = await _rebuilt(package_sessions, derived)
    assert report.raw_checked == {"derived_days": 2}


# --- Round 13, class 2: the reader comparisons' own catch, apart from the exact hash ----------


@pytest.mark.parametrize("kind", [HEART, STEP])
async def test_the_reader_comparison_alone_refuses_an_emptied_packet(package_sessions, kind):
    """The reader paths on their own (the exact hash is not consulted here): an emptied,
    current, correctly checksummed packet reads differently from raw."""
    from app.cli import package_reader_rule

    await _ready_source(package_sessions, kind)
    start = T0 + timedelta(hours=10)
    async with package_sessions() as session:
        if kind == HEART:
            await package_reader_rule._heart(session, start)
        else:
            assert await package_reader_rule._steps(session, start, start + timedelta(hours=1))
    await _same_fault(package_sessions, kind)
    async with package_sessions() as session:
        with pytest.raises(package_reader_rule.ReaderMismatch) as caught:
            if kind == HEART:
                await package_reader_rule._heart(session, start)
            else:
                await package_reader_rule._steps(session, start, start + timedelta(hours=1))
    assert str(caught.value) == kind


async def test_the_shorter_windows_of_an_hour_read_raw_by_design_are_counted_and_read(
    package_sessions,
):
    """The evening hour: a short step 18:10-18:20, a 32-day step from 18:45 (the full hour
    reads raw by design). Exactly one shorter window, 18:00-18:45, is served by the packet;
    it is read from packets and raw, and an emptied packet is refused there."""
    from datetime import UTC

    from app.cli import package_reader_rule

    evening = T0 + timedelta(hours=18)
    short = evening + timedelta(minutes=10)
    long = evening + timedelta(minutes=45)
    await store(
        package_sessions,
        "steps",
        steps("short", 10, short, short + timedelta(minutes=10)),
        steps("long", 6000, long, long + timedelta(days=32)),
    )
    await package_rebuild._projections(package_sessions)
    async with package_sessions() as session:
        assert await package_reader_rule._by_design(session, evening.astimezone(UTC)) == 1
    await _same_fault(package_sessions, STEP)
    async with package_sessions() as session:
        with pytest.raises(package_reader_rule.ReaderMismatch):
            await package_reader_rule._by_design(session, evening.astimezone(UTC))


# --- Round 14: every cell's dictionary binding against raw -----------------------------------

_A, _B, _C = {"version": 1}, {"version": 1.0}, {"version": 2}


async def _legs(sessions, hours_and_sources):
    """Distance intervals written by ingestion: for each (UTC hour, sources), one row per source
    starting at five past that hour (tied first starts within the hour)."""
    from datetime import UTC, datetime

    from test_package_rebuild import _distance_point

    legs = []
    for hour, sources in hours_and_sources:
        at = (hour if isinstance(hour, datetime) else T0 + timedelta(hours=hour)).astimezone(UTC)
        at += timedelta(minutes=5)
        for n, source in enumerate(sources):
            leg = _distance_point(f"leg-{at:%Y%m%d%H}-{n}", 1000 + n, source)
            leg["distance"]["interval"] = {
                "startTime": at.isoformat(),
                "endTime": (at + timedelta(minutes=5)).isoformat(),
            }
            legs.append(leg)
    await store(sessions, "distance", *legs)


async def _rotate_dictionary(sessions, sources):
    """The candidate's dictionary values rotated among ``sources`` under their own digests."""
    import json

    from sqlalchemy import Text, cast, select, update

    from app.models.coverage_projection import CoverageSource

    async with sessions.begin() as session:
        entries = select(CoverageSource.digest, cast(CoverageSource.source, Text))
        by_text = {text: digest for digest, text in (await session.execute(entries)).all()}
        # jsonb's own text: a space after each separator, numbers as written (1 and 1.0 apart).
        digests = [by_text[json.dumps(source)] for source in sources]
        for digest, source in zip(digests, sources[1:] + sources[:1], strict=True):
            await session.execute(
                update(CoverageSource).where(CoverageSource.digest == digest).values(source=source)
            )


async def _swap_counts(sessions, hour):
    """Within one hour, the counted classes of its two cells exchanged."""
    from sqlalchemy import select, update

    from app.models.coverage_projection import CoverageHour

    bucket = T0 + timedelta(hours=hour)
    async with sessions.begin() as session:
        cells = (
            await session.execute(
                select(CoverageHour.source_digest, CoverageHour.counted).where(
                    CoverageHour.bucket == bucket
                )
            )
        ).all()
        (first, a), (second, b) = cells
        for digest, counted in ((first, b), (second, a)):
            await session.execute(
                update(CoverageHour)
                .where(CoverageHour.bucket == bucket, CoverageHour.source_digest == digest)
                .values(counted=counted)
            )


# case: (rows, fault, refusal at the default limit, refusal with the reader's limit at 2).
# A and B differ only as the reader serves them (1 and 1.0): the semantic hash equates them.
# A swap of their dictionary values is found by the entries' own digests (coverage_sources)
# unless the reader's presence differs first (unequal totals, read within the limit). A fault
# that changes semantic values is refused first by the package comparison (semantic_digest).
_SWAPS = {
    # A,A,B at 10 and A,B,B at 14: every window total stays equal under a dictionary swap.
    "dictionary": (
        [(10, [_A, _A, _B]), (14, [_A, _B, _B])],
        ("rotate", [_A, _B]),
        ("cache_content", "coverage_sources"),
        ("cache_content", "coverage_sources"),
    ),
    "one_hour": (
        [(10, [_A, _A, _B]), (14, [_A, _B, _B])],
        ("counts", 10),
        ("semantic_digest", COV),
        ("semantic_digest", COV),
    ),
    "totals_differ": (
        [(10, [_A, _A, _B])],
        ("rotate", [_A, _B]),
        ("cache_content", COV),
        ("cache_content", "coverage_sources"),
    ),
    "three_sources": (
        [(10, [_A, _B, _B, _C]), (14, [_C, _C, _A])],
        ("rotate", [_A, _B, _C]),
        ("semantic_digest", COV),
        ("semantic_digest", COV),
    ),
}


async def _binding_rebuild(sessions, monkeypatch, derived, fault):
    proofs, lines = await _package(sessions, derived=derived)
    await _empty_candidate(sessions)
    real = package_rebuild._projections

    async def projections(candidate):
        await real(candidate)
        if fault is not None:
            kind, argument = fault
            if kind == "rotate":
                await _rotate_dictionary(candidate, argument)
            else:
                await _swap_counts(candidate, argument)

    monkeypatch.setattr(package_rebuild, "_projections", projections)
    return rebuild_core(sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("limit", [None, 2])
@pytest.mark.parametrize("faulty", [False, True])
@pytest.mark.parametrize("case", sorted(_SWAPS))
async def test_every_cells_dictionary_binding_is_checked_against_raw(
    package_sessions, monkeypatch, case, faulty, limit, derived
):
    """Exported while dirty; on the candidate a stored-state fault in the cells or the
    dictionary: refused in every case, at the reader's default limit and with it lowered to 2
    (both of its reads then stop at the limit): the binding check does not depend on it."""
    from app.services.synchronization import retrieval_coverage

    if limit is not None:
        monkeypatch.setattr(retrieval_coverage, "MAX_RECORDS", limit)
    rows, fault, at_default, at_limit = _SWAPS[case]
    refusal = at_default if limit is None else at_limit
    await _legs(package_sessions, rows)
    run = await _binding_rebuild(package_sessions, monkeypatch, derived, fault if faulty else None)
    if not faulty:
        report = await run
        cells = sum(len(set(map(str, sources))) for _hour, sources in rows)
        assert report.raw_checked["coverage_cells"] == cells
        return
    with pytest.raises(RebuildError) as caught:
        await run
    assert (caught.value.code, caught.value.table) == refusal


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("faulty", [False, True])
async def test_a_dictionary_swap_in_hours_no_window_reaches_is_refused(
    package_sessions, monkeypatch, faulty, derived
):
    """The same swap at 9999-12-31 13:00 and 14:00 UTC, which no coverage window reaches."""
    from datetime import UTC, datetime

    hours = [datetime(9999, 12, 31, 13, tzinfo=UTC), datetime(9999, 12, 31, 14, tzinfo=UTC)]
    await _legs(package_sessions, [(hours[0], [_A, _A, _B]), (hours[1], [_A, _B, _B])])
    fault = ("rotate", [_A, _B]) if faulty else None
    run = await _binding_rebuild(package_sessions, monkeypatch, derived, fault)
    if not faulty:
        report = await run
        assert report.raw_checked["coverage_unread_hours"] == 2
        assert report.raw_checked["coverage_cells"] == 4
        return
    with pytest.raises(RebuildError) as caught:
        await run
    # No window reads these hours: the swapped entries are found by their own digests.
    assert (caught.value.code, caught.value.table) == ("cache_content", "coverage_sources")


@pytest.mark.parametrize("derived", [True, False])
async def test_a_daily_type_on_the_calendars_last_utc_day_is_unread(package_sessions, derived):
    """The coverage reader reads daily types over whole UTC days whatever the zone, and no
    representable UTC window holds 9999-12-31: the day is counted unread for them (the
    westernmost zone's window reads 9999-12-30 there), and its cell is bound to raw."""
    from datetime import date

    from derived_records import summary

    kind = "daily-vo2-max"
    await store(package_sessions, kind, summary(kind, day=date(9999, 12, 31), vo2Max=40))
    report = await _rebuilt(package_sessions, derived)
    assert report.raw_checked["coverage_unread_hours"] == 1
    assert "coverage_windows" not in report.raw_checked
    assert report.raw_checked["coverage_cells"] == 1


# --- Round 15: raw reads in the stored form's total order ------------------------------------


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("descending", [False, True])
@pytest.mark.parametrize("count", [65535, 65536])
async def test_a_step_hour_whose_sum_depends_on_order_restores(
    package_sessions, monkeypatch, count, descending, derived
):
    """65,536 steps over 10:00-11:00 and three one-step intervals of about 38 hours ending a
    microsecond into 10:00, one platform, written by ingestion with ids ascending or
    descending: the packet meets the long intervals first (earliest start), and the compensated
    hourly total depends on that order in its last bits. The raw read now orders as the packet
    does (start, key, id), so the totals match exactly; 65,535 is the control."""
    from uuid import UUID

    from app.services.archive import storage

    hour = T0 + timedelta(hours=10)
    edge = hour + timedelta(microseconds=1)
    lengths = (137438953555, 137438953494, 137438953367)
    records = [steps("fast", count, hour, hour + timedelta(hours=1))]
    records += [steps(f"slow-{n}", 1, edge - timedelta(microseconds=n), edge) for n in lengths]
    make = storage._raw_row
    ids = iter(range(len(records), 0, -1) if descending else range(1, len(records) + 1))
    monkeypatch.setattr(
        storage, "_raw_row", lambda *a, **k: {**make(*a, **k), "id": UUID(int=next(ids))}
    )
    await store(package_sessions, "steps", *records)
    monkeypatch.setattr(storage, "_raw_row", make)
    await package_rebuild._projections(package_sessions)
    report = await _rebuilt(package_sessions, derived)
    assert report.raw_checked[STEP] == 40  # every hour the long intervals touch, 10:00 too


# --- Round 15: no derived row on the candidate left unverified -------------------------------


async def _clone(session, model, changes):
    """A copy of the table's first row with ``changes``: an extra row nothing refers to."""
    from sqlalchemy import insert, select

    table = model.__table__
    row = (await session.execute(select(table).limit(1))).mappings().first()
    await session.execute(insert(table).values({**dict(row), **changes}))


async def _plant(sessions, table):
    """One extra, unreferenced, wrong row in ``table`` on the candidate, after its fill."""
    from uuid import uuid4

    from app.models.coverage_projection import CoverageHour, CoverageSource
    from app.models.derived import DerivedDay
    from app.models.garmin_tracks import GarminTrack, GarminTrackSession
    from app.models.health import Distance, HeartRate, Steps
    from app.models.step_projection import StepHour

    away = T0 + timedelta(days=3, hours=4)  # an hour no raw row reaches
    async with sessions.begin() as session:
        if table in {"steps", "heart_rate", "distance"}:
            model = {"steps": Steps, "heart_rate": HeartRate, "distance": Distance}[table]
            await _clone(session, model, {"id": uuid4(), "google_data_point_id": "planted"})
        elif table == "derived_days":
            await _clone(session, DerivedDay, {"day": (T0 + timedelta(days=3)).date()})
        elif table == HEART:
            await _clone(session, HeartHour, {"bucket": away})
        elif table == STEP:
            await _clone(session, StepHour, {"bucket": away})
        elif table == "coverage_effective":
            await _clone(session, CoverageHour, {"bucket": away})
        elif table == "coverage_negative":
            await _clone(session, CoverageHour, {"bucket": away, "counted": -1})
        elif table == "coverage_mixed":
            await _clone(session, CoverageHour, {"bucket": away, "counted": 1, "quarantined": -1})
        elif table == "coverage_retired":
            zero = dict.fromkeys(("counted", "quarantined", "source_deleted", "superseded"), 0)
            await _clone(session, CoverageHour, {"bucket": away, **zero})
        elif table == "coverage_sources":
            # Filed under the digest of {"version": 3}, holding {"version": 1}; no cell uses it.
            import hashlib

            digest = hashlib.sha256(b'{"version": 3}').hexdigest()
            session.add(CoverageSource(digest=digest, source={"version": 1}))
        elif table == "garmin_tracks":
            await _clone(session, GarminTrack, {"method_version": 2})  # another method
        elif table == "garmin_track_sessions":
            await _clone(session, GarminTrackSession, {"source_record_id": "planted"})
        else:
            raise AssertionError(table)


# Planted row: (refusal, table it names). Each derived table's completeness argument is
# made when the table is added; this pins that an extra row nothing refers to never passes.
_PLANTED = {
    # The package comparison's key sums cover every row of a normalized table or of days.
    "steps": ("semantic_digest", "steps"),
    "heart_rate": ("semantic_digest", "heart_rate"),
    "distance": ("semantic_digest", "distance"),
    "derived_days": ("semantic_digest", "derived_days"),
    # A candidate-only hour must give exactly what the raw rows give.
    HEART: ("unlisted_cache", HEART),
    STEP: ("unlisted_cache", STEP),
    # A candidate-only effective cell (each count on its own) must equal the raw fallback.
    "coverage_effective": ("rebuild_keys", COV),
    "coverage_negative": ("rebuild_keys", COV),
    "coverage_mixed": ("rebuild_keys", COV),
    # A retired cell must be retired as the fill retires one (no first counted time).
    "coverage_retired": ("cache_content", COV),
    # Every dictionary entry, used or not, must be filed under its own source's digest.
    "coverage_sources": ("cache_content", "coverage_sources"),
    # Every pack and link the package does not list is derived again from a retained file.
    "garmin_tracks": ("unverified_fill", "garmin_tracks"),
    "garmin_track_sessions": ("unverified_fill", "garmin_track_sessions"),
}


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("table", sorted(_PLANTED))
async def test_an_unreferenced_wrong_row_in_a_derived_table_is_refused(
    package_sessions, monkeypatch, table, derived
):
    import fit_factory
    from derived_records import read

    from app.services.providers.fit_import import import_fit_bytes

    at = T0 + timedelta(hours=10, minutes=5)
    await store(package_sessions, "heart-rate", heart("pulse", at=at, beatsPerMinute=63))
    await store(package_sessions, "steps", steps("walk", 30, at, at + timedelta(minutes=5)))
    await _legs(package_sessions, [(10, [_A, _B])])
    async with package_sessions.begin() as session:
        await import_fit_bytes(session, fit_factory.activity())
    await package_rebuild._projections(package_sessions)
    await read(package_sessions)
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    # Planted after the step that writes the table: days after the day builds, the rest after
    # the projections.
    step = "_days" if table == "derived_days" else "_projections"
    real = getattr(package_rebuild, step)

    async def planted(sessions, *args):
        result = await real(sessions, *args)
        await _plant(sessions, table)
        return result

    monkeypatch.setattr(package_rebuild, step, planted)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert (caught.value.code, caught.value.table) == _PLANTED[table]
