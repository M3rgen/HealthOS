"""I on PostgreSQL: rebuild core derived state on H2's private candidate, never copy it.

Source rows come from the application's own write paths with invented values; the package is
written by the real exporter and loaded by the real H1/H2 composition. The rebuild then runs
under the invocation's role, which may write derived tables and projection queues only.
"""

import asyncio
from datetime import timedelta

import psycopg
import pytest
from derived_records import T0, read, steps, store, summary
from sqlalchemy import func, select, text, update
from support.migration_chain import METRIC_HISTORY
from test_heart_corrections import heart
from test_pg_package_load import installation as installation
from test_pg_package_load import scratch as scratch
from test_pg_package_replay_inputs import _build_coverage, _distance
from test_pg_package_target import template_pair as template_pair

from app.cli import package_load, package_rebuild
from app.cli.package_checks import daily_checks
from app.core.config import Settings
from app.models.health import Distance, HeartRate, Steps
from app.models.heart_projection import HeartHour
from app.services.archive.package import export
from app.services.archive.package.rebuild_normalized import QuarantineResult, RebuildError
from app.services.interpretation.canonical_daily import METHOD
from app.services.readers import heart_maintenance, step_maintenance
from scripts import package_candidate

# Makes candidates under a package reservation, like test_pg_package_load.py.
pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(300),
    pytest.mark.server_wide("candidates"),
]
OPTIONS = package_rebuild.RebuildOptions(device="Garmin")
BAND = {"platform": "FITBIT", "device": {"displayName": "Synthetic band"}}


async def _seed(sessions, *, timezone="UTC"):
    await store(sessions, "steps", steps("walk", 4321, start=T0 + timedelta(hours=7)))
    await store(sessions, "steps", steps("stroll", 812, start=T0 + timedelta(hours=9)))
    await store(
        sessions, "heart-rate", heart("pulse-a", T0 + timedelta(hours=8), beatsPerMinute=61)
    )
    await store(
        sessions,
        "heart-rate",
        heart("pulse-b", T0 + timedelta(hours=8, minutes=5), beatsPerMinute=73),
    )
    await store(
        sessions, "daily-resting-heart-rate", summary("daily-resting-heart-rate", beatsPerMinute=57)
    )
    await store(sessions, "distance", _distance("leg", 1100, BAND))
    await _warm(sessions)
    await read(sessions, timezone=timezone)


async def _warm(sessions):
    await heart_maintenance.backfill_heart_hours(sessions)
    await heart_maintenance.refresh_heart_hours(sessions, limit=168)
    await step_maintenance.refresh_step_hours(sessions, budget=30)
    await _build_coverage(sessions)
    assert await heart_maintenance.fill_is_ready(sessions)
    assert await step_maintenance.fill_is_ready(sessions)


async def _export(sessions, path, *, derived=True, timezone="UTC"):
    async with sessions() as session:
        with path.open("wb") as file:
            await export.export_snapshot(
                session,
                file,
                export.ExportOptions(derived=derived),
                daily_checks(Settings(_env_file=None), timezone=timezone),
            )
    return path


async def _ids(sessions, model):
    async with sessions() as session:
        return set(await session.scalars(select(model.id)))


def _restore(path, installation, scratch, inspect, options=OPTIONS):
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        report = package_rebuild.rebuild_candidate(loaded, options)
        with package_candidate.owner_connection(loaded.candidate) as owner:
            return report, inspect(owner, loaded)


_PRIVILEGES = """
SELECT c.relname, p.name
FROM pg_catalog.pg_class c
CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES',
                        'TRIGGER']) AS p(name)
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND has_table_privilege(%s, c.oid, p.name)
"""
_SEQUENCE_PRIVILEGES = """
SELECT c.relname, p.name
FROM pg_catalog.pg_class c
CROSS JOIN unnest(ARRAY['USAGE', 'SELECT', 'UPDATE']) AS p(name)
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'S'
  AND has_sequence_privilege(%s, c.oid, p.name)
"""
_OWNED = """
SELECT s.relname FROM pg_catalog.pg_class s
JOIN pg_catalog.pg_depend d ON d.objid = s.oid AND d.classid = 'pg_catalog.pg_class'::regclass
JOIN pg_catalog.pg_class t ON t.oid = d.refobjid
WHERE s.relkind = 'S' AND d.deptype IN ('a', 'i')
  AND t.relnamespace = 'public'::regnamespace AND t.relname = ANY(%s)
"""


def _rows(owner, query, *parameters):
    return owner.execute(query, parameters or None).fetchall()


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
async def test_rebuild_without_copying_derived_rows(
    pg_sessions, installation, scratch, tmp_path, derived
):
    await _seed(pg_sessions)
    source_steps = await _ids(pg_sessions, Steps)
    source_hearts = await _ids(pg_sessions, HeartRate)
    path = await _export(pg_sessions, tmp_path / "source.zip", derived=derived)

    def inspect(owner, loaded):
        role = loaded.candidate.role
        found = {
            "steps": {row[0] for row in _rows(owner, "SELECT id FROM steps")},
            "heart_rate": {row[0] for row in _rows(owner, "SELECT id FROM heart_rate")},
            "packets": _rows(
                owner, "SELECT count(*) FROM google_heart_hours WHERE revision = built_revision"
            ),
            "cells": _rows(owner, "SELECT count(*) FROM coverage_hours WHERE counted > 0"),
            "days": _rows(owner, "SELECT timezone, method FROM derived_days"),
            "grants": _rows(
                owner,
                "SELECT count(*) FROM information_schema.role_table_grants WHERE grantee = %s",
                role,
            ),
        }
        # The rebuild role, granted again: its whole privilege set, PUBLIC included.
        package_rebuild.isolate(owner, role)
        try:
            found["privileges"] = set(_rows(owner, _PRIVILEGES, role))
            found["sequences"] = set(_rows(owner, _SEQUENCE_PRIVILEGES, role))
            found["sequences_expected"] = {
                (name, privilege)
                for (name,) in _rows(owner, _OWNED, package_rebuild.writable())
                for privilege in ("USAGE", "SELECT", "UPDATE")
            }
            found["schema"] = _rows(
                owner,
                "SELECT has_schema_privilege(%s, 'public', 'USAGE'), "
                "has_schema_privilege(%s, 'public', 'CREATE')",
                role,
                role,
            )
            for statement in (
                "UPDATE raw_health_data SET payload_source = payload_source",
                "DELETE FROM raw_health_data",
                "INSERT INTO raw_api_responses (fetched_at) VALUES (now())",
                "SELECT count(*) FROM oauth_tokens",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege), owner.transaction():
                    owner.execute(f'SET LOCAL ROLE "{role}"')
                    owner.execute(statement)
            with owner.transaction():
                owner.execute(f'SET LOCAL ROLE "{role}"')
                owner.execute("UPDATE steps SET device = device")
        finally:
            package_rebuild.release(owner, role)
        return found

    seen = []

    async def settings(sessions):
        # J's hook runs on a rebuild session: the settings every rebuild session carries.
        async with sessions() as session:
            seen.append(
                tuple(
                    (
                        await session.execute(
                            text(
                                "SELECT current_setting('search_path'), "
                                "current_setting('TimeZone'), current_setting('jit'), "
                                "current_user = session_user, "
                                "current_setting('client_min_messages')"
                            )
                        )
                    ).one()
                )
            )

    options = package_rebuild.RebuildOptions(device="Garmin", plugin_replay=settings)
    report, found = await asyncio.to_thread(_restore, path, installation, scratch, inspect, options)
    assert seen == [("public", "UTC", "off", False, "error")]
    assert found["privileges"] == {(name, "SELECT") for name in package_rebuild.readable()} | {
        (name, privilege)
        for name in package_rebuild.writable()
        for privilege in ("INSERT", "UPDATE", "DELETE")
    }
    assert found["sequences"] == found["sequences_expected"]
    assert found["schema"] == [(True, False)]
    assert len(found["steps"]) == 2 and len(found["heart_rate"]) == 2
    if derived:
        # Every normalized row is new: rebuilt with a fresh generated ID, never copied.
        assert not found["steps"] & source_steps and not found["heart_rate"] & source_hearts
        assert report.raw.rebuilt["steps"] == 2 and report.raw.kept_rows["steps"] == 0
    else:
        # The current normalizer reproduces every Google row: none was kept as sole evidence.
        assert report.raw.kept_rows.get("steps", 0) == 0
    assert found["packets"] == [(1,)] and found["cells"][0][0] >= 1
    assert found["days"] == [("UTC", METHOD)]
    # Grants were released before the handoff continued.
    assert found["grants"] == [(0,)]
    for table in ("steps", "heart_rate", "google_heart_hours", "google_step_hours", "derived_days"):
        assert report.tables[table].keys >= 1, table
    assert report.tables["coverage_hours"].keys >= 1
    assert report.days == 1


async def test_quarantine_precedes_coverage(
    pg_sessions, installation, scratch, tmp_path, monkeypatch
):
    await _seed(pg_sessions)
    async with pg_sessions.begin() as session:
        await session.execute(
            update(Distance).values(is_quarantined=True, quarantine_reason="invented_exclusion")
        )
    await _build_coverage(pg_sessions)
    async with pg_sessions() as session:
        quarantined = await session.scalar(
            text("SELECT sum(quarantined) FROM coverage_hours WHERE data_type = 'distance'")
        )
    assert quarantined == 1
    path = await _export(pg_sessions, tmp_path / "quarantine.zip")

    def cells(owner, _loaded):
        return _rows(
            owner,
            "SELECT sum(counted), sum(quarantined) FROM coverage_hours "
            "WHERE data_type = 'distance'",
        )

    report, found = await asyncio.to_thread(_restore, path, installation, scratch, cells)
    assert (report.quarantine.applied, report.quarantine.already) == (1, 0)
    assert found == [(0, 1)]

    # Without the decision the regenerated row is counted: the cells differ, and the rebuild
    # names the projection rather than publishing a count the source never showed.
    async def skipped(_sessions, marks):
        list(marks)
        return QuarantineResult(0, 0)

    monkeypatch.setattr(package_rebuild, "apply_quarantine", skipped)
    with pytest.raises(RebuildError) as caught:
        await asyncio.to_thread(_restore, path, installation, scratch, cells)
    assert (caught.value.code, caught.value.table) == ("semantic_digest", "coverage_hours")


async def test_stale_cache_fallback_and_nondefault_zone(
    pg_sessions, installation, scratch, tmp_path
):
    zone = "Europe/Brussels"
    await _seed(pg_sessions, timezone=zone)
    async with pg_sessions() as session:
        built = await session.get(HeartHour, T0 + timedelta(hours=8))
        assert built is not None and built.revision == built.built_revision
        built_digest = built.digest
    # A later sample in the same hour: the stored packet is now stale. A copy of it would
    # carry the old two samples; the reader's fallback, and the package's proof, has three.
    await store(
        pg_sessions,
        "heart-rate",
        heart("pulse-c", T0 + timedelta(hours=8, minutes=9), beatsPerMinute=88),
    )
    async with pg_sessions() as session:
        stale = await session.get(HeartHour, T0 + timedelta(hours=8))
        assert stale.revision != stale.built_revision and stale.digest == built_digest
        assert await session.scalar(select(func.count()).select_from(HeartRate)) == 3
    path = await _export(pg_sessions, tmp_path / "stale.zip", timezone=zone)

    def packet(owner, _loaded):
        return {
            "packet": _rows(
                owner,
                "SELECT revision = built_revision, digest, jsonb_array_length(samples::jsonb) "
                "FROM google_heart_hours WHERE bucket = %s",
                T0 + timedelta(hours=8),
            ),
            "days": _rows(owner, "SELECT day, timezone FROM derived_days ORDER BY day"),
        }

    report, found = await asyncio.to_thread(_restore, path, installation, scratch, packet)
    outcome = report.tables["google_heart_hours"]
    assert outcome.source_readiness == {"stale": 1}
    assert outcome.target_readiness == {"ready": 1}
    assert outcome.refreshed == 1
    [(ready, digest, samples)] = found["packet"]
    # The product rebuilds the packet from the archive: ready, three samples, a new digest.
    assert ready and samples == 3 and digest != built_digest
    assert found["days"] == [(T0.date(), zone)]
    assert report.tables["derived_days"].target_readiness == {"ready": 1}


async def test_restored_sole_rows_stay_exact_beside_rebuilt_rows(
    pg_sessions, installation, scratch, tmp_path
):
    from test_package_rebuild import _seed_providers

    from app.models.apple import AppleRawRecord

    await _seed_providers(pg_sessions)
    async with pg_sessions() as session:
        sole = set(
            await session.scalars(select(Steps.id).where(Steps.provider.in_(("APPLE", "GARMIN"))))
        )
        assert await session.scalar(select(func.count()).select_from(AppleRawRecord)) == 2
    assert len(sole) == 2
    derived = await _export(pg_sessions, tmp_path / "derived.zip")
    opted_out = await _export(pg_sessions, tmp_path / "no-derived.zip", derived=False)

    def steps_ids(owner, _loaded):
        return {row[0] for row in _rows(owner, "SELECT id FROM steps")}

    # With derived snapshots: Apple and native Garmin rows are rebuilt by their normalizers.
    report, ids = await asyncio.to_thread(_restore, derived, installation, scratch, steps_ids)
    assert report.providers["apple"] >= 2 and report.providers["garmin"] >= 5
    assert len(ids) == 4 and not ids & sole

    # Without: they are the package's sole measurements, restored exactly and left alone.
    report, ids = await asyncio.to_thread(_restore, opted_out, installation, scratch, steps_ids)
    assert report.providers["apple_restored"] == 2 and report.providers["garmin_restored"] >= 5
    assert sole <= ids and len(ids) == 4

    # A step that touched a restored row is caught even where the semantic comparison cannot
    # see it (a row time is excluded from it): the restored image is checked row by row.
    async def touch(sessions):
        async with sessions.begin() as session:
            await session.execute(
                update(Steps).where(Steps.provider == "APPLE").values(updated_at=T0)
            )

    touched = package_rebuild.RebuildOptions(device="Garmin", plugin_replay=touch)
    with pytest.raises(RebuildError) as caught:
        await asyncio.to_thread(_restore, opted_out, installation, scratch, steps_ids, touched)
    assert (caught.value.code, caught.value.table) == ("archive_changed", None)


async def test_shared_normalized_key_refuses_with_snapshots_and_keeps_the_winner_without(
    pg_sessions, installation, scratch, tmp_path
):
    from test_package_rebuild import _seed_shared_key

    await _seed_shared_key(pg_sessions)
    # Every projection of the source built, as the scheduler would have done.
    await package_rebuild._projections(pg_sessions)
    derived = await _export(pg_sessions, tmp_path / "derived.zip")
    opted_out = await _export(pg_sessions, tmp_path / "no-derived.zip", derived=False)

    def vo2(owner, _loaded):
        return _rows(owner, "SELECT metric_type, ml_per_kg_min FROM vo2_max")

    with pytest.raises(RebuildError) as caught:
        await asyncio.to_thread(_restore, derived, installation, scratch, vo2)
    assert (caught.value.code, caught.value.table) == ("normalized_collision", "vo2_max")
    report, rows = await asyncio.to_thread(_restore, opted_out, installation, scratch, vo2)
    assert report.raw.kept_records["vo2_max"] == 2 and report.raw.kept_rows["vo2_max"] == 1
    assert [(kind, float(value)) for kind, value in rows] == [("daily-vo2-max", 47.25)]


async def test_coverage_sources_built_after_export_are_counted_and_checked_through_cells(
    pg_sessions, installation, scratch, tmp_path
):
    """A source exported while a new data source's coverage cells were unbuilt (the state
    after any sync until the scheduler runs). The rebuild fills the lookup table; that is
    counted. A wrong entry is still caught, through the cells that resolve it."""
    await _seed(pg_sessions)
    await store(pg_sessions, "distance", _distance("other-leg", 900, {"platform": "HEALTH_KIT"}))
    async with pg_sessions() as session:
        exported = await session.scalar(text("SELECT count(*) FROM coverage_sources"))
    path = await _export(pg_sessions, tmp_path / "dirty.zip")

    def entries(owner, _loaded):
        return _rows(owner, "SELECT count(*) FROM coverage_sources")[0][0]

    report, rebuilt = await asyncio.to_thread(_restore, path, installation, scratch, entries)
    dictionary = report.tables["coverage_sources"]
    assert dictionary.compared_through == "coverage_hours"
    assert dictionary.physical_only == (exported, rebuilt) and rebuilt > exported
    # Stale through dirty markers the package does not carry: counted, but not confirmed.
    coverage = report.tables["coverage_hours"]
    assert coverage.refreshed_unverified >= 1 and coverage.refreshed == 0

    # A wrong source behind a built cell: the cells' proof carries the resolved value.
    from app.cli.package_rebuild import cache_readers
    from app.services.archive.package.rebuild_normalized import compare_proofs, ledger_from_rows
    from app.services.providers.package_replay_inputs import replay_adapters

    async def ledger():
        async with pg_sessions() as session:
            return await ledger_from_rows(
                export.derived_proofs(
                    session, export.ExportOptions(), replay_adapters(cache_readers())
                )
            )

    await package_rebuild._projections(pg_sessions)
    built = await ledger()
    async with pg_sessions.begin() as session:
        await session.execute(
            text(
                "UPDATE coverage_sources SET source = CAST(:value AS jsonb) WHERE digest = "
                "(SELECT min(digest) FROM coverage_sources WHERE source IS NOT NULL)"
            ),
            {"value": '{"platform": "INVENTED"}'},
        )
    with pytest.raises(RebuildError) as caught:
        compare_proofs(built, await ledger())
    assert (caught.value.code, caught.value.table) == ("semantic_digest", "coverage_hours")


# The revision below each projection's migration (0036 heart, 0050 steps, 0052 coverage).
_BEFORE = {"google_heart_hours": "20261112_0035", "google_step_hours": METRIC_HISTORY}


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
@pytest.mark.parametrize("below", sorted(_BEFORE))
async def test_an_archive_upgraded_with_data_restores_before_its_first_fill(
    pg_sessions, alembic_config, installation, scratch, tmp_path, below, derived
):
    """An archive holding heart, step and distance rows is upgraded through the projection's
    migration (taken down below it, then up to head): the migration installs empty caches and
    triggers without queueing the old rows, so before the first fill there is no packet, cell
    or dirty marker and the package lists no proof line for them. The candidate builds them;
    each equals the raw fallback, so it is accepted, counted as prefilled, and the source's
    cache state stays unverified (partial)."""
    from alembic import command

    await store(sessions := pg_sessions, "steps", steps("walk", 4321, start=T0))
    await store(sessions, "heart-rate", heart("pulse", T0 + timedelta(hours=1), beatsPerMinute=61))
    await store(sessions, "distance", _distance("leg", 1100, BAND))
    engine = sessions.kw["bind"]
    await engine.dispose()
    command.downgrade(alembic_config, _BEFORE[below])
    command.upgrade(alembic_config, "head")
    await engine.dispose()  # the upgrade replaced the triggers this pool's plans saw
    expected = {"coverage_hours", "google_step_hours"}
    if below == "google_heart_hours":
        expected.add("google_heart_hours")
    async with sessions() as session:
        for table in sorted(expected):
            count = await session.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
            assert count == 0, table
    path = await _export(sessions, tmp_path / "source.zip", derived=derived)
    report, _ = await asyncio.to_thread(
        _restore, path, installation, scratch, lambda owner, loaded: None
    )
    assert expected <= set(report.prefilled), report.prefilled
    assert report.partially_verified
