"""Unit G, part Pz on PostgreSQL: export, verify, load, rebuild and export again, byte for byte.

The fixed archive of tests/support/g_zip_roundtrip.py, written by the application's own Apple
writers, is exported twice, verified with its trusted manifest digest, loaded by the real H1/H2
composition into a private candidate, rebuilt there by the real rebuild under its private role,
and exported again from that candidate through the same exporter with the same options. Both
modes must give the same ZIP bytes; the parent's genuine /1 package of the same archive keeps its
integrity and is refused before any target. Invented values only.
"""

import asyncio
import io
import json
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from support import g_zip_roundtrip as rt
from support.pg_backend import SESSION_TIME_ZONE
from test_pg_package_load import installation as installation
from test_pg_package_load import scratch as scratch
from test_pg_package_target import template_pair as template_pair

from app.cli import package_load, package_preflight, package_rebuild
from app.db.engine import ASYNCPG_SERVER_SETTINGS
from app.services.archive.package.admission import PreflightError
from scripts import verify_package as verifier

# Makes candidates under a package reservation, like test_pg_package_rebuild.py.
pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(300),
    pytest.mark.server_wide("candidates"),
]
OPTIONS = package_rebuild.RebuildOptions(device="Garmin")
MODES = pytest.mark.parametrize("derived", [True, False], ids=["full", "slim"])


def _pin(package):
    with ZipFile(io.BytesIO(package)) as archive:
        return rt.sha256(archive.read("MANIFEST.json"))


def _verified(path):
    package = path.read_bytes()
    result = verifier.verify_package(path, _pin(package))
    assert result.manifest_sha256 == _pin(package)
    assert result.comparison_version == "healthos-derived/2"
    with ZipFile(io.BytesIO(package)) as archive:
        return json.loads(archive.read("MANIFEST.json"))


async def _export_candidate(loaded, *, derived):
    """The same exporter and options, reading the restored candidate as its owner."""
    # The endpoint the reservation pinned (scripts/package_candidate._pinned), for asyncpg.
    pinned = dict(loaded.candidate.url.query)
    url = loaded.candidate.url.set(
        drivername="postgresql+asyncpg",
        host=pinned.get("hostaddr") or pinned["host"],
        port=int(pinned["port"]),
        query={},
    )
    engine = create_async_engine(
        url.render_as_string(hide_password=False),
        connect_args={
            "server_settings": {"TimeZone": SESSION_TIME_ZONE, **ASYNCPG_SERVER_SETTINGS}
        },
        poolclass=NullPool,
    )
    try:
        return await rt.export_bytes(
            async_sessionmaker(engine, expire_on_commit=False), derived=derived
        )
    finally:
        await engine.dispose()


def _restore_and_export(path, installation, scratch, pin, *, derived, frozen=True):
    with package_load.loaded_candidate(
        path, installation, scratch, expected_manifest_sha256=pin
    ) as loaded:
        if frozen:
            with rt.frozen_creation():
                report = package_rebuild.rebuild_candidate(loaded, OPTIONS)
        else:
            report = package_rebuild.rebuild_candidate(loaded, OPTIONS)
        again = asyncio.run(_export_candidate(loaded, derived=derived))
    return report, again


@MODES
async def test_pg_daily_zip_roundtrip_exact(
    pg_sessions, installation, scratch, tmp_path, monkeypatch, derived
):
    rt.fixed_snapshot(monkeypatch)
    await rt.seed(pg_sessions)
    first = await rt.export_bytes(pg_sessions, derived=derived)
    rt.assert_same_bytes(first, await rt.export_bytes(pg_sessions, derived=derived))
    before_index = rt.before_weight_index(first)
    assert rt.sha256(before_index) == rt.CURRENT_V2_ZIP["postgres", derived]
    assert (
        rt.sha256(rt.with_manifest(rt.before_0064(before_index), rt.read_context_v1))
        == (rt.PARENT_V1_ZIP["postgres", derived])
    )
    rt.check_fixture(first, derived=derived)
    path = tmp_path / "source.zip"
    path.write_bytes(first)
    manifest = _verified(path)
    assert manifest["read_context"]["methods"]["daily"] == "dashboard_selected_days/2"
    assert "replay_limitations" not in manifest
    report, again = await asyncio.to_thread(
        _restore_and_export, path, installation, scratch, _pin(first), derived=derived
    )
    # Values rebuilt in a full package, retained in a slim one; one day, one witness each.
    assert report.tables["resting_heart_rate"].keys == 1 and report.tables["steps"].keys == 1
    rt.assert_same_bytes(first, again)
    (tmp_path / "again.zip").write_bytes(again)
    _verified(tmp_path / "again.zip")
    assert not list(scratch.iterdir())


async def test_pg_unfrozen_rebuild_ids_change_the_full_package(
    pg_sessions, installation, scratch, tmp_path, monkeypatch
):
    """Not vacuous: the candidate's rows are rebuilt, never copied, and their generated
    identifiers reach the full package's bytes unless drawn from the fixture's map."""
    rt.fixed_snapshot(monkeypatch)
    await rt.seed(pg_sessions)
    first = await rt.export_bytes(pg_sessions, derived=True)
    path = tmp_path / "source.zip"
    path.write_bytes(first)
    _, drifted = await asyncio.to_thread(
        _restore_and_export, path, installation, scratch, _pin(first), derived=True, frozen=False
    )
    with pytest.raises(AssertionError, match="member derived/resting_heart_rate/part-0001.jsonl"):
        rt.assert_same_bytes(first, drifted)


@MODES
async def test_pg_parent_v1_package_keeps_integrity_and_is_refused_before_target(
    pg_sessions, installation, scratch, tmp_path, monkeypatch, derived
):
    rt.fixed_snapshot(monkeypatch)
    await rt.seed(pg_sessions)
    with rt.parent_writer():
        old = rt.before_0064(
            rt.before_weight_index(await rt.export_bytes(pg_sessions, derived=derived))
        )
    # The parent's genuine package of this archive, by its digest measured on the parent.
    assert rt.sha256(old) == rt.PARENT_V1_ZIP["postgres", derived]
    path = tmp_path / "parent.zip"
    path.write_bytes(old)
    manifest = _verified(path)
    assert manifest["read_context"]["methods"]["daily"] == "dashboard_selected_days/1"
    reservation = Mock(wraps=package_preflight.reserve_target)
    monkeypatch.setattr(package_preflight, "reserve_target", reservation)

    def load():
        with package_load.loaded_candidate(
            path, installation, scratch, expected_manifest_sha256=_pin(old)
        ):
            pytest.fail("a /1 package reached a candidate")

    with pytest.raises(PreflightError) as refused:
        await asyncio.to_thread(load)
    assert refused.value.code == "replay_unsupported"
    reservation.assert_not_called()
    assert not list(scratch.iterdir())
    # The same bytes and pin before and after: nothing rewrote the input.
    assert rt.sha256(path.read_bytes()) == rt.PARENT_V1_ZIP["postgres", derived]
