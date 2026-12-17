"""Part I, round 4: hour caches, coverage cells and split members against the packaged rows.

Invented values only. Synthetic packages (tests/test_package_verify.package) carry the source's
real derived rows and proof members, so E and H1 accept them. The test engine has no packet or
cell triggers: packets and cells are written here as a correct maintenance pass would, on the
source and, through the replay hook, on the candidate.
"""

import json
from datetime import timedelta
from hashlib import sha256

import pytest
from derived_records import DAY, T0, read, steps, store
from sqlalchemy import delete, select, update
from support.pg_backend import BACKEND
from test_heart_corrections import heart
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_preflight import _fixture, _outer_version, preflight
from test_package_rebuild import CHECKS, OPTIONS, _distance_point, _empty_candidate, _package
from test_package_rebuild_snapshot import _derived_rows

from app.cli import package_rebuild
from app.cli.package_rebuild import RebuildOptions, read_proofs, rebuild_core
from app.models.coverage_projection import CoverageHour, CoverageProjectionState, CoverageSource
from app.models.heart_projection import HeartHour, HeartProjectionState
from app.models.state import RawHealthData
from app.models.step_projection import StepHour
from app.services.archive.package.encode import JsonText, compact_json
from app.services.archive.package.rebuild_contract import DERIVED_DIGESTS, REBUILD_KEYS
from app.services.archive.package.rebuild_normalized import RebuildError
from app.services.readers import heart_fill
from app.services.readers import heart_projection as projection

HEART, COVERAGE = "google_heart_hours", "coverage_hours"
POSTGRES = BACKEND == "postgres"
HOURS_2 = timedelta(hours=2)


def _jsonb_order(value):
    """PostgreSQL's jsonb member order (length, then bytes): raw digests are over that text."""
    if isinstance(value, dict):
        names = sorted(value, key=lambda name: (len(name.encode()), name.encode()))
        return {name: _jsonb_order(value[name]) for name in names}
    if isinstance(value, list):
        return [_jsonb_order(item) for item in value]
    return value


async def _raw_rows(sessions):
    """The restored archive rows a slim package's recovery evidence points at."""
    from test_package_rebuild_snapshot import _value
    from test_package_verify import schema

    columns = schema("raw_health_data", True).columns
    found = []
    async with sessions() as session:
        for row in (await session.execute(select(RawHealthData.__table__))).mappings():
            values = {}
            for column in columns:
                value = row[column.name]
                if column.type == "jsonb" and value is not None:
                    values[column.name] = JsonText(
                        json.dumps(_jsonb_order(value), ensure_ascii=False).encode()
                    )
                else:
                    values[column.name] = _value(column, value)
            found.append(values)
    return found


async def _proof_lines(sessions, *, derived=True):
    _, lines = await _package(sessions, derived=derived)
    return {name: list(lines(name)) for name in (REBUILD_KEYS, DERIVED_DIGESTS)}


async def _restore(tmp_path, sessions, rows, lines, options=OPTIONS, **settings):
    path, pin = await _fixture(tmp_path, rows=rows, auxiliary=lines, **settings)
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        proofs = read_proofs(handle)
        await _empty_candidate(sessions)
        return await rebuild_core(sessions, proofs, lambda: iter(()), options)


# --- Ready heart packets --------------------------------------------------------------------


def _packet(samples):
    return HeartHour(
        bucket=T0,
        revision=1,
        built_revision=1,
        method=projection.METHOD,
        samples=samples,
        digest=projection.digest(samples),
    )


async def _heart_source(sessions):
    """A ready packet for one 63 bpm point: built by the maintenance passes on PostgreSQL,
    written as they would write it on the test engine."""
    await store(sessions, "heart-rate", heart("pulse", at=T0, beatsPerMinute=63))
    if POSTGRES:
        await package_rebuild._projections(sessions)
        async with sessions() as session:
            return (await session.get(HeartHour, T0)).samples
    async with sessions.begin() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
        correct = [heart_fill.sample(raw.id, T0, raw.raw_json)]
        session.add(HeartProjectionState(id=1, ready=True))
        session.add(_packet(correct))
    return correct


async def _heart_on_candidate(correct):
    if POSTGRES:
        return OPTIONS  # The rebuild's own maintenance passes build the packet.

    async def build(sessions):
        # A correct maintenance pass on the candidate, as PostgreSQL's would write it.
        async with sessions.begin() as session:
            await session.merge(HeartProjectionState(id=1, ready=True))
            session.add(_packet(correct))

    return RebuildOptions(device="Garmin", plugin_replay=build)


@pytest.mark.parametrize("tampered", [False, True])
async def test_a_ready_heart_packet_must_say_what_its_proof_says(
    tmp_path, package_sessions, tampered
):
    correct = await _heart_source(package_sessions)
    lines = await _proof_lines(package_sessions)
    assert [line["source_readiness"] for line in lines[REBUILD_KEYS] if line["table"] == HEART] == [
        "ready"
    ]
    rows = await _derived_rows(package_sessions)
    if tampered:
        # 63 bpm becomes 97 with a valid packet digest; the proof lines stay the original.
        fake = [list(correct[0])]
        fake[0][3] = float(97).hex()
        assert projection.unpack(_packet(fake), T0, T0 + projection.HOUR)[0][1] == 97
        rows[HEART][0].update(samples=JsonText(compact_json(fake)), digest=projection.digest(fake))
    options = await _heart_on_candidate(correct)
    if not tampered:
        report = await _restore(tmp_path, package_sessions, rows, lines, options)
        assert report.snapshot[HEART] == 1 and report.tables[HEART].keys == 1
        return
    with pytest.raises(RebuildError) as caught:
        await _restore(tmp_path, package_sessions, rows, lines, options)
    assert (caught.value.code, caught.value.table) == ("snapshot_proof", HEART)


# --- Ready coverage cells and their dictionary ----------------------------------------------

PLATFORM = {"platform": "FITBIT"}
DIGEST = sha256(json.dumps(PLATFORM).encode()).hexdigest()
HOUR_10 = T0 + timedelta(hours=10)


def _cells():
    return [
        CoverageSource(digest=DIGEST, source=PLATFORM),
        CoverageHour(
            data_type="distance",
            bucket=HOUR_10,
            source_digest=DIGEST,
            first_counted=HOUR_10,
            counted=1,
        ),
    ]


async def _cells_on_candidate(sessions):
    if POSTGRES:
        await package_rebuild._projections(sessions)  # The real coverage passes.
        return
    async with sessions.begin() as session:
        await session.merge(CoverageProjectionState(data_type="distance", ready=True))
        session.add_all(_cells())


@pytest.mark.parametrize("tampered", ["none", "count", "source"])
async def test_ready_coverage_cells_resolve_through_the_packaged_dictionary(
    tmp_path, package_sessions, tampered
):
    await store(package_sessions, "distance", _distance_point("leg", 1000, PLATFORM))
    await _cells_on_candidate(package_sessions)
    lines = await _proof_lines(package_sessions)
    assert [
        line["source_readiness"] for line in lines[REBUILD_KEYS] if line["table"] == COVERAGE
    ] == ["ready"]
    rows = await _derived_rows(package_sessions)
    if tampered == "count":
        rows[COVERAGE][0]["counted"] = 88
    if tampered == "source":
        rows["coverage_sources"][0]["source"] = JsonText(b'{"platform":"OTHER"}')
    options = OPTIONS if POSTGRES else RebuildOptions("Garmin", plugin_replay=_cells_on_candidate)
    if tampered == "none":
        report = await _restore(tmp_path, package_sessions, rows, lines, options)
        assert report.snapshot[COVERAGE] == 1 and report.tables[COVERAGE].keys == 1
        return
    with pytest.raises(RebuildError) as caught:
        await _restore(tmp_path, package_sessions, rows, lines, options)
    assert (caught.value.code, caught.value.table) == ("snapshot_proof", COVERAGE)


# --- Split auxiliary members ----------------------------------------------------------------


def _split(name):
    def mutate(entries, manifest):
        _outer_version(entries, manifest)
        first, *rest = entries[name].splitlines(keepends=True)
        entries[name] = first
        entries[name.removesuffix(".jsonl") + ".part-0002.jsonl"] = b"".join(rest)

    return mutate


@pytest.mark.parametrize("derived", [True, False])
async def test_a_rebuild_key_member_split_in_parts_is_read_whole(
    tmp_path, package_sessions, derived
):
    await store(
        package_sessions, "steps", steps("one"), steps("two", start=T0 + timedelta(hours=2))
    )
    lines = await _proof_lines(package_sessions, derived=derived)
    rows = await _derived_rows(package_sessions) if derived else {}
    rows["raw_health_data"] = await _raw_rows(package_sessions)
    settings = {"derived": derived}

    def mutate(entries, manifest):
        _split(REBUILD_KEYS)(entries, manifest)
        if not derived:
            for entry in manifest["excluded"]:
                if entry["name"] == "steps":
                    entry["rows"] = 2

    report = await _restore(
        tmp_path, package_sessions, rows, lines, settings=settings, mutate=mutate
    )
    assert report.tables["steps"].keys == 2


async def test_a_quarantine_member_split_in_parts_is_applied_whole(tmp_path, package_sessions):
    from app.models.health import Steps
    from app.services.archive.package.options import QUARANTINE_MEMBER

    await store(
        package_sessions, "steps", steps("one"), steps("two", start=T0 + timedelta(hours=2))
    )
    async with package_sessions.begin() as session:
        await session.execute(
            update(Steps).values(is_quarantined=True, quarantine_reason="invented_exclusion")
        )
    archive_lines = await _proof_lines(package_sessions)
    _, lines = await _package(package_sessions)
    marks = list(lines(QUARANTINE_MEMBER))
    assert len(marks) == 2
    rows = await _derived_rows(package_sessions)
    path, pin = await _fixture(
        tmp_path,
        rows=rows,
        auxiliary={**archive_lines, "tables/provenance/normalized_quarantine.jsonl": marks},
        mutate=_split(QUARANTINE_MEMBER),
    )
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        from app.cli.package_rebuild import _lines as member_lines
        from app.cli.package_rebuild import quarantine_marks

        proofs = read_proofs(handle)
        await _empty_candidate(package_sessions)
        report = await rebuild_core(
            package_sessions,
            proofs,
            lambda: quarantine_marks(lambda name: member_lines(handle, name)),
            OPTIONS,
        )
    assert report.quarantine.applied == 2


# --- A candidate that does not reproduce the source -----------------------------------------


async def test_a_candidate_that_cannot_reproduce_a_clean_package_is_not_a_contradiction(
    tmp_path, package_sessions
):
    from app.models.health import Steps
    from app.services.interpretation.derived import register_range

    await store(package_sessions, "steps", steps("one"))
    async with package_sessions.begin() as session:
        await register_range(session, DAY, DAY, "UTC")
    lines = await _proof_lines(package_sessions)
    rows = await _derived_rows(package_sessions)

    async def quarantine(sessions):
        async with sessions.begin() as session:
            await session.execute(update(Steps).values(is_quarantined=True))

    options = RebuildOptions(device="Garmin", plugin_replay=quarantine)
    with pytest.raises(RebuildError) as caught:
        await _restore(tmp_path, package_sessions, rows, lines, options)
    # The package is consistent; the candidate's evidence is what differs.
    assert caught.value.code == "semantic_digest"


# --- Ready step packets (PostgreSQL: their checksum is over jsonb text) ---------------------

STEP = "google_step_hours"


@pytest.mark.skipif(not POSTGRES, reason="step packets exist where their triggers do")
@pytest.mark.parametrize("tampered", [False, True])
async def test_a_ready_step_packet_must_say_what_its_proof_says(
    tmp_path, package_sessions, tampered
):
    start = T0 + timedelta(minutes=5)
    await store(package_sessions, "steps", steps("one", 120, start, start + timedelta(minutes=10)))
    await package_rebuild._projections(package_sessions)
    lines = await _proof_lines(package_sessions)
    labels = [line["source_readiness"] for line in lines[REBUILD_KEYS] if line["table"] == STEP]
    assert labels == ["ready"]
    rows = await _derived_rows(package_sessions)
    [packet] = rows[STEP]
    async with package_sessions() as session:
        stored = (await session.get(StepHour, T0)).samples
    # The package carries jsonb's member order in the writer's compact text; the packet's
    # checksum is over jsonb's own spaced text.
    compact = json.dumps(_jsonb_order(stored), ensure_ascii=False, separators=(",", ":"))
    packet["samples"] = JsonText(compact.encode())
    if tampered:
        entries = json.loads(packet["samples"].data)
        entries[0][3] = entries[0][3].replace(":15:", ":16:")  # another valid end time
        text = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode()
        from app.services.providers.package_replay_inputs import jsonb_text

        packet.update(samples=JsonText(text), digest=sha256(jsonb_text(text)).hexdigest())
    if not tampered:
        report = await _restore(tmp_path, package_sessions, rows, lines)
        assert report.snapshot[STEP] == 1 and report.tables[STEP].keys == 1
        return
    with pytest.raises(RebuildError) as caught:
        await _restore(tmp_path, package_sessions, rows, lines)
    assert (caught.value.code, caught.value.table) == ("snapshot_proof", STEP)


# --- Round 5: packaged packets read raw by design, null sources, confirmed refreshes ---------

EVENING = T0 + timedelta(hours=18)
EARLIER = timedelta(hours=48)


async def _unpacked_evening(sessions, witness="earlier"):
    """A short step 18:10-18:20 and a 32-day step from 18:45 (the full hour reads raw), with a
    step whose ready hour shows where the fill reached: two days ``earlier`` (the fill reached
    18:00), ``later`` (after the long step: a ready line that proves nothing for 18:00) or
    ``none`` (no ready line at all)."""
    records = [
        steps("short", 10, EVENING + timedelta(minutes=10), EVENING + timedelta(minutes=20)),
        steps("long", 6000, EVENING + timedelta(minutes=45), EVENING + timedelta(days=32)),
    ]
    if witness != "none":
        at = EVENING - EARLIER if witness == "earlier" else EVENING + timedelta(days=40)
        records.append(steps("witness", 30, at, at + timedelta(minutes=10)))
    await store(sessions, "steps", *records)
    await package_rebuild._projections(sessions)


async def _step_rows(sessions):
    """The derived rows, step packets in jsonb's member order (the writer's compact text)."""
    rows = await _derived_rows(sessions)
    async with sessions() as session:
        for packet in rows.get(STEP, ()):
            stored = (await session.get(StepHour, packet["bucket"])).samples
            text = json.dumps(_jsonb_order(stored), ensure_ascii=False, separators=(",", ":"))
            packet["samples"] = JsonText(text.encode())
    return rows


@pytest.mark.skipif(not POSTGRES, reason="step packets exist where their triggers do")
@pytest.mark.parametrize("witness", ["earlier", "later", "none"])
@pytest.mark.parametrize("emptied", [False, True])
async def test_a_packaged_packet_read_raw_by_design_must_hold_its_raw_entries(
    tmp_path, package_sessions, emptied, witness
):
    """The full hour reads raw at the source, but a civil day ending 18:30 passes the gate and
    reads the packet: a current packaged packet that lost the short step contradicts the raw
    rows, whether or not a ready line shows the fill reached the hour."""
    await _unpacked_evening(package_sessions, witness)
    lines = await _proof_lines(package_sessions)
    labels = {
        line["key"]["bucket"][:13]: line["source_readiness"]
        for line in lines[REBUILD_KEYS]
        if line["table"] == STEP
    }
    assert labels[EVENING.isoformat()[:13]] == "stale"
    assert ("ready" in labels.values()) == (witness != "none")
    rows = await _step_rows(package_sessions)
    if emptied:
        [evening] = [row for row in rows[STEP] if row["bucket"] == EVENING]
        evening.update(samples=JsonText(b"[]"), digest=sha256(b"[]").hexdigest())
    if not emptied:
        report = await _restore(tmp_path, package_sessions, rows, lines)
        assert report.tables[STEP].raw_by_design == 1
        return
    with pytest.raises(RebuildError) as caught:
        await _restore(tmp_path, package_sessions, rows, lines)
    assert (caught.value.code, caught.value.table) == ("snapshot_proof", STEP)


@pytest.mark.skipif(not POSTGRES, reason="step packets exist where their triggers do")
async def test_a_refresh_is_confirmed_only_for_a_key_that_turned_ready(tmp_path, package_sessions):
    """The raw-by-design hour is the only stale label the rows force, and it stays stale; the
    earlier hour's label, changed to stale, only missing state could explain. No confirmed
    refresh: one unverified transition."""
    await _unpacked_evening(package_sessions)
    lines = await _proof_lines(package_sessions)
    for line in lines[REBUILD_KEYS]:
        if line["table"] == STEP:
            line["source_readiness"] = "stale"
    rows = await _step_rows(package_sessions)
    report = await _restore(tmp_path, package_sessions, rows, lines)
    outcome = report.tables[STEP]
    assert outcome.raw_by_design == 1
    assert (outcome.refreshed, outcome.refreshed_unverified) == (0, 1)


EMPTY_SOURCE = sha256(b"").hexdigest()


def _sourceless_point():
    point = _distance_point("bare", 1000, PLATFORM)
    del point["dataSource"]
    return point


@pytest.mark.parametrize("built", ["after", "before"])
@pytest.mark.parametrize("entry", ["sql_null", "json_null", "missing"])
async def test_a_counted_cell_resolves_through_an_entry_whatever_its_source_value(
    tmp_path, package_sessions, entry, built
):
    """The reader asks whether the dictionary holds the digest, not whether its source is
    null: an entry with an SQL NULL or JSON null source resolves; a missing one does not."""
    from sqlalchemy import null

    if (entry != "json_null" or built == "before") and not POSTGRES:
        # PostgreSQL's passes write the SQL NULL source; a stale hour's fallback (a missing
        # entry) is PostgreSQL SQL. Both run there.
        pytest.skip("covered on PostgreSQL only")
    await store(package_sessions, "distance", _sourceless_point())

    async def cells(sessions):
        if POSTGRES:
            await package_rebuild._projections(sessions)
            if entry == "missing":
                async with sessions.begin() as session:
                    await session.execute(CoverageSource.__table__.delete())
            return
        async with sessions.begin() as session:
            await session.merge(CoverageProjectionState(data_type="distance", ready=True))
            if entry != "missing":
                source = null() if entry == "sql_null" else None
                session.add(CoverageSource(digest=EMPTY_SOURCE, source=source))
            session.add(
                CoverageHour(
                    data_type="distance",
                    bucket=HOUR_10,
                    source_digest=EMPTY_SOURCE,
                    first_counted=HOUR_10,
                    counted=1,
                )
            )

    if built == "after":  # else exported before the maintenance passes built the cells
        await cells(package_sessions)
    lines = await _proof_lines(package_sessions)
    [label] = [
        line["source_readiness"] for line in lines[REBUILD_KEYS] if line["table"] == COVERAGE
    ]
    assert label == ("ready" if entry != "missing" and built == "after" else "stale")
    rows = await _derived_rows(package_sessions)
    if entry == "json_null" and rows.get("coverage_sources"):
        rows["coverage_sources"][0]["source"] = JsonText(b"null")
    options = OPTIONS if POSTGRES else RebuildOptions("Garmin", plugin_replay=cells)
    report = await _restore(tmp_path, package_sessions, rows, lines, options)
    assert report.tables[COVERAGE].keys == 1


# --- Round 5: the coverage index's temporary files ------------------------------------------


@pytest.mark.parametrize("exit", ["parse", "compare", "snapshot", "success"])
async def test_the_coverage_index_spills_to_the_run_scratch_and_closes_on_every_exit(
    tmp_path, package_sessions, monkeypatch, exit
):
    import tempfile

    from app.services.archive.package import rebuild_snapshot

    made, places = [], []

    class Recorded(rebuild_snapshot.CoverageIndex):
        def __init__(self, directory=None):
            super().__init__(directory)
            made.append(self)

    real = tempfile.TemporaryFile

    def spill(*args, **kwargs):
        places.append(kwargs.get("dir"))
        return real(*args, **kwargs)

    monkeypatch.setattr(package_rebuild, "CoverageIndex", Recorded)
    monkeypatch.setattr(rebuild_snapshot.tempfile, "TemporaryFile", spill)
    await store(package_sessions, "distance", _distance_point("leg", 1000, PLATFORM))
    await _cells_on_candidate(package_sessions)
    await read(package_sessions)  # a registered day, listed after the coverage hours
    lines = await _proof_lines(package_sessions)
    rows = await _derived_rows(package_sessions)
    if exit == "parse":
        # A later line no package may hold: read after the coverage lines were spilled.
        day = next(line for line in lines[REBUILD_KEYS] if line["table"] == "derived_days")
        # The row and its key name another method than the line: E accepts it, I refuses it
        # while reading the lines, after the coverage lines were spilled.
        day["key"]["method"] = rows["derived_days"][0]["method"] = "invented"
    if exit == "snapshot":
        rows[COVERAGE][0]["counted"] = 88

    async def candidate(sessions):
        if not POSTGRES:
            await _cells_on_candidate(sessions)
        if exit == "compare":
            # A candidate that does not reproduce the source: its distance is quarantined.
            from app.models.health import Distance

            async with sessions.begin() as session:
                await session.execute(update(Distance).values(is_quarantined=True))

    options = RebuildOptions("Garmin", plugin_replay=candidate)
    expected = {
        "parse": "member_line",
        "compare": "semantic_digest",
        "snapshot": "snapshot_proof",
        "success": None,
    }[exit]
    path, pin = await _fixture(tmp_path, rows=rows, auxiliary=lines)
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        code = None
        try:
            proofs = read_proofs(handle)
            await _empty_candidate(package_sessions)
            await rebuild_core(package_sessions, proofs, lambda: iter(()), options)
        except RebuildError as error:
            code = error.code
        assert code == expected
        scratch = handle.scratch
        index = made[-1]  # the package's own (the test helpers' exports make others)
        assert index.closed
        assert all(file.closed for file in (*index.lines.values(), *index.cells.values()))
    # The package's own index spills to the run's scratch (the test helpers' exports to the
    # default temporary directory).
    assert scratch is not None and index.directory == scratch and scratch in places


# --- Round 6: proof lines against known evidence in slim packages ---------------------------


async def _restore_slim(tmp_path, sessions, lines, options=OPTIONS):
    """A --no-derived package of the source: its raw rows, its proof lines, no derived rows."""
    from test_package_options import archive_at

    from app.services.archive.package import export

    rows = {"raw_health_data": await _raw_rows(sessions)}
    # The exporter's own exclusions of this source (its physical derived rows), not counts
    # inferred from the proofs.
    real = await archive_at(sessions, export.ExportOptions(derived=False), CHECKS)
    excluded = {
        entry["name"]: entry["rows"]
        for entry in json.loads(real.read("MANIFEST.json"))["excluded"]
        if entry.get("switch") == "derived"
    }

    def mutate(entries, manifest):
        _outer_version(entries, manifest)
        for entry in manifest["excluded"]:
            if entry["name"] in excluded and entry.get("switch") == "derived":
                entry["rows"] = excluded[entry["name"]]

    settings = {"derived": False}
    return await _restore(
        tmp_path, sessions, rows, lines, options, settings=settings, mutate=mutate
    )


@pytest.mark.skipif(not POSTGRES, reason="step packets exist where their triggers do")
@pytest.mark.parametrize("label", ["stale", "ready"])
async def test_a_slim_ready_label_for_an_hour_raw_by_design_is_refused(
    tmp_path, package_sessions, label
):
    """An unpacked row reaches the hour, so the source cannot have read it ready: a slim
    package labelling it ready contradicts the restored evidence."""
    await _unpacked_evening(package_sessions, "none")
    lines = await _proof_lines(package_sessions, derived=False)
    [evening] = [
        line
        for line in lines[REBUILD_KEYS]
        if line["table"] == STEP and line["key"]["bucket"].startswith(EVENING.isoformat()[:13])
    ]
    assert evening["source_readiness"] == "stale"
    evening["source_readiness"] = label
    if label == "stale":
        report = await _restore_slim(tmp_path, package_sessions, lines)
        outcome = report.tables[STEP]
        assert outcome.raw_by_design == 1
        # The one label the restored records establish even without derived data; every
        # other step label of a slim package is counted unverified.
        listed = sum(1 for line in lines[REBUILD_KEYS] if line["table"] == STEP)
        assert outcome.labels_unverified == listed - 1
        # Its label is established, but not what a shorter window read from its packet at
        # the source: the slim result stays partial.
        assert outcome.shorter_reads_unverified == 1 and report.partially_verified
        return
    with pytest.raises(RebuildError) as caught:
        await _restore_slim(tmp_path, package_sessions, lines)
    assert (caught.value.code, caught.value.table) == ("proof_label", STEP)
    # The target proof's stream was closed inside its session: no connection is left out.
    assert package_sessions.kw["bind"].sync_engine.pool.checkedout() == 0


@pytest.mark.parametrize("derived", [False, True])
@pytest.mark.parametrize("change", ["none", "shift", "method"])
async def test_every_effective_coverage_key_needs_its_own_line_beside_a_retired_hour(
    tmp_path, package_sessions, change, derived
):
    """A retired zero cell (11:00) is listed outside the digest. It must not switch off the
    key check: the counted 10:00 hour's line may not move to 12:00 or name another method."""
    from app.services.archive.package.encode import utc_timestamp

    await store(package_sessions, "distance", _distance_point("leg", 1000, PLATFORM))
    await _cells_on_candidate(package_sessions)
    retired = HOUR_10 + timedelta(hours=1)
    async with package_sessions.begin() as session:
        session.add(
            CoverageHour(data_type="distance", bucket=retired, source_digest=DIGEST, counted=0)
        )
    lines = await _proof_lines(package_sessions, derived=derived)
    listed = [line for line in lines[REBUILD_KEYS] if line["table"] == COVERAGE]
    assert [line["key"]["bucket"] for line in listed] == [
        utc_timestamp(HOUR_10),
        utc_timestamp(retired),
    ]
    if change == "shift":
        listed[0]["key"]["bucket"] = utc_timestamp(HOUR_10 + timedelta(hours=2))
    if change == "method":
        listed[0]["method"] = "invented"
    options = OPTIONS if POSTGRES else RebuildOptions("Garmin", plugin_replay=_cells_on_candidate)
    if derived:
        rows = await _derived_rows(package_sessions)
        restore = _restore(tmp_path, package_sessions, rows, lines, options)
    else:
        restore = _restore_slim(tmp_path, package_sessions, lines, options)
    if change == "none":
        report = await restore
        assert report.tables[COVERAGE].keys == 1
        assert report.tables[COVERAGE].physical_only == (1, 0)
        return
    from app.services.archive.package.admission import PreflightError

    with pytest.raises((RebuildError, PreflightError)) as caught:
        await restore
    found = "admission" if isinstance(caught.value, PreflightError) else caught.value.code
    if isinstance(caught.value, RebuildError):
        assert caught.value.table == COVERAGE
    # A coverage line has one possible method: refused while reading. With derived data, E
    # finds no packaged row for the moved key: refused at admission. Without it the counted
    # hour is left unlisted: on PostgreSQL it equals the raw fallback (a fill) and the
    # package's digest then names a key the candidate no longer has; the test engine has no
    # raw coverage fallback, so the unlisted key cannot be checked and is refused.
    if change == "method":
        expected = "member_line"
    elif derived:
        expected = "admission"
    else:
        expected = "semantic_digest" if POSTGRES else "rebuild_keys"
    assert found == expected


def test_a_failing_close_still_closes_every_other_file(tmp_path):
    """A close that fails (a full disk) leaves no other file open; one fixed failure."""
    import errno

    from app.services.archive.package.rebuild_snapshot import CoverageIndex

    index = CoverageIndex(tmp_path)
    for data_type in ("first", "second"):
        index.line(
            {
                "key": {"data_type": data_type, "bucket": "invented"},
                "source_readiness": "ready",
                "method": "google-coverage/1",
            }
        )
    first, second = index.lines.values()

    class Full:
        closed = False

        def close(self):
            first.close()
            raise OSError(errno.ENOSPC, "synthetic")

    index.lines["first"] = Full()
    with pytest.raises(RebuildError) as caught:
        index.close()
    assert caught.value.code == "temporary_files"
    assert first.closed and second.closed and index.closed


# --- A served step packet unlike its raw rows: exported, then caught or counted ------------


@pytest.mark.skipif(not POSTGRES, reason="step packets exist where their triggers do")
@pytest.mark.parametrize("derived", [True, False])
async def test_a_served_step_packet_unlike_its_raw_rows_exports_and_is_caught_or_counted(
    tmp_path, package_sessions, derived
):
    """The full hour reads raw (an unpacked row reaches it), but a civil day ending 18:30
    reads the filled, current, intact packet. An accident left it empty. The export does not
    refuse (no repair path rebuilds a current packet); with derived data the rebuild refuses
    the packaged packet, without it the shorter reads are counted unverified (partial)."""
    from sqlalchemy import cast, literal
    from sqlalchemy.dialects.postgresql import JSONB

    from app.services.readers import step_packets

    await _unpacked_evening(package_sessions, "none")
    empty = cast(literal("[]"), JSONB)
    async with package_sessions.begin() as session:
        await session.execute(
            update(StepHour)
            .where(StepHour.bucket == EVENING)
            .values(samples=empty, digest=step_packets.sha256_hex(empty))
        )
    lines = await _proof_lines(package_sessions, derived=derived)
    stale = [line for line in lines[REBUILD_KEYS] if line["table"] == STEP]
    assert [line["source_readiness"] for line in stale] == ["stale"]
    if derived:
        rows = await _step_rows(package_sessions)
        with pytest.raises(RebuildError) as caught:
            await _restore(tmp_path, package_sessions, rows, lines)
        assert (caught.value.code, caught.value.table) == ("snapshot_proof", STEP)
        return
    report = await _restore_slim(tmp_path, package_sessions, lines)
    outcome = report.tables[STEP]
    assert (outcome.raw_by_design, outcome.shorter_reads_unverified) == (1, 1)
    assert report.partially_verified


@pytest.mark.skipif(not POSTGRES, reason="step packets exist where their triggers do")
@pytest.mark.parametrize("derived", [True, False])
async def test_shorter_reads_of_a_raw_by_design_hour_are_unverified_in_slim_packages(
    tmp_path, package_sessions, derived
):
    await _unpacked_evening(package_sessions, "none")
    lines = await _proof_lines(package_sessions, derived=derived)
    if derived:
        rows = await _step_rows(package_sessions)
        report = await _restore(tmp_path, package_sessions, rows, lines)
    else:
        report = await _restore_slim(tmp_path, package_sessions, lines)
    outcome = report.tables[STEP]
    assert outcome.raw_by_design == 1
    # With derived data the packaged packet was checked against the raw rows; without it what
    # a shorter window read at the source is unknown, and the result is partial.
    assert outcome.shorter_reads_unverified == (0 if derived else 1)
    if not derived:
        assert report.partially_verified


# --- Round 8: coverage counters, labels apart from transitions -----------------------------

_MOVED = HOUR_10 + timedelta(hours=1)


async def _coverage_case(sessions, case):
    """The real coverage passes, then one accident each: a dirty hour with no cells, a cell
    whose dictionary entry is lost, a retired hour with a lost entry, and the lost entry beside
    a ready retired zero hour."""
    from app.models.coverage_projection import CoverageDirty

    await store(sessions, "distance", _distance_point("leg", 1000, PLATFORM))
    await package_rebuild._projections(sessions)
    async with sessions.begin() as session:
        digest = await session.scalar(select(CoverageHour.source_digest))
        lost = ("f" if digest[0] != "f" else "e") + digest[1:]
        if case == "zero":
            await session.execute(delete(CoverageHour))
            session.add(CoverageDirty(data_type="distance", bucket=HOUR_10, xact=123))
        if case in {"lost", "mixed"}:
            await session.execute(update(CoverageHour).values(source_digest=lost))
        if case == "retired":
            session.add(
                CoverageHour(
                    data_type="distance",
                    bucket=_MOVED,
                    source_digest=lost,
                    first_counted=_MOVED,
                    counted=1,
                )
            )
            session.add(CoverageDirty(data_type="distance", bucket=_MOVED, xact=123))
        if case == "mixed":
            session.add(
                CoverageHour(data_type="distance", bucket=_MOVED, source_digest=digest, counted=0)
            )


# case: (refreshed confirmed, refreshed unverified, uncertain, labels unverified) with derived
# data; without it nothing is confirmed and every label is unverified.
_COVERAGE_EXPECTED = {
    "zero": (1, 0, 0, 0),  # zero cells: only stale is possible, so the label is forced
    "lost": (1, 0, 0, 0),
    "retired": (0, 0, 0, 1),  # the retired stale hour is no transition; its label is forced
    "mixed": (1, 0, 0, 1),  # the ready retired hour no longer makes the refresh uncertain
}


@pytest.mark.skipif(not POSTGRES, reason="the coverage fallback is PostgreSQL SQL")
@pytest.mark.parametrize("derived", [True, False])
@pytest.mark.parametrize("case", sorted(_COVERAGE_EXPECTED))
async def test_coverage_counters_keep_forced_labels_apart_from_transitions(
    tmp_path, package_sessions, case, derived
):
    await _coverage_case(package_sessions, case)
    lines = await _proof_lines(package_sessions, derived=derived)
    listed = [line for line in lines[REBUILD_KEYS] if line["table"] == COVERAGE]
    if derived:
        rows = await _derived_rows(package_sessions)
        report = await _restore(tmp_path, package_sessions, rows, lines)
    else:
        report = await _restore_slim(tmp_path, package_sessions, lines)
    outcome = report.tables[COVERAGE]
    confirmed, unverified, uncertain, labels = _COVERAGE_EXPECTED[case]
    if not derived:
        confirmed, unverified, labels = 0, confirmed + unverified, len(listed)
    assert outcome.keys == 1
    assert (
        outcome.refreshed,
        outcome.refreshed_unverified,
        outcome.refreshed_uncertain,
        outcome.labels_unverified,
    ) == (confirmed, unverified, uncertain, labels)


@pytest.mark.skipif(not POSTGRES, reason="step packets exist where their triggers do")
@pytest.mark.parametrize("derived", [True, False])
async def test_an_unlisted_raw_by_design_fill_leaves_the_listed_counts_alone(
    tmp_path, package_sessions, derived
):
    """A listed dirty 17:00 hour turns ready beside an unlisted 18:00 hour read raw by design
    (its packet was lost at the source, with no marker): the fill is counted as prefilled and
    stays out of the listed hours' refresh and label counts."""
    walk = EVENING - timedelta(minutes=50)
    await store(package_sessions, "steps", steps("walk", 300, walk, walk + timedelta(minutes=5)))
    await _unpacked_evening(package_sessions, "none")
    async with package_sessions.begin() as session:
        await session.execute(delete(StepHour).where(StepHour.bucket == EVENING))
        await session.execute(
            update(StepHour)
            .where(StepHour.bucket == EVENING - timedelta(hours=1))
            .values(built_revision=0)
        )
    lines = await _proof_lines(package_sessions, derived=derived)
    labels = [line["source_readiness"] for line in lines[REBUILD_KEYS] if line["table"] == STEP]
    assert labels == ["stale"]
    if derived:
        rows = await _step_rows(package_sessions)
        report = await _restore(tmp_path, package_sessions, rows, lines)
    else:
        report = await _restore_slim(tmp_path, package_sessions, lines)
    outcome = report.tables[STEP]
    assert report.prefilled == {STEP: 1} and report.partially_verified
    # (confirmed, unverified) refreshes and unverified labels of the one listed hour.
    expected = (1, 0, 0) if derived else (0, 1, 1)
    assert (
        outcome.refreshed,
        outcome.refreshed_unverified,
        outcome.labels_unverified,
    ) == expected
    assert (outcome.raw_by_design, outcome.shorter_reads_unverified) == (0, 0)
