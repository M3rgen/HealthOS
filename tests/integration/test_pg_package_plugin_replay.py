"""Part J on PostgreSQL: plugin history and projections restored with no plugin worker.

Source rows come from the application's own write paths with invented values; the package is
written by the real exporter, loaded by the real H1/H2 composition (inert plugin owners) and
rebuilt by part I under the invocation's role, whose replay step is part J's: the role may
read ``installed_plugins`` but not lock it, and may write derived tables only.
"""

import asyncio
from datetime import timedelta
from functools import partial
from uuid import UUID

import pytest
from derived_records import steps, store
from sqlalchemy import select, text, update
from support.metric_history import prepared
from test_package_export import seed_split_chunks
from test_package_options import WHEN
from test_package_plugin_replay import OWNER, _project, _record, seed_history
from test_pg_package_load import installation as installation
from test_pg_package_load import scratch as scratch
from test_pg_package_target import template_pair as template_pair

from app.cli import package_load, package_rebuild
from app.cli.package_checks import daily_checks
from app.core.config import Settings
from app.models.health import ExerciseSession, HeartRateVariability, ScalarMetric
from app.models.plugin_archive import PluginLegacyArchive, PluginRecord
from app.models.plugin_projection import PluginProjectionOutput
from app.models.state import RawHealthData
from app.services.archive.package import export, load
from app.services.archive.package.rebuild_contract import PLUGIN_INPUTS
from app.services.archive.package.rebuild_normalized import RebuildError
from app.services.operations.metric_history_store import MetricHistoryStore
from scripts import package_candidate

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(300),
    pytest.mark.server_wide("candidates"),
]
OPTIONS = package_rebuild.RebuildOptions(device="Garmin")
NORMALIZED = (ExerciseSession, HeartRateVariability, ScalarMetric)


async def _legacy_walk(sessions):
    """A projected walk whose receipt became a retained legacy reference: the mapping names a
    raw record by its registered relation and key, and that record was corrected later."""
    walk = str(UUID(int=0x401))
    await _record(sessions, walk, "walk", {"synthetic": "walk"}, WHEN)
    await _project(
        sessions,
        walk,
        "walk",
        "exercise_sessions",
        {"start_time": WHEN, "end_time": WHEN + timedelta(minutes=25), "exercise_type": "walking"},
    )
    await store(sessions, "steps", steps("fixture-legacy", 7, start=WHEN))
    async with sessions.begin() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
        session.add(
            PluginLegacyArchive(
                id=str(UUID(int=0x402)),
                plugin_id=OWNER,
                evidence_type="record",
                legacy_table="raw_health_data",
                legacy_pk=str(raw.id),
                channel="fixture",
                kind="activity",
                source_key="walk",
                content_hash=raw.payload_hash,
                canonical_record_id="legacy:fixture-walk",
                verified_count=1,
                verified_sha256="b" * 64,
            )
        )
        ledger = await session.get(
            PluginProjectionOutput, ("exercise_sessions", "plugin:fixture.projection:walk")
        )
        assert ledger is not None
        ledger.record_id = "legacy:fixture-walk"
        ledger.source_record_id = "retained-walk-label"
        await session.execute(
            update(ExerciseSession)
            .where(ExerciseSession.id == ledger.row_id)
            .values(source_record_id="retained-walk-label", device="Synthetic legacy device")
        )
    await store(sessions, "steps", steps("fixture-legacy", 13, start=WHEN))


async def _seed(sessions):
    history = await seed_history(sessions)
    await _legacy_walk(sessions)
    # A recorded output whose v1 line passes the generic proof line limit (review J-2).
    wide = str(UUID(int=0x501))
    await _record(sessions, wide, "k" * 510, {"synthetic": "wide"}, WHEN)
    await _project(
        sessions,
        wide,
        "x" * 480,
        "exercise_sessions",
        {
            "start_time": WHEN,
            "end_time": WHEN + timedelta(minutes=1),
            "activity_summary": {"observations": ["c" * 8192] * 127 + ["d" * 6960]},
        },
    )
    # A detached stream: retained chunks, no final receipt.
    await seed_split_chunks(sessions, (b"fixture-chunk-1", b"fixture-chunk-2"), one_stream=True)
    # Old and new plugin metric results.
    results = MetricHistoryStore(sessions)
    await results.append(prepared())
    await results.append(prepared(2, value=8.75))
    # A quarantined projected scalar: the decision is applied after the replay wrote it.
    async with sessions.begin() as session:
        await session.execute(
            update(ScalarMetric).values(is_quarantined=True, quarantine_reason="invented_exclusion")
        )
    return history


async def _source(sessions):
    found = {}
    async with sessions() as session:
        for model in NORMALIZED:
            table = model.__table__
            columns = [c for c in table.c if c.name not in {"id", "created_at", "updated_at"}]
            found[table.name] = sorted(
                tuple(row) for row in (await session.execute(select(*columns))).all()
            )
        found["ledger"] = sorted(
            tuple(row)
            for row in (
                await session.execute(
                    text(
                        "SELECT kind, normalized_key, plugin_id, provider, source_code, output_key,"
                        " channel, raw_kind, source_key, record_id, source_record_id,"
                        " extra_fields::text FROM plugin_projection_outputs"
                    )
                )
            ).all()
        )
        for name, key in (
            ("plugin_records", "id"),
            ("plugin_metric_results", "id"),
            ("plugin_payload_chunks", "stream_id, ordinal"),
            ("plugin_legacy_archives", "id"),
        ):
            found[name] = sorted(
                tuple(row) for row in (await session.execute(text(f"SELECT {key} FROM {name}")))
            )
    return found


def _candidate_rows(owner):
    found = {}
    for model in NORMALIZED:
        table = model.__table__
        names = ", ".join(
            c.name for c in table.c if c.name not in {"id", "created_at", "updated_at"}
        )
        found[table.name] = sorted(
            tuple(row) for row in owner.execute(f"SELECT {names} FROM {table.name}").fetchall()
        )
    found["ledger"] = sorted(
        tuple(row)
        for row in owner.execute(
            "SELECT kind, normalized_key, plugin_id, provider, source_code, output_key, channel,"
            " raw_kind, source_key, record_id, source_record_id, extra_fields::text"
            " FROM plugin_projection_outputs"
        ).fetchall()
    )
    for name, key in (
        ("plugin_records", "id"),
        ("plugin_metric_results", "id"),
        ("plugin_payload_chunks", "stream_id, ordinal"),
        ("plugin_legacy_archives", "id"),
    ):
        found[name] = sorted(
            tuple(row) for row in owner.execute(f"SELECT {key} FROM {name}").fetchall()
        )
    return found


_RUNTIME = (
    "plugin_operations",
    "plugin_versions",
    "plugin_settings",
    "plugin_activation_slot",
    "plugin_applied_revisions",
    "plugin_job_runs",
    "plugin_runtime_capacity",
    "plugin_send_grants",
    "plugin_restart_sessions",
    "plugin_event_outbox",
)


async def _export(sessions, path, *, derived):
    async with sessions() as session:
        with path.open("wb") as file:
            await export.export_snapshot(
                session,
                file,
                export.ExportOptions(derived=derived),
                daily_checks(Settings(_env_file=None), timezone="UTC"),
            )
    return path


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
async def test_full_plugin_history_and_projection_with_no_workers(
    pg_sessions, installation, scratch, tmp_path, derived
):
    stale, newer, _old_run, new_run = await _seed(pg_sessions)
    wide = str(UUID(int=0x501))
    source = await _source(pg_sessions)
    path = await _export(pg_sessions, tmp_path / "plugins.zip", derived=derived)
    seen = []

    def restore():
        with package_load.loaded_candidate(path, installation, scratch) as loaded:
            replay = package_rebuild.replay_from(partial(package_rebuild._lines, loaded.package))

            async def under_role(sessions):
                # Part J's step on a rebuild session: the role reads the owners, cannot lock
                # them the way the live projection writer does, and writes no owner.
                async with sessions() as session:
                    seen.append(await session.scalar(text("SELECT current_user = session_user")))
                    await session.execute(text("SELECT id FROM installed_plugins"))
                # FOR NO KEY UPDATE is what the live writer's with_for_update(key_share=True)
                # renders on PostgreSQL; FOR KEY SHARE is what a key-share lock would be.
                for lock in ("FOR KEY SHARE", "FOR NO KEY UPDATE"):
                    async with sessions() as session:
                        try:
                            await session.execute(text(f"SELECT id FROM installed_plugins {lock}"))
                        except Exception as error:  # noqa: BLE001 - the driver's privilege error
                            seen.append(type(getattr(error, "orig", error)).__name__)
                return await replay(sessions)

            # Without a replay step of its own, the rebuild runs part J's (``replay_from``).
            options = (
                package_rebuild.RebuildOptions(device="Garmin", plugin_replay=under_role)
                if derived
                else OPTIONS
            )
            report = package_rebuild.rebuild_candidate(loaded, options)
            with package_candidate.owner_connection(loaded.candidate) as owner:
                # Exactly H2's inert owners, nothing else; no runtime row of any kind.
                load.check_inert_owners(owner, loaded.package)
                runtime = {
                    name: owner.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                    for name in _RUNTIME
                }
                grants = owner.execute(
                    "SELECT count(*) FROM information_schema.role_table_grants WHERE grantee = %s",
                    (loaded.candidate.role,),
                ).fetchone()[0]
                return report, _candidate_rows(owner), runtime, grants

    report, found, runtime, grants = await asyncio.to_thread(restore)
    assert seen == ([False, "InsufficientPrivilege", "InsufficientPrivilege"] if derived else [])
    assert report.replayed is not None
    assert dict(report.replayed.outputs) == {
        "exercise_sessions": 4,
        "heart_rate_variability": 1,
        "scalar_metrics": 1,
    }
    assert report.tables["plugin_projection_outputs"].keys == 6
    assert (report.quarantine.applied, report.quarantine.already) == (1, 0)
    # Original keys of every retained archive row, every projected value and every link.
    assert found == source
    bound = {row[5]: row[9] for row in found["ledger"]}
    assert bound == {
        "workout": stale,
        "run": new_run,
        "hrv": stale,
        "level": stale,
        "walk": "legacy:fixture-walk",
        "x" * 480: wide,
    }
    assert newer not in bound.values()
    assert len(found["plugin_metric_results"]) == 2 and len(found["plugin_payload_chunks"]) == 2
    assert runtime == dict.fromkeys(_RUNTIME, 0)
    assert grants == 0


@pytest.mark.parametrize("plant", ["todays-winner", "ledger-owner"])
async def test_a_wrong_binding_is_refused(pg_sessions, installation, scratch, tmp_path, plant):
    stale, newer, _old_run, _new_run = await seed_history(pg_sessions)
    async with pg_sessions() as session:
        newer_hash = await session.scalar(
            select(PluginRecord.content_hash).where(PluginRecord.id == newer)
        )
    path = await _export(pg_sessions, tmp_path / "winner.zip", derived=True)

    def restore():
        with package_load.loaded_candidate(path, installation, scratch) as loaded:
            lines = partial(package_rebuild._lines, loaded.package)

            def moved(name):
                for line in lines(name):
                    if name == PLUGIN_INPUTS and line["record_id"] == stale:
                        line = line | {"record_id": newer, "content_hash": newer_hash}
                    yield line

            genuine = package_rebuild.replay_from(lines)

            async def owner_changed(sessions):
                # A genuine replay, then only the ledger's owner binding differs (under the
                # rebuild role, which may write the derived ledger).
                result = await genuine(sessions)
                async with sessions.begin() as session:
                    await session.execute(
                        update(PluginProjectionOutput)
                        .where(PluginProjectionOutput.output_key == "workout")
                        .values(source_code="another.owner")
                    )
                return result

            replay = (
                package_rebuild.replay_from(moved) if plant == "todays-winner" else owner_changed
            )
            options = package_rebuild.RebuildOptions(device="Garmin", plugin_replay=replay)
            package_rebuild.rebuild_candidate(loaded, options)

    with pytest.raises(RebuildError) as caught:
        await asyncio.to_thread(restore)
    if plant == "todays-winner":
        # The historical decision assigned to today's winner differs from the source's.
        assert caught.value.code == "semantic_digest"
        assert caught.value.table in {"exercise_sessions", "heart_rate_variability"}
    else:
        assert (caught.value.code, caught.value.table) == (
            "semantic_digest",
            "plugin_projection_outputs",
        )
