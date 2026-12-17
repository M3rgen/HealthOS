"""Part J on the test engine: recorded plugin outputs and sample rows replayed from a package.

Invented values only. The candidate here is the source database with every derived row the
package does not restore removed and its plugin owners turned into H2's inert rows, as H2's
loader leaves them; tests/integration/test_pg_package_plugin_replay.py runs the real H1/H2
handoff and the rebuild role's grants on PostgreSQL.
"""

import io
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from uuid import UUID
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest
from derived_records import steps, store
from sqlalchemy import Text, cast, delete, func, literal, select, text, update
from support.pg_backend import BACKEND
from test_package_export import export_settings as export_settings
from test_package_export import members, table_rows
from test_package_export import package_sessions as package_sessions
from test_package_options import WHEN, _seed_projection, archive_at, jsonl

from app.cli import package_rebuild
from app.cli.package_checks import daily_checks
from app.cli.package_rebuild import (
    RebuildOptions,
    proofs_from,
    quarantine_marks,
    rebuild_core,
    replay_from,
)
from app.core.config import Settings
from app.core.fit import FIT_FILE
from app.core.jsonb import READER_LIMIT, stored_body
from app.core.normalization import payload_hash
from app.core.plugin_types import ProjectionOutput
from app.db.base import Base
from app.db.dialect import database
from app.models.health import ExerciseSession, HeartRateVariability, ScalarMetric, Steps
from app.models.plugin_archive import PluginLegacyArchive, PluginRecord
from app.models.plugin_projection import PluginProjectionOutput
from app.models.plugins import InstalledPlugin
from app.models.raw_versions import RawHealthDataVersion
from app.models.state import RawHealthData
from app.services.archive.package import export
from app.services.archive.package.catalog import TABLE_CATALOG, TableClass
from app.services.archive.package.load import INERT_REGISTRY
from app.services.archive.package.rebuild_contract import (
    PLUGIN_INPUTS,
    SAMPLE_RECIPE,
    RebuildContractError,
)
from app.services.archive.package.rebuild_normalized import NORMALIZED, RebuildError, jsonl_objects
from app.services.archive.plugin_adoption import content_hash
from app.services.providers import demo_archive, package_replay, package_replay_inputs
from app.services.providers.demo_data import generate
from app.services.providers.plugin_sources import PluginProjectionWriter

CHECKS = daily_checks(Settings(_env_file=None), timezone="UTC")
OWNER = "fixture.projection"
DERIVED = sorted(
    name for name, spec in TABLE_CATALOG.items() if spec.category == TableClass.DERIVED
)
# What H2 makes of every owner the package names (``load._OWNERS``).
INERT = {
    "registry_identity": INERT_REGISTRY,
    "state": "disabled",
    "enabled": False,
    "generation": 0,
    "desired_version": None,
    "current_version": None,
    "operation_id": None,
    "error_code": None,
}


def _lines(archive):
    return lambda name: jsonl_objects([archive.read(name)])


async def _package(sessions, *, derived):
    archive = await archive_at(sessions, export.ExportOptions(derived=derived), CHECKS)
    lines = _lines(archive)
    return archive, proofs_from(lines, derived=derived, omit_location=False), lines


async def _candidate(sessions, archive, *, derived):
    """What H2 hands over on this engine: no derived row except the sole measurements a
    package without derived snapshots kept, and every plugin owner inert."""
    async with sessions.begin() as session:
        for name in DERIVED:
            table = Base.metadata.tables[name]
            statement = delete(table)
            kept = [] if derived or name not in NORMALIZED else table_rows(archive, name)
            if kept:
                statement = statement.where(table.c.id.not_in([UUID(row["id"]) for row in kept]))
            await session.execute(statement)
        await session.execute(update(InstalledPlugin).values(**INERT))


async def _rebuild(sessions, proofs, lines, replay=None):
    options = RebuildOptions(device="Garmin", plugin_replay=replay or replay_from(lines))
    return await rebuild_core(sessions, proofs, lambda: quarantine_marks(lines), options)


async def _rows(sessions, model):
    async with sessions() as session:
        table = model.__table__
        result = await session.execute(select(table).order_by(table.c.google_data_point_id))
        return [
            {
                key: value
                for key, value in row.items()
                if key not in {"id", "created_at", "updated_at"} or model is Steps
            }
            for row in result.mappings()
        ]


async def _ledger(sessions):
    async with sessions() as session:
        table = PluginProjectionOutput.__table__
        result = await session.execute(select(table).order_by(table.c.normalized_key))
        return [{k: v for k, v in row.items() if k != "row_id"} for row in result.mappings()]


async def _project(sessions, receipt, key, kind, values):
    writer = PluginProjectionWriter(OWNER)
    async with sessions.begin() as session:
        await writer(session, writer.binding, ProjectionOutput(kind, key, receipt, values))


async def _record(sessions, identifier, source_key, body, received):
    async with sessions.begin() as session:
        session.add(
            PluginRecord(
                id=identifier,
                plugin_id=OWNER,
                channel="fixture",
                kind="activity",
                source_key=source_key,
                content_hash=content_hash(body),
                body=body,
                source_start_time=WHEN,
                source_timezone="Europe/Brussels",
                source_name="Synthetic strap",
                received_at=received,
            )
        )


async def _run_binding(sessions):
    """(normalized row, bound receipt, calories) of the ``run`` output."""
    async with sessions() as session:
        ledger = await session.get(
            PluginProjectionOutput, ("exercise_sessions", "plugin:fixture.projection:run")
        )
        assert ledger is not None
        row = await session.get(ExerciseSession, ledger.row_id)
        assert row is not None
        return row.id, ledger.record_id, row.calories_kcal


async def seed_history(sessions):
    """Plugin outputs with history: a stale output (a corrected version arrived and was never
    projected), a changed winner (re-projected to the newer version), an HRV and a scalar
    output. Returns (stale receipt, newer unprojected version, old run, new run)."""
    stale, _provider = await _seed_projection(sessions, dependent=False)
    old_run, new_run = str(UUID(int=0x301)), str(UUID(int=0x302))
    interval = {"start_time": WHEN, "end_time": WHEN + timedelta(minutes=40)}
    # A changed winner: the first run is projected, then corrected and projected again.
    await _record(sessions, old_run, "run", {"synthetic": "run-1"}, WHEN)
    await _project(
        sessions,
        old_run,
        "run",
        "exercise_sessions",
        interval | {"exercise_type": "running", "calories_kcal": 210.5},
    )
    first = await _run_binding(sessions)
    assert first[1:] == (old_run, Decimal("210.5"))
    await _record(sessions, new_run, "run", {"synthetic": "run-2"}, WHEN + timedelta(days=1))
    await _project(
        sessions,
        new_run,
        "run",
        "exercise_sessions",
        interval | {"exercise_type": "running", "calories_kcal": 233.25},
    )
    # The same source row now binds the second receipt with the new value.
    assert await _run_binding(sessions) == (first[0], new_run, Decimal("233.25"))
    await _project(
        sessions,
        stale,
        "hrv",
        "heart_rate_variability",
        {"start_time": WHEN, "value": 31, "unit": "ms", "metrics": {"sdnn_ms": 42}},
    )
    await _project(
        sessions,
        stale,
        "level",
        "scalar_metrics",
        {
            "start_time": WHEN,
            "end_time": WHEN + timedelta(minutes=1),
            "metric_type": "example",
            "value": 4.25,
            "unit": "count",
            "attributes": {"tag": "a", "flag": True},
        },
    )
    # The correction arrives later and is never projected: every output above stays stale.
    newer = str(UUID(int=999))
    await _record(sessions, newer, "workout", {"synthetic": 2}, WHEN.replace(year=2099))
    return stale, newer, old_run, new_run


# --- Recorded plugin outputs ------------------------------------------------------------------


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
async def test_projection_inputs_replay_without_code(package_sessions, monkeypatch, derived):
    stale, newer, old_run, new_run = await seed_history(package_sessions)
    source = {
        model: await _rows(package_sessions, model)
        for model in (ExerciseSession, HeartRateVariability, ScalarMetric)
    }
    ledger = await _ledger(package_sessions)
    archive, proofs, lines = await _package(package_sessions, derived=derived)
    assert len(jsonl(archive, PLUGIN_INPUTS)) == 4
    await _candidate(package_sessions, archive, derived=derived)

    # No plugin code, runtime or writer lock: the host writer's entry point is never used.
    def forbidden(*_args, **_kwargs):
        raise AssertionError("the plugin writer or runtime was reached")

    monkeypatch.setattr(PluginProjectionWriter, "__call__", forbidden)
    # One line per transaction: nothing depends on a batch holding a whole member.
    monkeypatch.setattr(package_replay, "BATCH", 1)
    report = await _rebuild(package_sessions, proofs, lines)
    assert report.replayed is not None
    assert dict(report.replayed.outputs) == {
        "exercise_sessions": 2,
        "heart_rate_variability": 1,
        "scalar_metrics": 1,
    }
    assert report.tables["plugin_projection_outputs"].keys == 4
    for model, rows in source.items():
        assert await _rows(package_sessions, model) == rows
    assert await _ledger(package_sessions) == ledger
    bound = {row["output_key"]: row["record_id"] for row in ledger}
    # The stale output keeps its archived receipt although a newer version now wins; the
    # re-projected one keeps the newer one. Neither is assigned to today's winner.
    assert bound == {"workout": stale, "run": new_run, "hrv": stale, "level": stale}
    assert newer not in bound.values() and old_run not in bound.values()
    async with package_sessions() as session:
        owner = await session.get(InstalledPlugin, OWNER)
        assert {key: getattr(owner, key) for key in INERT} == INERT


async def _plugin_tables(sessions):
    """Every plugin runtime table's row count: install, activation, grant and job state."""
    names = sorted(
        name
        for name in Base.metadata.tables
        if name.startswith("plugin_") and TABLE_CATALOG[name].category == TableClass.OPERATIONAL
    )
    async with sessions() as session:
        return {
            name: await session.scalar(select(func.count()).select_from(Base.metadata.tables[name]))
            for name in [*names, "installed_plugins"]
        }


@pytest.mark.parametrize(
    "change",
    [
        None,
        {"enabled": True},
        {"state": "active"},
        {"generation": 1},
        {"current_version": "1.0.0"},
        {"desired_version": "1.0.0"},
        {"registry_identity": "local-release-fixture"},
        {"error_code": "fixture"},
    ],
    ids=lambda change: "inert" if change is None else next(iter(change)),
)
async def test_disabled_owner_does_not_activate_plugin(package_sessions, change):
    await _seed_projection(package_sessions, dependent=False)
    archive, proofs, lines = await _package(package_sessions, derived=True)
    await _candidate(package_sessions, archive, derived=True)
    if change is not None:
        async with package_sessions.begin() as session:
            await session.execute(update(InstalledPlugin).values(**change))
    before = await _plugin_tables(package_sessions)
    if change is None:
        report = await _rebuild(package_sessions, proofs, lines)
        assert report.replayed is not None and report.replayed.outputs == {"exercise_sessions": 1}
    else:
        # An owner that is anything but H2's inert row is refused before any output.
        with pytest.raises(RebuildError) as caught:
            await _rebuild(package_sessions, proofs, lines)
        assert (caught.value.code, caught.value.table) == ("plugin_owner", "installed_plugins")
        assert await _ledger(package_sessions) == []
    # No install, activation, grant, job or capacity row appeared or changed in number.
    assert await _plugin_tables(package_sessions) == before
    async with package_sessions() as session:
        owner = await session.get(InstalledPlugin, OWNER)
        assert {key: getattr(owner, key) for key in INERT} == INERT | (change or {})


async def _legacy_output(sessions):
    """An output bound to a legacy mapping of a raw record, whose record was then corrected:
    the mapping points at the retained version, the projected row keeps its own labels."""
    await _seed_projection(sessions, dependent=False)
    await store(sessions, "steps", steps("fixture-legacy", 7, start=WHEN))
    async with sessions.begin() as session:
        raw = (await session.scalars(select(RawHealthData))).one()
        session.add(
            PluginLegacyArchive(
                id="fixture-legacy",
                plugin_id=OWNER,
                evidence_type="record",
                legacy_table="raw_health_data",
                legacy_pk=str(raw.id),
                channel="fixture",
                kind="activity",
                source_key="workout",
                content_hash=raw.payload_hash,
                canonical_record_id="legacy:fixture",
                verified_count=1,
                verified_sha256="b" * 64,
            )
        )
        ledger = (await session.scalars(select(PluginProjectionOutput))).one()
        ledger.record_id = "legacy:fixture"
        ledger.source_record_id = "retained-fixture-label"
        target = (await session.scalars(select(ExerciseSession))).one()
        target.source_record_id = ledger.source_record_id
        target.source_timezone = "Europe/Brussels"
        target.device = "Synthetic legacy device"
    await store(sessions, "steps", steps("fixture-legacy", 13, start=WHEN))
    return raw.id


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
async def test_legacy_mapping_requires_resolvable_raw_evidence(package_sessions, derived):
    raw_id = await _legacy_output(package_sessions)
    source = await _rows(package_sessions, ExerciseSession)
    archive, proofs, lines = await _package(package_sessions, derived=derived)
    [recipe] = jsonl(archive, PLUGIN_INPUTS)
    assert recipe["record_id"] == "legacy:fixture"
    await _candidate(package_sessions, archive, derived=derived)
    report = await _rebuild(package_sessions, proofs, lines)
    assert report.replayed is not None and report.replayed.outputs == {"exercise_sessions": 1}
    assert await _rows(package_sessions, ExerciseSession) == source
    [ledger] = await _ledger(package_sessions)
    assert (ledger["record_id"], ledger["source_record_id"]) == (
        "legacy:fixture",
        "retained-fixture-label",
    )

    # The same candidate again, now also holding a mapping no registered relation resolves:
    # refused before any write, naming neither the relation nor a key.
    archive, proofs, lines = await _package(package_sessions, derived=derived)
    await _candidate(package_sessions, archive, derived=derived)
    async with package_sessions.begin() as session:
        session.add(
            PluginLegacyArchive(
                id="fixture-unresolved",
                plugin_id=OWNER,
                evidence_type="record",
                legacy_table="unregistered_fixture",
                legacy_pk=str(raw_id),
                channel="fixture",
                kind="activity",
                source_key="elsewhere",
                content_hash="c" * 64,
                canonical_record_id="legacy:unresolved",
                verified_count=1,
                verified_sha256="b" * 64,
            )
        )
    with pytest.raises(RebuildError) as caught:
        await _rebuild(package_sessions, proofs, lines)
    assert (caught.value.code, caught.value.table) == (
        "plugin_legacy_evidence",
        "plugin_legacy_archives",
    )
    for private in ("unregistered_fixture", str(raw_id), "fixture-unresolved", "legacy:"):
        assert private not in str(caught.value)
    assert await _ledger(package_sessions) == []


async def _mapped_raw(session, raw, digest):
    session.add(raw)
    session.add(InstalledPlugin(id=OWNER, registry_identity=OWNER))
    await session.flush()
    session.add(
        PluginLegacyArchive(
            id="fixture-evidence",
            plugin_id=OWNER,
            evidence_type="record",
            legacy_table="raw_health_data",
            legacy_pk=str(raw.id),
            channel="fixture",
            kind=raw.data_type,
            source_key=raw.google_data_point_id,
            content_hash=digest,
            canonical_record_id="legacy:fixture-evidence",
            verified_count=1,
            verified_sha256="b" * 64,
        )
    )


async def _assert_export_refused(sessions, options, reason):
    sink = io.BytesIO()
    async with sessions() as session:
        with pytest.raises(RebuildContractError, match=reason):
            await export.plan_export(session, options, CHECKS)
    async with sessions() as session:
        with pytest.raises(RebuildContractError, match=reason):
            await export.export_snapshot(session, sink, options, CHECKS)
    if sink.getvalue():
        with ZipFile(sink) as archive:
            assert "MANIFEST.json" not in archive.namelist()


@pytest.mark.parametrize("retained_matches", [False, True], ids=["omitted-match", "retained-match"])
async def test_legacy_mapping_hashes_the_included_version(package_sessions, retained_matches):
    mapped = steps("fixture-history", 7, start=WHEN)
    current = steps("fixture-history", 13, start=WHEN)
    digest = payload_hash(mapped)
    raw = RawHealthData(
        google_data_point_id=mapped["name"],
        data_type="steps",
        raw_json=current,
        payload_hash=payload_hash(current),
        first_seen_at=WHEN,
        last_seen_at=WHEN,
    )
    omitted, retained = (current, mapped) if retained_matches else (mapped, current)
    async with package_sessions.begin() as session:
        await _mapped_raw(session, raw, digest)
        for version, data_type, body in [(1, FIT_FILE.name, omitted), (2, "steps", retained)]:
            session.add(
                RawHealthDataVersion(
                    id=version,
                    raw_id=raw.id,
                    version=version,
                    data_type=data_type,
                    google_data_point_id=raw.google_data_point_id,
                    raw_json=body,
                    payload_hash=digest,
                    last_seen_at=WHEN,
                    source="fixture",
                )
            )
    options = export.ExportOptions(omit_gps_files_and_tracks=True)
    if not retained_matches:
        await _assert_export_refused(package_sessions, options, "plugin_legacy_evidence")
        return
    async with package_sessions() as session:
        await export.plan_export(session, options, CHECKS)
    with await archive_at(package_sessions, options, CHECKS) as archive:
        [version] = table_rows(archive, "raw_health_data_versions")
        assert version["version"] == 2
        assert payload_hash(version["raw_json"]) == digest


async def _mapped_current(sessions, body, digest):
    raw = RawHealthData(
        google_data_point_id="fixture-stored-text",
        data_type="steps",
        raw_json=body,
        payload_hash=digest,
        first_seen_at=WHEN,
        last_seen_at=WHEN,
    )
    async with sessions.begin() as session:
        await _mapped_raw(session, raw, digest)


DEEP = '{"nested":' + "[" * 10_000 + "7" + "]" * 10_000 + "}"


async def test_legacy_mapping_refuses_a_body_past_the_reader_limit(package_sessions):
    """A stored body nested deeper than the digest reader goes is no proof of the mapped bytes.

    Both engines store it: PostgreSQL takes the text as jsonb (it nests far deeper than this),
    the test engine keeps the text. Read back through the dialect's retained-text path, the
    reader stops at its limit, and the mapping, which names another body's digest, must stop
    plan and export."""
    stored = literal(DEEP, Text)
    if BACKEND == "postgres":
        stored = cast(stored, RawHealthData.__table__.c.raw_json.type)
    await _mapped_current(package_sessions, stored, payload_hash({"nested": 13}))
    async with package_sessions() as session:
        text_read = await session.scalar(
            select(database(session).retained_text(RawHealthData.raw_json))
        )
    assert stored_body(text_read) is READER_LIMIT
    await _assert_export_refused(package_sessions, export.ExportOptions(), "plugin_legacy_evidence")


async def test_legacy_mapping_refuses_historical_text(package_sessions):
    """Text a writer from before jsonb stored (U+0000 in a string) hashes to the mapped digest
    only under the permissive historical reading, which proves nothing exact. Only the test
    engine can hold this text; PostgreSQL's jsonb refuses it at insert."""
    stored = literal(r'{"nested": "\u0000"}', Text)
    await _mapped_current(package_sessions, stored, payload_hash({"nested": "\x00"}))
    await _assert_export_refused(package_sessions, export.ExportOptions(), "plugin_legacy_evidence")


@pytest.mark.parametrize("mapped", [13, 7], ids=["shallow-mismatch", "direct-match"])
async def test_legacy_mapping_checks_ordinary_body_digest(package_sessions, mapped):
    digest = payload_hash({"nested": mapped})
    await _mapped_current(package_sessions, {"nested": 7}, digest)
    options = export.ExportOptions()
    if mapped != 7:
        await _assert_export_refused(package_sessions, options, "plugin_legacy_evidence")
        return
    async with package_sessions() as session:
        await export.plan_export(session, options, CHECKS)
    with await archive_at(package_sessions, options, CHECKS) as archive:
        [retained] = table_rows(archive, "raw_health_data")
        assert payload_hash(retained["raw_json"]) == digest


# --- Sample rows ------------------------------------------------------------------------------

ZONE = ZoneInfo("Europe/Brussels")
# Mid-afternoon in Brussels: the day's steps are partial, its heart samples stop here.
CLOCK = datetime(2026, 9, 10, 13, 37, 21, 918273, tzinfo=UTC)


def _one_day(monkeypatch):
    def one_day(day, zone, now):
        return generate(day, zone, now, days=1)

    monkeypatch.setattr(demo_archive, "generate", one_day)


async def _sample(sessions, monkeypatch):
    _one_day(monkeypatch)
    async with sessions.begin() as session:
        return await demo_archive.load_sample(session, ZONE, CLOCK)


async def _sample_rows(sessions):
    rows = {}
    async with sessions() as session:
        for model in demo_archive.TABLES:
            table = model.__table__
            result = await session.execute(select(table).order_by(table.c.google_data_point_id))
            rows[table.name] = [dict(row) for row in result.mappings()]
    return rows


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
async def test_sample_recipe_reproduces_partial_day(package_sessions, monkeypatch, derived):
    added = await _sample(package_sessions, monkeypatch)
    source = await _sample_rows(package_sessions)
    [full] = generate(CLOCK.date(), ZONE, CLOCK + timedelta(days=1), days=1).rows[Steps]
    [partial] = source["steps"]
    assert partial["count"] < full["count"]  # the day was still running at the clock
    archive, proofs, lines = await _package(package_sessions, derived=derived)
    recipes = jsonl(archive, SAMPLE_RECIPE)
    assert len(recipes) == sum(added.values())
    assert {recipe["as_of"] for recipe in recipes} == {CLOCK.isoformat(timespec="microseconds")}
    await _candidate(package_sessions, archive, derived=derived)
    assert not any((await _sample_rows(package_sessions)).values())
    monkeypatch.setattr(package_replay, "BATCH", 7)  # batches that split tables and days
    report = await _rebuild(package_sessions, proofs, lines)
    assert report.replayed is not None
    assert dict(report.replayed.samples) == {name: n for name, n in added.items() if n}
    # Exact rows: identity, load clock and every value, regenerated rather than copied (the
    # row's update time is the write's own, as for every rebuilt row).
    rebuilt = await _sample_rows(package_sessions)
    for table, rows in source.items():
        assert len(rebuilt[table]) == len(rows), table
        for before, after in zip(rows, rebuilt[table], strict=True):
            assert {k for k in before if before[k] != after[k]} <= {"updated_at"}, table


def _rewritten(lines, member, change):
    """``lines`` with one member's lines passed through ``change`` (a rewritten package: the
    replay's own refusals, before part I's comparison would also refuse it)."""

    def rewritten(name):
        found = lines(name)
        return (change(dict(line)) for line in found) if name == member else found

    return rewritten


def _first(change):
    seen = []

    def once(line):
        if seen:
            return line
        seen.append(1)
        return change(line)

    return once


@pytest.mark.parametrize(
    ("change", "code", "table"),
    [
        (lambda line: line | {"generator": "demo/2"}, "sample_recipe", "steps"),
        (lambda line: line | {"table": "scalar_metrics"}, "sample_recipe", None),
        (lambda line: line | {"last_day": "2026-09-11"}, "sample_recipe", "steps"),
        (lambda line: line | {"timezone": "Fixture/Nowhere"}, "sample_recipe", "steps"),
        (lambda line: line | {"spare": 1}, "sample_recipe", "steps"),
        (lambda line: line | {"row_id": str(UUID(int=7))}, "sample_key", "steps"),
        (lambda line: line | {"as_of": "2026-09-10T13:37:21"}, "sample_recipe", "steps"),
    ],
    ids=["generator", "table", "day-range", "zone", "field", "identity", "naive-clock"],
)
async def test_unrecognized_sample_recipe_is_refused(
    package_sessions, monkeypatch, change, code, table
):
    await _sample(package_sessions, monkeypatch)
    archive, proofs, lines = await _package(package_sessions, derived=True)
    await _candidate(package_sessions, archive, derived=True)

    def steps_first(line):
        return change(line) if line["table"] == "steps" else line

    with pytest.raises(RebuildError) as caught:
        await _rebuild(
            package_sessions,
            proofs,
            lines,
            replay_from(_rewritten(lines, SAMPLE_RECIPE, steps_first)),
        )
    assert (caught.value.code, caught.value.table) == (code, table)


async def test_a_key_the_generator_does_not_make_is_refused(package_sessions, monkeypatch):
    await _sample(package_sessions, monkeypatch)
    archive, proofs, lines = await _package(package_sessions, derived=True)
    await _candidate(package_sessions, archive, derived=True)
    absent = "demo:steps:1999-01-01"

    def elsewhere(line):
        if line["table"] != "steps":
            return line
        identity = demo_archive.sample_identity(absent, datetime.fromisoformat(line["as_of"]))
        return line | {
            "key": line["key"] | {"google_data_point_id": absent},
            "row_id": str(identity),
        }

    with pytest.raises(RebuildError) as caught:
        await _rebuild(
            package_sessions,
            proofs,
            lines,
            replay_from(_rewritten(lines, SAMPLE_RECIPE, elsewhere)),
        )
    assert (caught.value.code, caught.value.table) == ("sample_key", "steps")


async def test_a_present_sample_key_is_a_conflict(package_sessions, monkeypatch):
    await _sample(package_sessions, monkeypatch)
    archive, proofs, lines = await _package(package_sessions, derived=False)
    await _candidate(package_sessions, archive, derived=False)
    [line] = [line for line in lines(SAMPLE_RECIPE) if line["table"] == "steps"]
    clock = datetime.fromisoformat(line["as_of"])
    [row] = generate(CLOCK.date(), ZONE, clock, days=1).rows[Steps]
    async with package_sessions.begin() as session:
        session.add(Steps(**demo_archive.sample_row(row, clock)))
    with pytest.raises(RebuildError) as caught:
        await _rebuild(package_sessions, proofs, lines)
    assert (caught.value.code, caught.value.table) == ("replay_conflict", "steps")


# --- Plugin input refusals --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "code", "table"),
    [
        (
            lambda line: line | {"kind": "fixture_kind"},
            "plugin_recipe",
            "plugin_projection_outputs",
        ),
        (lambda line: line | {"spare": 1}, "plugin_recipe", "plugin_projection_outputs"),
        (lambda line: line | {"values": []}, "plugin_recipe", "plugin_projection_outputs"),
        (
            lambda line: line | {"record_id": "legacy:x"},
            "plugin_recipe",
            "plugin_projection_outputs",
        ),
        (
            lambda line: line | {"provider": "PLUGIN:other"},
            "plugin_binding",
            "plugin_projection_outputs",
        ),
        (
            lambda line: line | {"normalized_key": "plugin:fixture.projection:other"},
            "plugin_binding",
            "plugin_projection_outputs",
        ),
        (lambda line: line | {"plugin_id": "fixture.absent"}, "plugin_owner", "installed_plugins"),
        (
            lambda line: line | {"plugin_id": "Fixture"},
            "plugin_recipe",
            "plugin_projection_outputs",
        ),
        (lambda line: line | {"record_id": str(UUID(int=5))}, "plugin_receipt", "plugin_records"),
        (lambda line: line | {"content_hash": "d" * 64}, "plugin_receipt", "plugin_records"),
        (lambda line: line | {"source_key": "elsewhere"}, "plugin_receipt", "plugin_records"),
        (
            lambda line: line | {"values": line["values"] | {"exercise_type": 7}},
            "plugin_projection",
            "exercise_sessions",
        ),
        (
            lambda line: line | {"values": line["values"] | {"start_time": "2026-09-10T12:00:00"}},
            "plugin_projection",
            "exercise_sessions",
        ),
    ],
    ids=[
        "kind",
        "field",
        "values",
        "legacy-without-labels",
        "provider",
        "normalized-key",
        "owner",
        "owner-id",
        "receipt",
        "content",
        "identity",
        "value-type",
        "naive-time",
    ],
)
async def test_unrecognized_plugin_input_is_refused(package_sessions, change, code, table):
    await _seed_projection(package_sessions, dependent=False)
    archive, proofs, lines = await _package(package_sessions, derived=True)
    await _candidate(package_sessions, archive, derived=True)
    with pytest.raises(RebuildError) as caught:
        await _rebuild(
            package_sessions,
            proofs,
            lines,
            replay_from(_rewritten(lines, PLUGIN_INPUTS, change)),
        )
    assert (caught.value.code, caught.value.table) == (code, table)
    assert await _ledger(package_sessions) == []


# --- Part I binds every replayed output to the package's proofs -------------------------------


def _drop_first(lines):
    def dropped(name):
        found = lines(name)
        if name == PLUGIN_INPUTS:
            next(found, None)
        return found

    return dropped


def _added(lines):
    def added(name):
        found = list(lines(name))
        if name == PLUGIN_INPUTS:
            extra = dict(found[0])
            extra.update(key="planted", normalized_key="plugin:fixture.projection:planted")
            found.append(extra)
        return iter(found)

    return added


def _wrong(line):
    return line | {"values": line["values"] | {"duration_seconds": 3601}}


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
@pytest.mark.parametrize("plant", ["missing", "extra", "wrong", "today's winner"])
async def test_a_missing_extra_or_wrong_output_is_refused(package_sessions, derived, plant):
    stale, newer, _old_run, _new_run = await seed_history(package_sessions)
    archive, proofs, lines = await _package(package_sessions, derived=derived)
    await _candidate(package_sessions, archive, derived=derived)
    async with package_sessions() as session:
        newer_hash = await session.scalar(
            select(PluginRecord.content_hash).where(PluginRecord.id == newer)
        )

    def todays_winner(line):
        # The stale output assigned to the version that wins today.
        if line["key"] != "workout":
            return line
        return line | {"record_id": newer, "content_hash": newer_hash}

    planted = {
        "missing": _drop_first(lines),
        "extra": _added(lines),
        "wrong": _rewritten(lines, PLUGIN_INPUTS, _first(_wrong)),
        "today's winner": _rewritten(lines, PLUGIN_INPUTS, todays_winner),
    }[plant]
    with pytest.raises(RebuildError) as caught:
        await _rebuild(package_sessions, proofs, lines, replay_from(planted))
    assert caught.value.code == "semantic_digest"
    assert caught.value.table in {"exercise_sessions", "plugin_projection_outputs"}
    assert stale != newer


# --- The exporter's typed recipe comparison ---------------------------------------------------


def _python_equality(monkeypatch):
    """The comparison before part J: Python's ``!=``, under which ``1 == True == 1.0``."""

    def legacy(_column, expected, stored):
        if isinstance(stored, datetime):
            stored = package_replay_inputs.as_utc(stored)
        return expected == stored

    monkeypatch.setattr(package_replay_inputs, "same_value", legacy)
    monkeypatch.setattr(package_replay_inputs, "same_json", lambda left, right: left == right)


async def test_typed_comparison_keeps_the_demo_hrv_row(package_sessions, monkeypatch):
    await _sample(package_sessions, monkeypatch)
    async with package_sessions.begin() as session:
        # A stored sample whose metrics hold 1 where the generator now gives true.
        await session.execute(update(HeartRateVariability).values(metrics={"sample": 1}))
    with monkeypatch.context() as before:
        _python_equality(before)
        archive, _proofs, _lines = await _package(package_sessions, derived=False)
        # Python equality took 1 for true: the row was dropped and could not be replayed.
        assert table_rows(archive, "heart_rate_variability") == []
    archive, proofs, lines = await _package(package_sessions, derived=False)
    [kept] = table_rows(archive, "heart_rate_variability")
    assert kept["metrics"] == {"sample": 1}
    recipes = [line["row_id"] for line in jsonl(archive, SAMPLE_RECIPE)]
    assert kept["id"] not in recipes and len(recipes) == len(set(recipes))
    limitations = json.loads(archive.read("MANIFEST.json"))["replay_limitations"]
    assert [(item["table"], item["rows"], item["reason"]) for item in limitations] == [
        ("heart_rate_variability", 1, "sample_roundtrip")
    ]
    # The slim package restores it: H2 keeps the row, the replay regenerates the others.
    await _candidate(package_sessions, archive, derived=False)
    report = await _rebuild(package_sessions, proofs, lines)
    assert "heart_rate_variability" not in report.replayed.samples
    async with package_sessions() as session:
        assert await session.scalar(select(HeartRateVariability.metrics)) == {"sample": 1}


async def test_typed_comparison_keeps_a_plugin_extra_row(package_sessions, monkeypatch):
    receipt, _ = await _seed_projection(package_sessions, dependent=False)
    convert = package_replay_inputs.projected_fields

    def as_true(output, record):
        # The stored extra holds 1; this conversion gives true.
        fields, extra = convert(output, record)
        return fields, extra | {"activity_summary": {"synthetic_summary": True}}

    async with package_sessions.begin() as session:
        ledger = (await session.scalars(select(PluginProjectionOutput))).one()
        ledger.extra_fields = {"activity_summary": {"synthetic_summary": 1}}
    monkeypatch.setattr(package_replay_inputs, "projected_fields", as_true)
    with monkeypatch.context() as before:
        _python_equality(before)
        archive, _proofs, _lines = await _package(package_sessions, derived=False)
        assert table_rows(archive, "exercise_sessions") == []
        assert len(jsonl(archive, PLUGIN_INPUTS)) == 1
    archive, _proofs, _lines = await _package(package_sessions, derived=False)
    assert jsonl(archive, PLUGIN_INPUTS) == []
    [row] = table_rows(archive, "exercise_sessions")
    [output] = table_rows(archive, "plugin_projection_outputs")
    assert output["row_id"] == row["id"] and output["record_id"] == receipt
    assert output["extra_fields"] == {"activity_summary": {"synthetic_summary": 1}}


@pytest.mark.parametrize(
    ("column", "expected", "stored", "same"),
    [
        (Steps.__table__.c.count, 1, Decimal("1.000"), True),
        (Steps.__table__.c.count, 1.0, Decimal("1"), True),
        (Steps.__table__.c.count, True, Decimal("1"), False),
        (Steps.__table__.c.count, Decimal("1.5"), 1.5, True),
        (Steps.__table__.c.count, "1", Decimal("1"), False),
        (HeartRateVariability.__table__.c.metrics, {"a": True}, {"a": 1}, False),
        (HeartRateVariability.__table__.c.metrics, {"a": 1.0}, {"a": 1}, True),
        (HeartRateVariability.__table__.c.metrics, {"a": [1, 2]}, {"a": [2, 1]}, False),
        (HeartRateVariability.__table__.c.metrics, None, {}, False),
        (Steps.__table__.c.device, "x", "x", True),
        (Steps.__table__.c.device, None, None, True),
        (Steps.__table__.c.start_time, WHEN, WHEN.replace(tzinfo=None), True),
        (Steps.__table__.c.start_time, WHEN, WHEN + timedelta(microseconds=1), False),
        (Steps.__table__.c.is_quarantined, True, 1, False),
    ],
)
def test_typed_value_comparison(column, expected, stored, same):
    assert package_replay_inputs.same_value(column.type, expected, stored) is same


async def _fixtures_for_identity(sessions, monkeypatch):
    await _sample(sessions, monkeypatch)
    await seed_history(sessions)


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
async def test_ordinary_exports_stay_byte_identical(package_sessions, monkeypatch, derived):
    """Demo and plugin fixtures with no type-only difference: every member the typed
    comparison writes is the one Python equality wrote."""
    await _fixtures_for_identity(package_sessions, monkeypatch)

    def members(archive):
        manifest = json.loads(archive.read("MANIFEST.json"))
        return manifest["members"], manifest["tables"], manifest.get("replay_limitations")

    typed, _proofs, _lines = await _package(package_sessions, derived=derived)
    with monkeypatch.context() as before:
        _python_equality(before)
        legacy, _proofs, _lines = await _package(package_sessions, derived=derived)
    assert members(typed) == members(legacy)
    assert jsonl(typed, SAMPLE_RECIPE) and jsonl(typed, PLUGIN_INPUTS)


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
async def test_an_unreplayable_plugin_row_still_refuses_at_restore(
    package_sessions, monkeypatch, derived
):
    """For part K and the owner: a recorded output the exporter could not replay is a limitation
    in the manifest, and the restore refuses it in both modes (nothing derived is copied)."""
    await _seed_projection(package_sessions, dependent=False)
    convert = package_replay_inputs.projected_fields

    def wrong_value(output, record):
        fields, extra = convert(output, record)
        return fields | {"duration_seconds": Decimal(1)}, extra

    with monkeypatch.context() as exporter:
        exporter.setattr(package_replay_inputs, "projected_fields", wrong_value)
        archive, proofs, lines = await _package(package_sessions, derived=derived)
    assert jsonl(archive, PLUGIN_INPUTS) == []
    await _candidate(package_sessions, archive, derived=derived)
    with pytest.raises(RebuildError) as caught:
        await _rebuild(package_sessions, proofs, lines)
    expected = ("semantic_digest", "exercise_sessions")
    if not derived:
        # The measurement is restored, its derived ledger row is not.
        expected = ("unbound_measurement", "exercise_sessions")
    assert (caught.value.code, caught.value.table) == expected


# --- Exact stored JSON numbers (round 1, J-1) -------------------------------------------------

_EXACT = ("9007199254740993.0", "0.1234567890123456789")


async def _store_json(sessions, table, column, document, where):
    """Write ``document`` as SQL JSON text: a Python float would lose the token first."""
    async with sessions.begin() as session:
        cast = ":value"
        if session.get_bind().dialect.name == "postgresql":
            kind = await session.scalar(
                text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_name = :table AND column_name = :column"
                ),
                {"table": table, "column": column},
            )
            cast = f"CAST(:value AS {kind})"
        await session.execute(
            text(f"UPDATE {table} SET {column} = {cast} WHERE {where}"), {"value": document}
        )


def _exact_rows(archive, table):
    return [
        json.loads(line, parse_float=Decimal)
        for name in members(archive, table)
        if name.endswith(".jsonl")
        for line in archive.read(name).splitlines()
    ]


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
@pytest.mark.parametrize("token", _EXACT)
@pytest.mark.parametrize("where", ["attributes", "extra_fields"])
async def test_a_stored_json_number_past_double_precision_is_kept(
    package_sessions, derived, token, where
):
    await seed_history(package_sessions)
    if where == "attributes":
        await _store_json(
            package_sessions,
            "scalar_metrics",
            "attributes",
            '{"tag": "a", "flag": true, "event": ' + token + "}",
            "google_data_point_id = 'plugin:fixture.projection:level'",
        )
        table, kind = "scalar_metrics", "scalar_metrics"
    else:
        await _store_json(
            package_sessions,
            "plugin_projection_outputs",
            "extra_fields",
            '{"activity_summary": {"synthetic_summary": 17, "distance": ' + token + "}}",
            "normalized_key = 'plugin:fixture.projection:workout'",
        )
        table, kind = "plugin_projection_outputs", "exercise_sessions"
    archive, _proofs, _lines = await _package(package_sessions, derived=derived)
    recipes = jsonl(archive, PLUGIN_INPUTS)
    assert len(recipes) == 3
    assert {recipe["kind"] for recipe in recipes if recipe["key"] in {"level", "workout"}} == (
        {"exercise_sessions"} if where == "attributes" else {"scalar_metrics"}
    )
    limitations = json.loads(archive.read("MANIFEST.json"))["replay_limitations"]
    assert {(item["table"], item["rows"], item["reason"]) for item in limitations} == {
        (kind, 1, "plugin_projection_roundtrip"),
        ("plugin_projection_outputs", 1, "plugin_projection_roundtrip"),
    }
    if derived:
        return
    # The slim package keeps the measurement and its ledger row, with the exact token.
    found = _exact_rows(archive, table)
    if where == "attributes":
        [row] = [row for row in found if row["google_data_point_id"].endswith(":level")]
        assert row["attributes"]["event"] == Decimal(token)
        assert [
            r
            for r in _exact_rows(archive, "plugin_projection_outputs")
            if r["normalized_key"].endswith(":level")
        ]
    else:
        [row] = [row for row in found if row["normalized_key"].endswith(":workout")]
        assert row["extra_fields"]["activity_summary"]["distance"] == Decimal(token)
        assert [
            r
            for r in _exact_rows(archive, "exercise_sessions")
            if r["google_data_point_id"].endswith(":workout")
        ]


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
@pytest.mark.parametrize(
    ("kind", "position"),
    [
        ("exercise_sessions", True),
        ("scalar_metrics", True),
        ("heart_rate_variability", True),
        ("scalar_metrics", False),
    ],
    ids=["ledger-summary", "scalar-attributes", "hrv-metrics", "position-free"],
)
async def test_location_omission_checks_retained_plugin_json(
    package_sessions, derived, kind, position
):
    await seed_history(package_sessions)
    table, column, identity, output = {
        "exercise_sessions": (
            "plugin_projection_outputs",
            "extra_fields",
            "normalized_key",
            "workout",
        ),
        "scalar_metrics": ("scalar_metrics", "attributes", "google_data_point_id", "level"),
        "heart_rate_variability": (
            "heart_rate_variability",
            "metrics",
            "google_data_point_id",
            "hrv",
        ),
    }[kind]
    document = '{"distance": ' + _EXACT[1]
    if position:
        document += ', "latitude": 0.0123, "longitude": 0.0456'
    document += "}"
    if column == "extra_fields":
        document = '{"activity_summary": ' + document + "}"
    normalized_key = f"plugin:{OWNER}:{output}"
    await _store_json(package_sessions, table, column, document, f"{identity} = '{normalized_key}'")
    for omit in (False, True):
        options = export.ExportOptions(derived=derived, omit_gps_files_and_tracks=omit)
        if omit and position:
            await _assert_export_refused(package_sessions, options, "plugin_retained_location")
            continue
        with await archive_at(package_sessions, options, CHECKS) as archive:
            assert all(recipe["key"] != output for recipe in jsonl(archive, PLUGIN_INPUTS))
            [retained] = [
                row for row in _exact_rows(archive, table) if row[identity] == normalized_key
            ]
            assert retained[column] == json.loads(document, parse_float=Decimal)


# --- A plugin input line wider than the generic proof line limit (round 1, J-2) ---------------


async def _wide_outputs(sessions):
    """The reviewer's two exercises through the live writer, within API 1: a 65 KB one and one
    whose line, with a long source and output key, passes 1 MiB."""
    receipt, _provider = await _seed_projection(sessions, dependent=False)
    minute = {"start_time": WHEN, "end_time": WHEN + timedelta(minutes=1)}
    await _project(
        sessions,
        receipt,
        "workout",
        "exercise_sessions",
        minute | {"activity_summary": {"observations": ["a" * 8192] * 7 + ["b" * 7270]}},
    )
    wide = str(UUID(int=0x501))
    await _record(sessions, wide, "k" * 510, {"synthetic": "wide"}, WHEN)
    await _project(
        sessions,
        wide,
        "x" * 480,
        "exercise_sessions",
        minute | {"activity_summary": {"observations": ["c" * 8192] * 127 + ["d" * 6960]}},
    )


def _shifted(data, first, size=64 * 1024):
    yield data[:first]
    for start in range(first, len(data), size):
        yield data[start : start + size]


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
async def test_a_wide_plugin_input_is_read_wherever_its_line_falls(
    package_sessions, tmp_path, derived
):
    import io
    from zipfile import ZipFile

    from scripts import verify_package as wire

    await _wide_outputs(package_sessions)
    sink = io.BytesIO()
    async with package_sessions() as session:
        await export.export_snapshot(session, sink, export.ExportOptions(derived=derived), CHECKS)
    data = sink.getvalue()
    expected = [
        json.loads(line) for line in ZipFile(io.BytesIO(data)).read(PLUGIN_INPUTS).splitlines()
    ]
    assert sorted(len(json.dumps(line)) > 1024**2 for line in expected) == [False, True]
    member = ZipFile(io.BytesIO(data)).read(PLUGIN_INPUTS)

    # The verifier's own inflate blocks of the member, then the same bytes cut at other offsets.
    archive = wire.Archive(io.BytesIO(data), len(data))
    cuts = [list(archive.blocks(PLUGIN_INPUTS))]
    cuts += [list(_shifted(member, first)) for first in range(0, 64 * 1024, 4093)]
    generic_refused = 0
    for blocks in cuts:
        assert list(package_rebuild.plugin_input_lines(blocks, tmp_path)) == expected
        try:
            assert list(jsonl_objects(blocks)) == expected
        except RebuildError as error:
            assert error.code == "member_line"
            generic_refused += 1
    # The generic proof reader alone refuses some placements of the same line.
    assert generic_refused
    assert not list(tmp_path.iterdir())  # spooled lines are private and removed

    # Replay of the wide line through the bounded reader, counted and replayed alike.
    def lines(name):
        if name == PLUGIN_INPUTS:
            return package_rebuild.plugin_input_lines(_shifted(member, 1), tmp_path)
        return jsonl_objects([ZipFile(io.BytesIO(data)).read(name)])

    proofs = proofs_from(lines, derived=derived, omit_location=False)
    archive_file = ZipFile(io.BytesIO(data))
    await _candidate(package_sessions, archive_file, derived=derived)
    report = await _rebuild(package_sessions, proofs, lines)
    assert report.replayed is not None and report.replayed.outputs == {"exercise_sessions": 2}


class _InflatedProofMembers:
    def __init__(self, archive, scratch):
        self.archive = archive
        self.scratch = scratch

    def parts(self, name):
        return (name,)

    def member(self, name):
        return closing(self.archive.blocks(name))


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
async def test_production_routes_wide_plugin_inputs_for_counting_and_replay(
    package_sessions, tmp_path, derived
):
    from scripts import verify_package as wire

    await _wide_outputs(package_sessions)
    sink = io.BytesIO()
    async with package_sessions() as session:
        await export.export_snapshot(session, sink, export.ExportOptions(derived=derived), CHECKS)
    archive = wire.Archive(sink, sink.tell())
    with pytest.raises(RebuildError) as caught:
        list(jsonl_objects(archive.blocks(PLUGIN_INPUTS)))
    assert caught.value.code == "member_line"

    lines = partial(package_rebuild._lines, _InflatedProofMembers(archive, tmp_path))
    proofs = proofs_from(lines, derived=derived, omit_location=False, scratch=tmp_path)
    assert proofs.replay_rows == 2
    with ZipFile(sink) as exported:
        await _candidate(package_sessions, exported, derived=derived)
    report = await _rebuild(package_sessions, proofs, lines)
    assert report.replayed is not None and report.replayed.outputs == {"exercise_sessions": 2}


# --- Ledger-only differences after a genuine replay (round 1, J-4) ----------------------------


async def _plant_extra_ledger(session):
    # A ledger row binding a Google steps row the replay never wrote: only the ledger differs.
    row = (await session.execute(select(Steps).where(Steps.provider != "DEMO"))).scalars().one()
    session.add(
        PluginProjectionOutput(
            kind="steps",
            normalized_key=row.google_data_point_id,
            row_id=row.id,
            plugin_id=OWNER,
            provider=row.provider,
            source_code=OWNER,
            output_key="planted",
            channel="fixture",
            raw_kind="activity",
            source_key="planted",
            record_id=str(UUID(int=101)),
            source_record_id=str(UUID(int=101)),
            extra_fields={},
        )
    )


_LEDGER_ONLY = {
    "source-code": lambda session: session.execute(
        update(PluginProjectionOutput)
        .where(PluginProjectionOutput.output_key == "workout")
        .values(source_code="another.owner")
    ),
    "summary": lambda session: session.execute(
        update(PluginProjectionOutput)
        .where(PluginProjectionOutput.output_key == "workout")
        .values(extra_fields={"activity_summary": {"synthetic_summary": 18}})
    ),
    "missing": lambda session: session.execute(
        delete(PluginProjectionOutput).where(PluginProjectionOutput.output_key == "hrv")
    ),
    "extra": _plant_extra_ledger,
}


@pytest.mark.parametrize("derived", [True, False], ids=["derived", "no-derived"])
@pytest.mark.parametrize("plant", sorted(_LEDGER_ONLY))
async def test_a_ledger_only_difference_is_refused(package_sessions, derived, plant):
    await seed_history(package_sessions)
    await store(package_sessions, "steps", steps("ledger-only", 9, start=WHEN))
    archive, proofs, lines = await _package(package_sessions, derived=derived)
    await _candidate(package_sessions, archive, derived=derived)
    genuine = replay_from(lines)

    async def planted(sessions):
        result = await genuine(sessions)
        async with sessions.begin() as session:
            await _LEDGER_ONLY[plant](session)
        return result

    with pytest.raises(RebuildError) as caught:
        await _rebuild(package_sessions, proofs, lines, planted)
    # Every measurement is right; the ledger's own comparison refuses.
    assert (caught.value.code, caught.value.table) == (
        "semantic_digest",
        "plugin_projection_outputs",
    )
