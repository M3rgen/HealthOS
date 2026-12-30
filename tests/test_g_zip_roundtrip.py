"""Unit G, part Pz: a fixed archive exports, verifies, rebuilds and exports the same bytes.

The local twin of tests/integration/test_pg_g_zip_roundtrip.py (which runs the real H1/H2 load
into a private candidate): here the source itself is handed over as H2 would hand it over (no
derived row in a full package; the slim package's retained rows stay), rebuilt by
package_rebuild.rebuild_core from the package's own proof members, and exported again. Invented
values only; see tests/support/g_zip_roundtrip.py for the fixture and its pins.
"""

import io
import json
from zipfile import ZipFile

import pytest
from sqlalchemy import func, select
from support import g_zip_roundtrip as rt
from support.pg_backend import BACKEND
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_rebuild import OPTIONS, _empty_candidate
from test_package_verify_export import copied_cli as copied_cli

from app.cli.package_rebuild import proofs_from, quarantine_marks, rebuild_core
from app.models.health import RestingHeartRate, Steps
from app.services.archive.package.rebuild_normalized import jsonl_objects
from app.services.dashboard_views.package_checks import PackageDayContext
from scripts import verify_package as verifier

MODES = pytest.mark.parametrize("derived", [True, False], ids=["full", "slim"])


def _members(package):
    archive = ZipFile(io.BytesIO(package))
    return archive, (lambda name: jsonl_objects([archive.read(name)]))


def _verified(tmp_path, package, name):
    path = tmp_path / name
    path.write_bytes(package)
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        pin = rt.sha256(archive.read("MANIFEST.json"))
    result = verifier.verify_package(path, pin)
    assert result.manifest_sha256 == pin
    assert result.comparison_version == "healthos-derived/2"
    return manifest


async def _normalized(sessions):
    async with sessions() as session:
        return [
            await session.scalar(select(func.count()).select_from(model))
            for model in (RestingHeartRate, Steps)
        ]


async def _rebuild(sessions, package, *, derived, frozen=True):
    """H2's handoff of ``package`` on the source itself, then the rebuild from its proofs."""
    _, lines = _members(package)
    proofs = proofs_from(lines, derived=derived, omit_location=False)
    if derived:
        await _empty_candidate(sessions)
        assert await _normalized(sessions) == [0, 0]
    if frozen:
        with rt.frozen_creation(sessions):
            report = await rebuild_core(sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    else:
        report = await rebuild_core(sessions, proofs, lambda: quarantine_marks(lines), OPTIONS)
    assert await _normalized(sessions) == [1, 1]
    return report


@pytest.mark.parametrize("fresh", [1, 2], ids=["source-1", "source-2"])
@MODES
async def test_daily_zip_roundtrip_exact(
    package_sessions, copied_cli, monkeypatch, tmp_path, derived, fresh
):
    rt.fixed_snapshot(monkeypatch)
    await rt.seed(package_sessions)
    first = await rt.export_bytes(package_sessions, derived=derived)
    rt.assert_same_bytes(first, await rt.export_bytes(package_sessions, derived=derived))
    before_index = rt.before_weight_index(first)
    assert rt.sha256(before_index) == rt.CURRENT_V2_ZIP[BACKEND, derived]
    assert (
        rt.sha256(rt.with_manifest(rt.before_0064(before_index), rt.read_context_v1))
        == (rt.PARENT_V1_ZIP[BACKEND, derived])
    )
    rt.check_fixture(first, derived=derived)
    manifest = _verified(tmp_path, first, "source.zip")
    assert manifest["read_context"]["methods"]["daily"] == "dashboard_selected_days/2"
    assert manifest["read_context"]["core_daily_complete"] is True
    assert "replay_limitations" not in manifest
    # Admission's daily step rebuilds the written context exactly.
    PackageDayContext.from_package(
        manifest["read_context"], manifest["provider_scope"], manifest["source_precedence"]
    )
    report = await _rebuild(package_sessions, first, derived=derived)
    # The rebuild ran and compared: one key per table, as on PostgreSQL; the Apple rows were
    # rebuilt from raw in a full package and restored as retained rows in a slim one.
    assert report.tables["resting_heart_rate"].keys == 1 and report.tables["steps"].keys == 1
    if derived:
        assert report.providers["apple"] == 2
    else:
        assert report.providers["apple_restored"] == 2
    again = await rt.export_bytes(package_sessions, derived=derived)
    rt.assert_same_bytes(first, again)
    _verified(tmp_path, again, "again.zip")


async def test_unfrozen_rebuild_ids_change_the_full_package(
    package_sessions, copied_cli, monkeypatch
):
    """The comparison is not vacuous: rebuilt rows really are new rows, and their generated
    identifiers reach the full package's bytes unless drawn from the fixture's map."""
    rt.fixed_snapshot(monkeypatch)
    await rt.seed(package_sessions)
    first = await rt.export_bytes(package_sessions, derived=True)
    await _rebuild(package_sessions, first, derived=True, frozen=False)
    drifted = await rt.export_bytes(package_sessions, derived=True)
    with pytest.raises(AssertionError, match="member derived/resting_heart_rate/part-0001.jsonl"):
        rt.assert_same_bytes(first, drifted)


@MODES
async def test_parent_v1_package_keeps_integrity_and_is_refused(
    package_sessions, copied_cli, monkeypatch, tmp_path, derived
):
    """The genuine /1 package of this fixture (the parent's bytes, by their measured digest):
    the verifier still checks its integrity; the admission's daily step refuses its context.
    Its daily lines are the current ones: the numbers match, the declared method does not."""
    rt.fixed_snapshot(monkeypatch)
    await rt.seed(package_sessions)
    with rt.parent_writer():
        old = rt.before_0064(
            rt.before_weight_index(await rt.export_bytes(package_sessions, derived=derived))
        )
    assert rt.sha256(old) == rt.PARENT_V1_ZIP[BACKEND, derived]
    manifest = _verified(tmp_path, old, "parent.zip")
    assert manifest["read_context"]["methods"]["daily"] == "dashboard_selected_days/1"
    with pytest.raises(ValueError, match="Unsupported daily comparison context"):
        PackageDayContext.from_package(
            manifest["read_context"], manifest["provider_scope"], manifest["source_precedence"]
        )
    current = rt.before_0064(
        rt.before_weight_index(await rt.export_bytes(package_sessions, derived=derived))
    )
    old_archive, _ = _members(old)
    new_archive, _ = _members(current)
    for name in old_archive.namelist():
        if name != "MANIFEST.json":
            assert old_archive.read(name) == new_archive.read(name), name
