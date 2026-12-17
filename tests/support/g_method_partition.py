"""Unit G, row 11 step 16 on G: how a package partitions the cached daily methods.

One civil day holds four cached rows: historical canonical `source-daily/12`, historical
selected `source-daily/13:<key>` and current selected `source-daily/15:<key>` with the active
selection key, and the current canonical `source-daily/14` built from the archive. On G every
method other than the current canonical one is retained as evidence and declared as a
`derived_day_method` replay limitation, in both export modes; the canonical day carries its own
ready proof; and the declared limitation refuses a restore before any target is reserved. K3's
narrower selected-day comparison is a later branch and is not expected here.
"""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect, select, text
from test_package_export import CONFIGURED_DB, set_export_bind_password, table_rows
from test_package_options import WHEN, archive_at, jsonl

from app.cli.package_checks import daily_checks
from app.core.config import Settings
from app.models.derived import DerivedDay
from app.services.archive.package import export
from app.services.archive.package.admission import PreflightError, _comparison
from app.services.archive.package.rebuild_contract import REBUILD_KEYS
from app.services.dashboard_views.selected_build import selected_build_context
from app.services.interpretation import derived
from app.services.interpretation.canonical_daily import METHOD, SELECTED_METHOD
from app.services.interpretation.derived import derived_range, register_range
from support.migration_chain import HEAD

HISTORICAL_CANONICAL = "source-daily/12"
HISTORICAL_SELECTED = "source-daily/13"


async def _historical(session, day, monkeypatch, *, canonical=None, selected=None, context=None):
    with monkeypatch.context() as old:
        if canonical:
            old.setattr(derived, "METHOD", canonical)
        if selected:
            old.setattr(derived, "SELECTED_METHOD", selected)
        await register_range(session, day, day, "UTC", context=context)


async def seed_four_generations(sessions, monkeypatch, settings: Settings) -> dict[str, str]:
    """The four cached rows of one day; returns method -> role."""
    day = WHEN.date()
    context = selected_build_context(settings)
    key = context.selection_key
    methods = {
        HISTORICAL_CANONICAL: "historical canonical",
        f"{HISTORICAL_SELECTED}:{key}": "historical selected, matching key",
        f"{SELECTED_METHOD}:{key}": "current selected, active key",
        METHOD: "current canonical",
    }
    async with sessions.begin() as session:
        await _historical(session, day, monkeypatch, canonical=HISTORICAL_CANONICAL)
        await _historical(session, day, monkeypatch, selected=HISTORICAL_SELECTED, context=context)
        await register_range(session, day, day, "UTC", context=context)
        await register_range(session, day, day, "UTC")
        for method in list(methods)[:3]:
            row = await session.get(DerivedDay, (day, "UTC", method))
            assert row is not None, method
            row.built_revision = row.revision
            row.result = {"method_version": method.split(":", 1)[0], "streams": []}
    async with sessions.begin() as session:
        # The current canonical day, built for real from the (empty) archive.
        [built] = (await derived_range(session, day, day, "UTC"))["days"]
        assert built["state"] == "current", built
    async with sessions() as session:
        query = select(DerivedDay.method).where(DerivedDay.day == day)
        stored = set((await session.scalars(query)).all())
    assert stored == set(methods), stored
    return methods


async def prepare_export(sessions, monkeypatch, tmp_path) -> None:
    """What the package tests' fixtures do, without importing their autouse fixture into the
    shared daily validity modules: the scanner's bind password, the export settings and, on
    a schema created from metadata, the revision stamp."""
    set_export_bind_password(sessions, monkeypatch, CONFIGURED_DB)
    settings = Settings.model_construct(
        database_url=f"postgresql://fixture:{CONFIGURED_DB}@test/db",
        healthos_plugin_secrets_dir=tmp_path / "plugin-secrets",
    )
    monkeypatch.setattr(export, "get_settings", lambda: settings)
    async with sessions.begin() as session:
        connection = await session.connection()
        exists = await connection.run_sync(lambda conn: inspect(conn).has_table("alembic_version"))
        if not exists:
            await session.execute(text("CREATE TABLE alembic_version (version_num varchar(64))"))
            await session.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:head)"),
                {"head": HEAD},
            )


async def check_retained_method_partition(sessions, monkeypatch, tmp_path):
    settings = Settings(_env_file=None)
    checks = daily_checks(settings, timezone="Europe/Brussels")
    await prepare_export(sessions, monkeypatch, tmp_path)
    methods = await seed_four_generations(sessions, monkeypatch, settings)
    retained = {method for method in methods if method != METHOD}
    assert len(retained) == 3
    for derived_mode in (True, False):
        with await archive_at(sessions, export.ExportOptions(derived=derived_mode), checks) as zf:
            keys = [row for row in jsonl(zf, REBUILD_KEYS) if row["table"] == "derived_days"]
            readiness = {row["method"]: row["source_readiness"] for row in keys}
            assert readiness == {
                **dict.fromkeys(retained, "retained"),
                METHOD: "ready",
            }, (derived_mode, readiness)
            # The rows themselves: a full package carries every cached row; a slim one keeps
            # exactly the rows it cannot rebuild, the three retained generations.
            packaged = {row["method"] for row in table_rows(zf, "derived_days")}
            assert packaged == (set(methods) if derived_mode else retained), (
                derived_mode,
                packaged,
            )
            manifest = json.loads(zf.read("MANIFEST.json"))
            limitations = {item["reason"]: item["rows"] for item in manifest["replay_limitations"]}
            assert limitations == {"derived_day_method": 3}, (derived_mode, limitations)
            # Refused before any target is reserved: the declared limitation alone suffices.
            verified = SimpleNamespace(
                comparison_version="healthos-derived/2",
                derived=derived_mode,
                omit_gps_files_and_tracks=False,
            )
            with pytest.raises(PreflightError) as refused:
                _comparison(manifest, verified)
            assert refused.value.code == "replay_unsupported"
            # Control: the same manifest without the declared limitation is admitted, so the
            # refusal above is the limitation's.
            _comparison(manifest | {"replay_limitations": []}, verified)
