"""Part I: FIT route packs and workout links the package does not list are fills.

Invented values only. Ingestion derives a manual upload's route pack and workout links inside
a savepoint; a projection failure leaves the upload archived and the work deferred to a later
fill. A package exported before that fill lists neither; the rebuild derives both from the
retained file. Such keys are checked again from the file's bytes and counted, never compared
against keys the package lists, whose values stay fatal.
"""

import fit_factory
import pytest
from sqlalchemy import delete, select
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_rebuild import OPTIONS, _empty_candidate, _package

from app.cli import package_rebuild
from app.cli.package_rebuild import quarantine_marks, rebuild_core
from app.models.garmin_tracks import GarminTrack, GarminTrackSession
from app.services.archive.package.rebuild_normalized import RebuildError
from app.services.providers import garmin_tracks
from app.services.providers.fit_import import import_fit_bytes

TRACKS, LINKS = "garmin_tracks", "garmin_track_sessions"


async def _deferred(sessions, monkeypatch, what):
    """A manual upload whose route work is deferred (``defer``), or whose pack or links a
    failed fill never wrote (``track``, ``link``)."""

    async def fail(*_args):
        raise RuntimeError("synthetic projection failure")

    with monkeypatch.context() as patch:
        if what == "defer":
            patch.setattr(garmin_tracks, "project_track", fail)
        async with sessions.begin() as session:
            await import_fit_bytes(session, fit_factory.activity())
            if what == "track":
                await session.execute(delete(GarminTrack))
            if what == "link":
                await session.execute(delete(GarminTrackSession))


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize(
    ("what", "filled"),
    [("defer", {TRACKS: 1, LINKS: 1}), ("track", {TRACKS: 1}), ("link", {LINKS: 1})],
)
async def test_routes_deferred_at_export_are_filled_from_the_retained_file(
    package_sessions, monkeypatch, what, filled, derived
):
    await _deferred(package_sessions, monkeypatch, what)
    proofs, lines = await _package(package_sessions, derived=derived)
    for table in filled:
        assert proofs.ledger.digests[table][0] == 0
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert dict(report.filled) == filled
    for table in filled:
        assert report.tables[table].keys == 0
    async with package_sessions() as session:
        assert (await session.scalars(select(GarminTrack))).one().status == "ready"
        assert (await session.scalars(select(GarminTrackSession))).one()


async def test_a_filled_route_unlike_its_retained_file_is_refused(package_sessions, monkeypatch):
    await _deferred(package_sessions, monkeypatch, "defer")
    proofs, lines = await _package(package_sessions)
    await _empty_candidate(package_sessions)
    real = garmin_tracks.rebuild_tracks

    async def wrong(sessions):
        count = await real(sessions)
        async with sessions.begin() as session:
            track = (await session.scalars(select(GarminTrack))).one()
            track.summary = {"invented": 1}
        return count

    monkeypatch.setattr(package_rebuild.garmin_tracks, "rebuild_tracks", wrong)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert (caught.value.code, caught.value.table) == ("unverified_fill", TRACKS)


async def test_a_listed_route_the_rebuild_lacks_stays_fatal(package_sessions, monkeypatch):
    async with package_sessions.begin() as session:
        await import_fit_bytes(session, fit_factory.activity())
    proofs, lines = await _package(package_sessions)
    assert proofs.ledger.digests[TRACKS][0] == 1
    await _empty_candidate(package_sessions)

    async def nothing(_sessions):
        return 0

    monkeypatch.setattr(package_rebuild.garmin_tracks, "rebuild_tracks", nothing)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert (caught.value.code, caught.value.table) == ("semantic_digest", LINKS)


@pytest.mark.parametrize("derived", [True, False])
async def test_a_fill_equal_only_under_python_equality_is_refused(
    package_sessions, monkeypatch, derived
):
    """JSON false is not the number 0 to the package's semantic hash, though Python's dict
    equality says they are equal: a fill is held to the typed hash of what the file gives."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.services.archive.package.semantic_json import value_digest

    await _deferred(package_sessions, monkeypatch, "defer")
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    real = garmin_tracks.rebuild_tracks

    async def falsy(sessions):
        count = await real(sessions)
        async with sessions.begin() as session:
            track = (await session.scalars(select(GarminTrack))).one()
            original = track.summary
            changed = original | {"distance": False}
            assert original["distance"] == 0 and original == changed
            assert value_digest(original) != value_digest(changed)
            track.summary = changed
            flag_modified(track, "summary")
        return count

    monkeypatch.setattr(package_rebuild.garmin_tracks, "rebuild_tracks", falsy)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert (caught.value.code, caught.value.table) == ("unverified_fill", TRACKS)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("replaced", [False, True])
async def test_a_filled_link_matching_no_workout_is_counted(package_sessions, derived, replaced):
    """A retained file whose records do not match the archived workout (only the file was
    replaced): its link is what the file derives, but no workout carries it. Counted."""
    from dataclasses import replace as with_records

    from app.services.providers.fit_import import import_fit, parse_fit

    data = fit_factory.activity(bpm=153, serial=4321)
    async with package_sessions.begin() as session:
        if replaced:
            other = parse_fit(fit_factory.activity()).records
            await import_fit(session, with_records(parse_fit(data), records=other))
        else:
            await import_fit_bytes(session, data)
        await session.execute(delete(GarminTrack))
        await session.execute(delete(GarminTrackSession))
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert dict(report.filled) == {TRACKS: 1, LINKS: 1}
    assert report.unmatched_links == int(replaced)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("lost", ["pack", "link", "parse"])
async def test_a_failed_or_lost_fill_is_missing_not_unchecked(
    package_sessions, monkeypatch, derived, lost
):
    """The upload's route work was deferred at export; on the candidate the pack or the link
    is lost, or the workout no longer parses. Only surviving additions were checked: now the
    candidate must hold exactly what the retained files call for."""
    from app.services.providers.fit_decode import FitError

    await _deferred(package_sessions, monkeypatch, "defer")
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    real = garmin_tracks.rebuild_tracks
    if lost == "parse":

        def unreadable(_data):
            raise FitError("synthetic parse failure")

        monkeypatch.setattr(garmin_tracks, "parse_fit", unreadable)

    async def losing(sessions):
        count = await real(sessions)
        if lost in {"pack", "link"}:
            model = GarminTrack if lost == "pack" else GarminTrackSession
            async with sessions.begin() as session:
                await session.execute(delete(model))
        return count

    monkeypatch.setattr(package_rebuild.garmin_tracks, "rebuild_tracks", losing)
    if lost == "parse":
        # Indistinguishable from a legacy upload that never parsed (the fill skips those):
        # counted, and the result is partial.
        report = await rebuild_core(
            package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS
        )
        assert report.unparsed_uploads == 1 and report.partially_verified
        assert dict(report.filled) == {TRACKS: 1}
        return
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert (caught.value.code, caught.value.table) == (
        "route_set",
        TRACKS if lost == "pack" else LINKS,
    )


async def _oversized_legacy_upload(sessions):
    """A digest-valid manual upload two bytes over today's limit (admitted as archived)."""
    import base64
    import hashlib

    from app.core.fit import FIT_FILE, FIT_SOURCE, MAX_FIT_BYTES
    from app.services.archive import store_records

    data = b"0" * (MAX_FIT_BYTES + 2)
    digest = hashlib.sha256(data).hexdigest()
    body = {
        "sha256": digest,
        "encoding": "base64",
        "body": base64.b64encode(data).decode("ascii"),
        "parserVersion": 1,
    }
    payload = {"name": f"garmin-fit:file:{digest}", FIT_FILE.json_key: body}
    async with sessions.begin() as session:
        await store_records(session, FIT_FILE, [payload], source=FIT_SOURCE)


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("case", ["read_failure", "oversized"])
async def test_an_upload_whose_bytes_cannot_be_read_is_counted_not_silent(
    package_sessions, monkeypatch, derived, case
):
    """Both the fill and the enumeration of expected routes skip an upload whose bytes do not
    read (the size guard stays): it is counted, with its reason kept apart from a parse
    failure, and the result is partial."""
    if case == "read_failure":
        await _deferred(package_sessions, monkeypatch, "defer")
    else:
        await _oversized_legacy_upload(package_sessions)
    proofs, lines = await _package(package_sessions, derived=derived)
    await _empty_candidate(package_sessions)
    if case == "read_failure":

        def unreadable(_payload):
            raise garmin_tracks.FitError("synthetic read failure")

        monkeypatch.setattr(garmin_tracks, "imported_bytes", unreadable)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert (report.unreadable_uploads, report.unparsed_uploads) == (1, 0)
    assert report.partially_verified
    assert not report.filled


@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("swapped", [False, True])
async def test_a_listed_pack_holding_another_recordings_samples_is_refused(
    package_sessions, monkeypatch, swapped, derived
):
    """Two otherwise identical activities, pulses 120 and 88. The pack under the first file's
    key holds the second's sample blob, at the source and again on the candidate: the
    package lists it with the same values, yet the track reader would serve the other
    recording. A listed pack is checked against its retained file as a fill is."""
    from sqlalchemy import update

    first, second = fit_factory.activity(bpm=120), fit_factory.activity(bpm=88, serial=4343)
    async with package_sessions.begin() as session:
        await import_fit_bytes(session, first)
        await import_fit_bytes(session, second)

    async def swap(sessions):
        import hashlib

        keys = [hashlib.sha256(data).hexdigest() for data in (first, second)]
        async with sessions.begin() as session:
            blob = await session.scalar(
                select(GarminTrack.samples).where(GarminTrack.source_sha256 == keys[1])
            )
            await session.execute(
                update(GarminTrack).where(GarminTrack.source_sha256 == keys[0]).values(samples=blob)
            )

    if swapped:
        await swap(package_sessions)
    proofs, lines = await _package(package_sessions, derived=derived)
    assert proofs.ledger.digests[TRACKS][0] == 2  # both packs are listed
    await _empty_candidate(package_sessions)
    real = garmin_tracks.rebuild_tracks

    async def rebuilt(sessions):
        count = await real(sessions)
        if swapped:
            await swap(sessions)
        return count

    monkeypatch.setattr(package_rebuild.garmin_tracks, "rebuild_tracks", rebuilt)
    run = rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    if not swapped:
        report = await run
        # Both packs listed and checked: nothing filled (cache labels may still be counted).
        assert not report.filled and report.tables[TRACKS].keys == 2
        return
    with pytest.raises(RebuildError) as caught:
        await run
    assert (caught.value.code, caught.value.table) == ("cache_content", TRACKS)
