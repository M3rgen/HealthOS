"""Part I on the test engine: semantic proofs, the normalized rebuild and its comparison.

Invented values only. The test engine has no heart, step or coverage packets (their triggers
exist on PostgreSQL); tests/integration/test_pg_package_rebuild.py covers those through the
real H2 handoff.
"""

from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from derived_records import DAY, T0, read, steps, store, summary
from sqlalchemy import delete, func, select, update
from support.pg_backend import BACKEND
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_options import archive_at

from app.cli import package_rebuild
from app.cli.package_checks import daily_checks
from app.cli.package_rebuild import (
    RebuildOptions,
    cache_readers,
    proofs_from,
    quarantine_marks,
    rebuild_core,
)
from app.core.config import Settings
from app.models.derived import DerivedDay
from app.models.health import RestingHeartRate, Steps
from app.services.archive.package import export
from app.services.archive.package.catalog import TABLE_CATALOG, TableClass
from app.services.archive.package.options import QUARANTINE_MEMBER
from app.services.archive.package.rebuild_contract import (
    COMPARISON,
    DERIVED_DIGESTS,
    REBUILD_KEYS,
)
from app.services.archive.package.rebuild_normalized import (
    ProofLedger,
    RebuildError,
    compare_proofs,
    jsonl_objects,
    ledger_from_rows,
    quarantine_mark,
)
from app.services.providers.package_replay_inputs import replay_adapters

CHECKS = daily_checks(Settings(_env_file=None), timezone="UTC")
OPTIONS = RebuildOptions(device="Garmin")
DERIVED = sorted(
    name for name, spec in TABLE_CATALOG.items() if spec.category == TableClass.DERIVED
)


async def _seed(sessions):
    await store(sessions, "steps", steps("walk", 4321, start=T0 + timedelta(hours=7)))
    await store(sessions, "steps", steps("stroll", 812, start=T0 + timedelta(hours=9)))
    await store(
        sessions, "daily-resting-heart-rate", summary("daily-resting-heart-rate", beatsPerMinute=57)
    )
    await read(sessions)  # registers and builds the canonical day


async def _ledger(sessions, *, omit_location=False):
    options = export.ExportOptions(omit_gps_files_and_tracks=omit_location)
    async with sessions() as session:
        return await ledger_from_rows(
            export.derived_proofs(session, options, replay_adapters(cache_readers()))
        )


def _only(ledger, table):
    """One table's proofs: an edit here also invalidates (and so re-reads) its day."""
    kept = ProofLedger()
    kept.digests = {table: ledger.digests[table]}
    kept.versions = set(ledger.versions)
    kept.lines.update({table: ledger.lines[table]})
    kept.readiness = {table: ledger.readiness[table]}
    # The key sums too, so the key check compares this table's keys, not two empty sums.
    kept.keysets = {table: ledger.keysets[table]}
    kept.labelled = {table: ledger.labelled[table]}
    return kept


def _lines(archive):
    return lambda name: jsonl_objects([archive.read(name)])


async def _package(sessions, *, derived=True):
    archive = await archive_at(sessions, export.ExportOptions(derived=derived), CHECKS)
    lines = _lines(archive)
    return proofs_from(lines, derived=derived, omit_location=False), lines


async def _empty_candidate(sessions):
    """What H2 hands over for a package with derived snapshots: no derived row at all."""
    async with sessions.begin() as session:
        for name in DERIVED:
            await session.execute(delete(Steps.metadata.tables[name]))


async def _set(sessions, **values):
    async with sessions.begin() as session:
        await session.execute(
            update(Steps)
            .where(Steps.google_data_point_id == "synthetic/steps/walk")
            .values(**values)
        )


async def test_semantic_digest_changes_for_value_source_flag_and_null(package_sessions):
    await _seed(package_sessions)
    base = await _ledger(package_sessions)
    changes = {
        "value": {"count": Decimal("4322")},
        "source": {"provider": "FIT", "source_record_id": "fit:invented"},
        "flag": {"is_quarantined": True, "quarantine_reason": "invented_exclusion"},
        "null": {"device": None},
        "zero": {"count": Decimal(0)},
    }
    seen = {base.digests["steps"]}
    for name, values in changes.items():
        async with package_sessions.begin() as session:
            original = (
                await session.execute(
                    select(Steps).where(Steps.google_data_point_id == "synthetic/steps/walk")
                )
            ).scalar_one()
            saved = {key: getattr(original, key) for key in values}
        await _set(package_sessions, **values)
        changed = await _ledger(package_sessions)
        # Same key count, different digest: a total alone would have hidden every change.
        assert changed.digests["steps"][0] == base.digests["steps"][0], name
        assert changed.digests["steps"] not in seen, name
        seen.add(changed.digests["steps"])
        with pytest.raises(RebuildError) as caught:
            compare_proofs(_only(base, "steps"), _only(changed, "steps"))
        assert (caught.value.code, caught.value.table) == ("semantic_digest", "steps")
        await _set(package_sessions, **saved)
        assert (await _ledger(package_sessions)).digests == base.digests, name
    # The other tables never moved.
    assert {k: v for k, v in changed.digests.items() if k != "steps"} == {
        k: v for k, v in base.digests.items() if k != "steps"
    }


async def test_volatile_fields_do_not_mask_wrong_key(package_sessions):
    await _seed(package_sessions)
    base = await _ledger(package_sessions)
    # Generated ID and both row times differ on every rebuilt row: never compared.
    await _set(
        package_sessions,
        id=UUID(int=0xFEED),
        created_at=T0 - timedelta(days=400),
        updated_at=T0 + timedelta(days=400),
    )
    volatile = await _ledger(package_sessions)
    assert volatile.digests == base.digests
    # On PostgreSQL the UPDATE also invalidates the hour's step packet (a readiness change of
    # the live source, not a value change): let the maintenance passes rebuild it, then hold
    # the whole ledger, every table's keys, readiness and digest, to the base.
    await package_rebuild._projections(package_sessions)
    volatile = await _ledger(package_sessions)
    outcomes = compare_proofs(base, volatile)
    assert set(outcomes) == set(base.digests) and outcomes["steps"].keys == 2
    assert all(not outcome.target_readiness.get("stale") for outcome in outcomes.values())
    # The same values under another logical key, volatile fields untouched: a mismatch.
    await _set(package_sessions, google_data_point_id="synthetic/steps/elsewhere")
    moved = await _ledger(package_sessions)
    assert moved.digests["steps"][0] == base.digests["steps"][0]
    assert moved.lines == base.lines
    assert moved.readiness["steps"] == base.readiness["steps"]
    with pytest.raises(RebuildError) as caught:
        compare_proofs(_only(base, "steps"), _only(moved, "steps"))
    assert (caught.value.code, caught.value.table) == ("semantic_digest", "steps")
    # A derived-days build time and counter are cache metadata, its key is not.
    async with package_sessions.begin() as session:
        await session.execute(
            update(DerivedDay).values(build_count=DerivedDay.build_count + 7, computed_at=T0)
        )
    async with package_sessions.begin() as session:
        await session.execute(
            update(Steps)
            .where(Steps.google_data_point_id == "synthetic/steps/elsewhere")
            .values(google_data_point_id="synthetic/steps/walk")
        )
    assert (await _ledger(package_sessions)).digests == base.digests


async def test_rebuild_without_copying_reproduces_package_proofs(package_sessions):
    await _seed(package_sessions)
    async with package_sessions.begin() as session:
        await session.execute(
            update(RestingHeartRate).values(
                is_quarantined=True, quarantine_reason="invented_exclusion"
            )
        )
    proofs, lines = await _package(package_sessions)
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.raw.rebuilt == {"resting_heart_rate": 1, "steps": 2}
    assert report.raw.kept_rows == {"resting_heart_rate": 0, "steps": 0}
    assert (report.quarantine.applied, report.quarantine.already) == (1, 0)
    assert report.days == 1
    assert report.tables["steps"].keys == 2
    assert report.tables["derived_days"].keys == 1
    assert set(report.tables) == set(proofs.ledger.digests)
    async with package_sessions() as session:
        row = (await session.execute(select(RestingHeartRate))).scalar_one()
    assert (row.is_quarantined, row.quarantine_reason) == (True, "invented_exclusion")


async def test_no_derived_package_keeps_restored_sole_rows(package_sessions):
    await _seed(package_sessions)
    # A stored row the current normalizer no longer reproduces: the package keeps it.
    await _set(package_sessions, count=Decimal("4300"))
    proofs, lines = await _package(package_sessions, derived=False)
    assert not proofs.derived
    # What H2 restores from that package: the sole row only.
    async with package_sessions.begin() as session:
        for name in DERIVED:
            table = Steps.metadata.tables[name]
            statement = delete(table)
            if name == "steps":
                statement = statement.where(table.c.google_data_point_id != "synthetic/steps/walk")
            await session.execute(statement)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.raw.kept_rows == {"resting_heart_rate": 0, "steps": 1}
    assert report.raw.rebuilt == {"resting_heart_rate": 1, "steps": 1}
    async with package_sessions() as session:
        kept = await session.scalar(
            select(Steps.count).where(Steps.google_data_point_id == "synthetic/steps/walk")
        )
    assert kept == Decimal("4300")


async def test_naive_copy_and_rebuild_disagree_and_the_rebuild_wins(package_sessions):
    """A stored normalized value that its raw record no longer yields (an older parser, a
    damaged row). Copying it reproduces the package's proof and shows a number the restored
    archive cannot derive. The product rebuilds from the archive and refuses the match."""
    await _seed(package_sessions)
    await _set(package_sessions, count=Decimal("9999"))
    proofs, lines = await _package(package_sessions)
    # Naive copy: the candidate holding the source's own rows passes the comparison.
    copied = await _ledger(package_sessions)
    assert compare_proofs(_only(proofs.ledger, "steps"), _only(copied, "steps"))["steps"].keys == 2
    assert copied.digests == proofs.ledger.digests
    await _empty_candidate(package_sessions)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    # The day cache reads the raw record and matches; only the normalized row differs.
    assert (caught.value.code, caught.value.table) == ("semantic_digest", "steps")
    async with package_sessions() as session:
        rebuilt = await session.scalar(
            select(Steps.count).where(Steps.google_data_point_id == "synthetic/steps/walk")
        )
    # Derived from the restored raw record by the ingestion normalizer, not copied.
    assert rebuilt == Decimal(4321)


async def test_planted_wrong_value_fails_with_equal_raw_counts(package_sessions):
    await _seed(package_sessions)
    proofs, lines = await _package(package_sessions)
    await _empty_candidate(package_sessions)
    await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    # Every raw count is unchanged; only a derived value is wrong.
    await _set(package_sessions, count=Decimal(4320))
    with pytest.raises(RebuildError) as caught:
        compare_proofs(proofs.ledger, await _ledger(package_sessions))
    assert (caught.value.code, caught.value.table) == ("semantic_digest", "steps")


async def test_quarantine_needs_exactly_one_rebuilt_row(package_sessions):
    await _seed(package_sessions)
    async with package_sessions.begin() as session:
        await session.execute(
            update(Steps).values(is_quarantined=True, quarantine_reason="invented_exclusion")
        )
    proofs, lines = await _package(package_sessions)
    marks = list(quarantine_marks(lines))
    assert [(mark.table, mark.key) for mark in marks] == [
        ("steps", "synthetic/steps/stroll"),
        ("steps", "synthetic/steps/walk"),
    ]
    await _empty_candidate(package_sessions)
    # A decision for a row the archive does not rebuild is a failure, never skipped.
    stray = quarantine_mark(
        {
            "table": "steps",
            "provider": "GOOGLE",
            "google_data_point_id": "synthetic/steps/absent",
            "is_quarantined": True,
            "quarantine_reason": "invented_exclusion",
        }
    )
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: iter([*marks, stray]), OPTIONS)
    assert (caught.value.code, caught.value.table) == ("quarantine_target", "steps")


@pytest.mark.parametrize(
    "line",
    [
        {
            "table": "steps",
            "provider": "GOOGLE",
            "google_data_point_id": "k",
            "is_quarantined": False,
            "quarantine_reason": None,
        },
        {
            "table": "steps",
            "provider": "GOOGLE",
            "google_data_point_id": "k",
            "is_quarantined": 1,
            "quarantine_reason": None,
        },
        {
            "table": "derived_days",
            "provider": "GOOGLE",
            "google_data_point_id": "k",
            "is_quarantined": True,
            "quarantine_reason": None,
        },
        {
            "table": "scalar_metrics",
            "provider": "GOOGLE",
            "google_data_point_id": "k",
            "is_quarantined": True,
            "quarantine_reason": None,
        },
        {
            "table": "steps",
            "provider": "GOOGLE",
            "google_data_point_id": "k",
            "is_quarantined": True,
            "quarantine_reason": None,
            "extra": 1,
        },
    ],
)
def test_quarantine_line_shape_is_strict(line):
    with pytest.raises(RebuildError) as caught:
        quarantine_mark(line)
    assert caught.value.code == "quarantine_shape"


def _digest_line(table, count, digest="0" * 64, version=COMPARISON):
    return {
        "table": table,
        "comparison_version": version,
        "eligible_key_count": count,
        "semantic_digest": digest,
    }


def _key_line(table, readiness="recorded", **extra):
    return {
        "table": table,
        "key": {"k": 1},
        "method": "normalized/1",
        "source_readiness": readiness,
        **extra,
    }


# An hour cache's key is its hour.
HOUR_KEY = {"bucket": "2026-09-29T00:00:00.000000+00:00"}


def _ledger_of(*lines):
    ledger = ProofLedger()
    for member, line in lines:
        ledger.add(member, line)
    return ledger


def test_comparison_codes_and_accounting():
    stale = _ledger_of(
        (REBUILD_KEYS, _key_line("google_heart_hours", "stale", key=HOUR_KEY)),
        (DERIVED_DIGESTS, _digest_line("google_heart_hours", 1)),
    )
    ready = _ledger_of(
        (REBUILD_KEYS, _key_line("google_heart_hours", "ready", key=HOUR_KEY)),
        (DERIVED_DIGESTS, _digest_line("google_heart_hours", 1)),
    )
    outcome = compare_proofs(stale, ready)["google_heart_hours"]
    assert (outcome.refreshed, outcome.keys) == (1, 1)
    with pytest.raises(RebuildError) as caught:
        compare_proofs(ready, stale)
    assert caught.value.code == "cache_not_ready"
    limited = _ledger_of(
        (
            REBUILD_KEYS,
            _key_line("derived_days", "retained", replay_input_unavailable="derived_day_method"),
        ),
        (DERIVED_DIGESTS, _digest_line("derived_days", 1, "1" * 64)),
    )
    rebuilt = _ledger_of((DERIVED_DIGESTS, _digest_line("derived_days", 0)))
    with pytest.raises(RebuildError) as caught:
        compare_proofs(limited, rebuilt)
    assert (caught.value.code, caught.value.table) == (
        "digest_with_unreproducible_keys",
        "derived_days",
    )
    with pytest.raises(RebuildError) as caught:
        compare_proofs(
            _ledger_of((DERIVED_DIGESTS, _digest_line("steps", 0, version="healthos-derived/9"))),
            ProofLedger(),
        )
    assert caught.value.code == "comparison_version"
    with pytest.raises(RebuildError) as caught:
        compare_proofs(_ledger_of((DERIVED_DIGESTS, _digest_line("steps", 0))), ProofLedger())
    assert (caught.value.code, caught.value.table) == ("derived_tables", "steps")
    # A physical-only coverage key is accounted, outside the digest.
    physical = _ledger_of(
        (
            REBUILD_KEYS,
            _key_line(
                "coverage_hours",
                "ready",
                method="google-coverage/1",
                physical={"source_count": 1, "sources_sha256": "1" * 64},
            ),
        ),
        (DERIVED_DIGESTS, _digest_line("coverage_hours", 0)),
    )
    empty = _ledger_of((DERIVED_DIGESTS, _digest_line("coverage_hours", 0)))
    assert compare_proofs(physical, empty)["coverage_hours"].physical_only == (1, 0)
    # Anywhere else a listed key outside the digest, or a digest over unlisted keys, is invalid.
    for lines, count in ((1, 0), (0, 1)):
        odd = _ledger_of(
            *((REBUILD_KEYS, _key_line("steps")) for _ in range(lines)),
            (DERIVED_DIGESTS, _digest_line("steps", count)),
        )
        with pytest.raises(RebuildError) as caught:
            compare_proofs(odd, odd)
        assert (caught.value.code, caught.value.table) == ("member_line", "steps")


@pytest.mark.parametrize(
    "blocks",
    [[b'{"a":1}'], [b"[1]\n"], [b"{bad\n"], [b"{" + b" " * 2048]],
)
def test_member_lines_are_bounded_objects(blocks):
    with pytest.raises(RebuildError) as caught:
        list(jsonl_objects(blocks, limit=1024))
    assert caught.value.code == "member_line"


async def test_plugin_and_sample_rows_require_the_replay_step(package_sessions):
    await _seed(package_sessions)
    proofs, lines = await _package(package_sessions)
    from dataclasses import replace

    with pytest.raises(RebuildError) as caught:
        await rebuild_core(
            package_sessions,
            replace(proofs, replay_rows=1),
            lambda: quarantine_marks(lines),
            OPTIONS,
        )
    assert caught.value.code == "plugin_replay_required"
    async with package_sessions() as session:
        # Refused before anything was written or removed.
        assert await session.scalar(select(func.count()).select_from(Steps)) == 2


async def test_derived_rows_left_in_the_candidate_are_refused(package_sessions):
    await _seed(package_sessions)
    proofs, lines = await _package(package_sessions)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert caught.value.code == "not_empty"


def test_failure_text_is_fixed_and_carries_only_catalogue_tables():
    error = RebuildError("semantic_digest", "synthetic/steps/walk")
    assert error.table is None
    assert "synthetic" not in str(error)
    assert str(RebuildError("semantic_digest", "steps")).endswith("[steps]")
    assert DAY.isoformat() not in str(error)
    assert QUARANTINE_MEMBER.startswith("tables/provenance/")


GARMIN_FACTS = (
    "garmin_heart_sets",
    "garmin_heart_members",
    "garmin_daily_projections",
    "garmin_activity_results",
    "garmin_time_evidence",
    "garmin_day_times",
)


async def _seed_providers(sessions):
    from apple_norm_records import quantity
    from test_garmin_normalize import DAY as GARMIN_DAY

    from app.services.providers import apple_archive
    from app.services.providers.apple_normalize import normalize_records
    from app.services.providers.garmin_normalize import normalize_window

    await _seed(sessions)
    await _garmin_day(sessions, GARMIN_DAY)
    async with sessions.begin() as session:
        await normalize_window(session, GARMIN_DAY, GARMIN_DAY, device="Garmin")
        points = [
            quantity("StepCount", "321", "count", T0 + timedelta(hours=11)),
            quantity("HeartRateVariabilitySDNN", "48", "ms", T0 + timedelta(hours=3)),
        ]
        records = await apple_archive.write_records(session, points)
        await normalize_records(session, records)


async def _garmin_day(sessions, day):
    """test_garmin_normalize.archive_day, with the archive's real body digests: the package
    verifier recomputes every Garmin record digest."""
    from garmin_records import daily_steps, daily_stress, daily_summary, hrv_summary
    from test_garmin_normalize import garmin_activity, garmin_heart, garmin_sleep, raw

    from app.core.normalization import payload_hash

    bodies = [
        ("steps", day.isoformat(), daily_steps(day)),
        ("daily-summaries", day.isoformat(), daily_summary(day)),
        ("heart-rate", day.isoformat(), garmin_heart(day, [(0, 60), (1, 70), (2, None)])),
        ("sleep", day.isoformat(), garmin_sleep(day)),
        ("hrv-summaries", day.isoformat(), hrv_summary(day)),
        ("spo2", day.isoformat(), {"calendarDate": day.isoformat(), "averageSpO2": 100.0}),
        ("stress", day.isoformat(), daily_stress(day)),
        ("activities", "1001", garmin_activity(1001, day)),
    ]
    async with sessions.begin() as session:
        session.add_all(
            [raw(kind, key, body, suffix=payload_hash(body)) for kind, key, body in bodies]
        )


async def _facts(sessions):
    from app.services.archive.package.rebuild_normalized import table_counts

    async with sessions() as session:
        return await table_counts(session, GARMIN_FACTS)


async def test_apple_and_garmin_rows_rebuild_values_only(package_sessions):
    await _seed_providers(package_sessions)
    async with package_sessions() as session:
        providers = dict(
            (
                await session.execute(select(Steps.provider, func.count()).group_by(Steps.provider))
            ).all()
        )
    assert set(providers) == {"APPLE", "GARMIN", "GOOGLE"}
    facts = await _facts(package_sessions)
    assert facts["garmin_heart_sets"] and facts["garmin_daily_projections"]
    proofs, lines = await _package(package_sessions)
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.providers["apple"] >= 2 and report.providers["garmin"] >= 5
    # Archived Garmin facts were read, never written again.
    assert await _facts(package_sessions) == facts
    async with package_sessions() as session:
        rebuilt = dict(
            (
                await session.execute(select(Steps.provider, func.count()).group_by(Steps.provider))
            ).all()
        )
    assert rebuilt == providers


async def test_another_garmin_device_label_is_a_named_mismatch(package_sessions):
    """The native Garmin normalizer labels rows with this installation's setting. A restored
    installation configured with another label rebuilds other values: refused, not hidden."""
    await _seed_providers(package_sessions)
    proofs, lines = await _package(package_sessions)
    await _empty_candidate(package_sessions)
    with pytest.raises(RebuildError) as caught:
        await rebuild_core(
            package_sessions,
            proofs,
            lambda: quarantine_marks(lines),
            RebuildOptions(device="Invented other label"),
        )
    assert caught.value.code == "semantic_digest"
    assert caught.value.table in {"distance", "exercise_sessions", "heart_rate", "steps"}


async def test_no_derived_keeps_every_apple_and_garmin_row_as_restored(package_sessions):
    from test_package_export import table_rows

    await _seed_providers(package_sessions)
    archive = await archive_at(package_sessions, export.ExportOptions(derived=False), CHECKS)
    lines = _lines(archive)
    proofs = proofs_from(lines, derived=False, omit_location=False)
    kept = {
        name: {row["id"] for row in table_rows(archive, name)}
        for name in DERIVED
        if TABLE_CATALOG[name].column_policy == "sole_measurements"
    }
    assert any(kept.values())
    # H2 restores exactly the packaged sole measurements and nothing else derived.
    async with package_sessions.begin() as session:
        for name in DERIVED:
            table = Steps.metadata.tables[name]
            statement = delete(table)
            if kept.get(name):
                statement = statement.where(table.c.id.not_in([UUID(i) for i in kept[name]]))
            await session.execute(statement)
        restored = dict(
            (
                await session.execute(select(Steps.provider, func.count()).group_by(Steps.provider))
            ).all()
        )
    assert restored.keys() == {"APPLE", "GARMIN"}
    from app.services.archive.package.rebuild_normalized import provider_rows

    async with package_sessions() as session:
        restored_counts = await provider_rows(session, ("APPLE", "GARMIN"))
    assert restored_counts["APPLE"] == 2 and restored_counts["GARMIN"] >= 5
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    # Restored, not rebuilt, and counted: every Apple and native Garmin row of the package.
    assert report.providers == {
        "apple_restored": restored_counts["APPLE"],
        "garmin_restored": restored_counts["GARMIN"],
    }
    assert report.raw.rebuilt["steps"] == 2


async def test_fit_observations_and_routes_rebuild_from_the_retained_file(package_sessions):
    import fit_factory

    from app.models.garmin_tracks import GarminTrack, GarminTrackSession
    from app.models.health import ExerciseSession, HeartRate
    from app.services.providers.fit_import import import_fit_bytes
    from app.services.providers.garmin_tracks import rebuild_tracks

    async with package_sessions.begin() as session:
        await import_fit_bytes(session, fit_factory.activity())
    await rebuild_tracks(package_sessions)
    async with package_sessions() as session:
        before = {
            model.__tablename__: await session.scalar(select(func.count()).select_from(model))
            for model in (ExerciseSession, HeartRate, GarminTrack, GarminTrackSession)
        }
    assert all(before.values()), before
    proofs, lines = await _package(package_sessions)
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert report.tracks >= 1
    assert report.tables["garmin_tracks"].keys == before["garmin_tracks"]
    assert report.tables["garmin_track_sessions"].keys == before["garmin_track_sessions"]
    assert report.raw.rebuilt["exercise_sessions"] == before["exercise_sessions"]


# --- Round 2 -----------------------------------------------------------------------------


def _vo2(name, data_type, value):
    key = "vo2Max" if data_type == "vo2-max" else "dailyVo2Max"
    return {
        "name": name,
        "dataSource": {"platform": "FITBIT"},
        key: {
            "sampleTime": {"physicalTime": (T0 + timedelta(hours=8)).isoformat()},
            "date": DAY.isoformat(),
            "vo2Max": value,
        },
    }


async def _seed_shared_key(sessions):
    """Two raw records of two types, one normalized key: live ingestion lets the later
    store call overwrite the earlier one's normalized row (ON CONFLICT DO UPDATE)."""
    from app.models.health import Vo2Max

    await _seed(sessions)
    await store(sessions, "vo2-max", _vo2("synthetic/shared", "vo2-max", 45.5))
    await store(sessions, "daily-vo2-max", _vo2("synthetic/shared", "daily-vo2-max", 47.25))
    async with sessions() as session:
        stored = (await session.execute(select(Vo2Max))).scalars().all()
    assert [(row.metric_type, row.ml_per_kg_min) for row in stored] == [
        ("daily-vo2-max", Decimal("47.2500"))
    ]


@pytest.mark.parametrize("batch", [1, 500])
async def test_two_records_with_one_normalized_key_are_refused_in_derived_mode(
    package_sessions, batch
):
    from app.services.archive.package.rebuild_normalized import rebuild_raw_measurements

    await _seed_shared_key(package_sessions)
    await _package(package_sessions)
    await _empty_candidate(package_sessions)
    with pytest.raises(RebuildError) as caught:
        await rebuild_raw_measurements(package_sessions, batch=batch)
    assert (caught.value.code, caught.value.table) == ("normalized_collision", "vo2_max")


async def test_no_derived_keeps_the_stored_winner_of_a_shared_key(package_sessions):
    from app.models.health import Vo2Max

    await _seed_shared_key(package_sessions)
    proofs, lines = await _package(package_sessions, derived=False)
    # H2 restores the package's sole measurement: the stored winner, nothing else derived.
    async with package_sessions.begin() as session:
        for name in DERIVED:
            table = Steps.metadata.tables[name]
            statement = delete(table)
            if name == "vo2_max":
                statement = statement.where(table.c.google_data_point_id != "synthetic/shared")
            await session.execute(statement)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    # Two raw records, one restored row: the row is kept, not derived again.
    assert report.raw.kept_records["vo2_max"] == 2 and report.raw.kept_rows["vo2_max"] == 1
    assert report.raw.rebuilt.get("vo2_max", 0) == 0
    async with package_sessions() as session:
        [row] = (await session.execute(select(Vo2Max))).scalars().all()
    assert (row.metric_type, row.ml_per_kg_min) == ("daily-vo2-max", Decimal("47.2500"))


def test_a_mismatch_beside_unreproducible_keys_is_never_called_a_limitation():
    """The rebuild-key line carries no per-key hash: a table holding unreproducible keys and
    a wrong canonical day cannot be told apart from one holding only the former."""
    limited_and_wrong = _ledger_of(
        (
            REBUILD_KEYS,
            _key_line("derived_days", "retained", replay_input_unavailable="derived_day_method"),
        ),
        (REBUILD_KEYS, _key_line("derived_days", "ready")),
        (DERIVED_DIGESTS, _digest_line("derived_days", 2, "1" * 64)),
    )
    rebuilt = _ledger_of(
        (REBUILD_KEYS, _key_line("derived_days", "ready")),
        (DERIVED_DIGESTS, _digest_line("derived_days", 1, "2" * 64)),
    )
    with pytest.raises(RebuildError) as caught:
        compare_proofs(limited_and_wrong, rebuilt)
    assert caught.value.code == "digest_with_unreproducible_keys"
    assert "limitation" not in caught.value.code


def test_rebuild_and_exporter_share_one_cache_reader_instance():
    from app.cli import package_checks, package_rebuild

    assert package_rebuild.cache_readers() is package_checks.CACHE_READERS


async def test_an_unknown_raw_type_is_a_named_compatibility_failure(package_sessions):
    from app.models.state import RawHealthData
    from app.services.archive.package.rebuild_normalized import rebuild_raw_measurements

    await _seed(package_sessions)
    async with package_sessions.begin() as session:
        session.add(
            RawHealthData(
                google_data_point_id="synthetic/unknown",
                data_type="invented-type",
                raw_json={"inventedType": {"value": 1}},
                payload_hash="c" * 64,
                first_seen_at=T0,
                last_seen_at=T0,
                payload_received_at=T0,
                payload_source="fixture",
            )
        )
    await _empty_candidate(package_sessions)
    with pytest.raises(RebuildError) as caught:
        await rebuild_raw_measurements(package_sessions)
    assert (caught.value.code, caught.value.table) == ("unknown_raw_type", None)


def test_projection_readiness_is_the_readers_own():
    from app.cli import package_rebuild
    from app.services.readers import (
        coverage_maintenance,
        heart_maintenance,
        step_maintenance,
        step_packets,
    )

    probes = package_rebuild.PROBES
    assert probes.heart_ready is heart_maintenance.fill_is_ready
    assert probes.steps_ready is step_maintenance.fill_is_ready
    assert probes.coverage_ready is coverage_maintenance.fill_is_ready
    assert probes.step_dirty is step_packets.dirty


def test_rebuild_role_reads_no_owner_notes_bodies_or_credentials():
    from app.cli import package_rebuild

    readable = set(package_rebuild.readable())
    secret = {n for n, spec in TABLE_CATALOG.items() if spec.category == TableClass.SECRET}
    assert not readable & secret
    assert not readable & package_rebuild.UNREAD
    assert package_rebuild.UNREAD <= TABLE_CATALOG.keys()
    # Everything it writes, it may read; everything archive-class it replays from, too.
    assert set(package_rebuild.writable()) <= readable
    assert {"raw_health_data", "apple_raw_records", "garmin_raw_records"} <= readable


async def test_a_source_exported_before_its_caches_were_built_rebuilds_and_counts_fills(
    package_sessions,
):
    """The ordinary state after a sync: new rows whose hour caches the scheduler has not built
    yet. Cache keys compare through the readers' fallback and turn ready; rows the rebuild
    newly fills in the coverage_sources lookup table are counted, not refused (UYGULAMA I.3).
    On PostgreSQL the caches exist and start unbuilt; on the test engine they stay empty."""
    from test_heart_corrections import heart

    from app.models.coverage_projection import CoverageSource

    await _seed(package_sessions)
    await store(package_sessions, "distance", _distance_point("leg", 1100, {"platform": "FITBIT"}))
    pulse = heart("pulse", at=T0 + timedelta(hours=8), beatsPerMinute=64)
    await store(package_sessions, "heart-rate", pulse)
    proofs, lines = await _package(package_sessions)
    ledger = proofs.ledger
    stale = {table: ledger.readiness.get(table, {}).get("stale", 0) for table in ledger.digests}
    await _empty_candidate(package_sessions)
    report = await rebuild_core(package_sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    async with package_sessions() as session:
        entries = await session.scalar(select(func.count()).select_from(CoverageSource))
    dictionary = report.tables["coverage_sources"]
    assert dictionary.compared_through == "coverage_hours" and dictionary.keys == 0
    assert dictionary.physical_only == (ledger.keys_for("coverage_sources"), entries)
    hours = ("coverage_hours", "google_step_hours", "google_heart_hours")
    if BACKEND != "postgres":
        # No hour caches on the test engine: nothing to refresh, and the package lists none.
        assert all(ledger.digests[table][0] == 0 for table in hours)
        assert entries == 0
        return
    for table in hours:
        # Not vacuous: the export really saw unbuilt caches, and the rebuild built them.
        assert stale[table] > 0, table
        # Without the package's rows (no snapshot) no stale label can be confirmed: each
        # transition is counted, as unverified, never as a confirmed refresh.
        outcome = report.tables[table]
        assert (outcome.refreshed, outcome.refreshed_unverified) == (0, stale[table]), table
        assert report.tables[table].target_readiness.get("ready") == stale[table], table
        assert not report.tables[table].target_readiness.get("stale"), table
    assert entries > 0


def _distance_point(name, millimeters, source):
    return {
        "name": f"synthetic/distance/{name}",
        "dataSource": source,
        "distance": {
            "interval": {
                "startTime": (T0 + timedelta(hours=10)).isoformat(),
                "endTime": (T0 + timedelta(hours=10, minutes=30)).isoformat(),
            },
            "millimeters": millimeters,
        },
    }


def test_every_derived_table_states_how_it_is_verified_against_raw():
    """Part I's reader rule covers the package catalogue: a derived table cannot be added
    without deciding how a reader's output from it is checked against the raw records."""
    from app.services.archive.package import catalog
    from app.services.providers.package_reader_parity import VERIFICATION

    derived = {
        name
        for name, spec in catalog.TABLE_CATALOG.items()
        if spec.category == catalog.TableClass.DERIVED
    }
    assert set(VERIFICATION) == derived
    assert all(entry.how for entry in VERIFICATION.values())
    compared = {name for name, entry in VERIFICATION.items() if entry.reader_parity}
    assert compared == {"coverage_hours", "derived_days", "google_heart_hours", "google_step_hours"}
