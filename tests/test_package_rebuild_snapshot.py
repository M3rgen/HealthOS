"""Part I: a package's proof members are held to its own derived rows and to the rebuilt keys.

Invented values only. The packages are synthetic (tests/test_package_verify.package) and carry
the source's real derived rows and real proof members, so E and H1 accept them; each case then
rewrites one row or one proof line, as a package rewritten with recomputed physical hashes
would. Without the original manifest pin nothing physical tells them apart.
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from derived_records import T0, read, steps, store
from sqlalchemy import select
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_export import table_rows
from test_package_options import archive_at
from test_package_preflight import _fixture, preflight
from test_package_rebuild import (
    CHECKS,
    DERIVED,
    OPTIONS,
    _digest_line,
    _empty_candidate,
    _ledger_of,
    _lines,
)
from test_package_verify import schema

from app.cli.package_rebuild import proofs_from, read_proofs, rebuild_core
from app.core.config import Settings
from app.db.base import Base
from app.services.archive.package import export
from app.services.archive.package.encode import JsonText, compact_json
from app.services.archive.package.rebuild_contract import DERIVED_DIGESTS, REBUILD_KEYS
from app.services.archive.package.rebuild_normalized import RebuildError, compare_proofs

# The settings test_package_rebuild.CHECKS reads with (UTC, defaults).
CHECKS_SETTINGS = Settings(_env_file=None)


def _jsonb_order(value):
    """PostgreSQL's jsonb member order (length, then bytes), as the exporter's text has it."""
    if isinstance(value, dict):
        names = sorted(value, key=lambda name: (len(name.encode()), name.encode()))
        return {name: _jsonb_order(value[name]) for name in names}
    if isinstance(value, list):
        return [_jsonb_order(item) for item in value]
    return value


def _value(column, value):
    if value is None:
        return None
    if column.type == "jsonb":
        text = json.dumps(_jsonb_order(value), ensure_ascii=False, separators=(",", ":"))
        return JsonText(text.encode())
    if column.type == "json":
        return JsonText(compact_json(value))
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return value


async def _derived_rows(sessions):
    """Every derived row of the source, as the exporter's derived snapshot carries it."""
    rows = {}
    async with sessions() as session:
        for name in DERIVED:
            columns = schema(name, True).columns
            found = (await session.execute(select(Base.metadata.tables[name]))).mappings()
            rows[name] = [{c.name: _value(c, row[c.name]) for c in columns} for row in found]
    return {name: values for name, values in rows.items() if values}


async def _seed(sessions):
    await store(sessions, "steps", steps("walk", 4321, start=T0 + timedelta(hours=7)))
    await read(sessions)  # registers and builds the canonical day


async def _source(sessions):
    await _seed(sessions)
    archive = await archive_at(sessions, export.ExportOptions(), CHECKS)
    lines = _lines(archive)
    proof_lines = {name: list(lines(name)) for name in (REBUILD_KEYS, DERIVED_DIGESTS)}
    return await _derived_rows(sessions), proof_lines


def _tamper(case, rows, lines):
    day = rows["derived_days"][0]
    [day_line] = [line for line in lines[REBUILD_KEYS] if line["table"] == "derived_days"]
    if case == "day_value":
        day["result"] = JsonText(b'{"streams":[{"metric":"invented"}]}')
    elif case == "day_state":
        day_line["source_readiness"] = "stale"
    elif case == "normalized_value":
        rows["steps"][0]["count"] = Decimal("9999.0000")
    elif case == "day_cold":
        # A stale day labelled ready: the readiness the row shows is the only one accepted.
        day["built_revision"] = day["revision"] - 1


@pytest.mark.parametrize(
    ("case", "table"),
    [
        ("day_value", "derived_days"),
        ("day_state", "derived_days"),
        ("day_cold", "derived_days"),
        ("normalized_value", "steps"),
    ],
)
async def test_proofs_that_contradict_the_packaged_rows_are_refused(
    tmp_path, package_sessions, case, table
):
    rows, lines = await _source(package_sessions)
    _tamper(case, rows, lines)
    path, pin = await _fixture(tmp_path, rows=rows, auxiliary=lines)
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        proofs = read_proofs(handle)
        await _empty_candidate(package_sessions)
        with pytest.raises(RebuildError) as caught:
            await rebuild_core(package_sessions, proofs, lambda: iter(()), OPTIONS)
    # The candidate itself matches the proof members: only the package contradicts itself.
    assert (caught.value.code, caught.value.table) == ("snapshot_proof", table)


async def test_proofs_that_agree_with_the_packaged_rows_restore(tmp_path, package_sessions):
    rows, lines = await _source(package_sessions)
    path, pin = await _fixture(tmp_path, rows=rows, auxiliary=lines)
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        proofs = read_proofs(handle)
        assert proofs.snapshots is handle
        await _empty_candidate(package_sessions)
        report = await rebuild_core(package_sessions, proofs, lambda: iter(()), OPTIONS)
    assert report.snapshot["derived_days"] == 1 and report.snapshot["steps"] == 1
    assert report.tables["derived_days"].keys == 1
    # Every label established from the packaged rows (on PostgreSQL the hour caches' ready
    # labels follow projection state no package carries, and are counted).
    hours = [
        report.tables[t] for t in ("google_heart_hours", "google_step_hours", "coverage_hours")
    ]
    assert report.tables["derived_days"].labels_unverified == 0
    assert report.partially_verified == any(outcome.labels_unverified for outcome in hours)


@pytest.mark.parametrize("case", ["line_method", "key_method"])
async def test_a_key_line_naming_another_method_is_refused_before_writing(package_sessions, case):
    await _seed(package_sessions)
    archive = await archive_at(package_sessions, export.ExportOptions(), CHECKS)
    lines = _lines(archive)

    def rewritten(name):
        for line in lines(name):
            if name == REBUILD_KEYS and line["table"] == "derived_days":
                if case == "line_method":
                    line["method"] = "unknown"
                else:
                    line["key"]["method"] = "unknown"
            yield line

    with pytest.raises(RebuildError) as caught:
        proofs_from(rewritten, derived=True, omit_location=False)
    assert (caught.value.code, caught.value.table) == ("member_line", "derived_days")


def _key(table, key, method="normalized/1", readiness="recorded"):
    return {"table": table, "key": key, "method": method, "source_readiness": readiness}


def test_rebuild_keys_must_name_the_rebuilt_keys():
    """Equal digests, counts and readiness, yet the package's lines name another key: the
    lines are bound to the rebuilt key set, not only to its size."""
    digest = _digest_line("steps", 1, "1" * 64)
    package = _ledger_of((REBUILD_KEYS, _key("steps", {"k": "a"})), (DERIVED_DIGESTS, digest))
    rebuilt = _ledger_of((REBUILD_KEYS, _key("steps", {"k": "b"})), (DERIVED_DIGESTS, digest))
    with pytest.raises(RebuildError) as caught:
        compare_proofs(package, rebuilt)
    assert (caught.value.code, caught.value.table) == ("rebuild_keys", "steps")
    same = _ledger_of((REBUILD_KEYS, _key("steps", {"k": "a"})), (DERIVED_DIGESTS, digest))
    assert compare_proofs(package, same)["steps"].keys == 1


def test_a_track_line_naming_another_method_version_is_refused():
    line = _key(
        "garmin_tracks",
        {"source_sha256": "a" * 64, "method_version": 1},
        method="garmin-fit-track/2",
    )
    with pytest.raises(RebuildError) as caught:
        _ledger_of((REBUILD_KEYS, line))
    assert (caught.value.code, caught.value.table) == ("member_line", "garmin_tracks")


async def test_no_derived_packages_carry_no_snapshot(package_sessions):
    await _seed(package_sessions)
    archive = await archive_at(package_sessions, export.ExportOptions(derived=False), CHECKS)
    proofs = proofs_from(_lines(archive), derived=False, omit_location=False)
    assert proofs.snapshots is None


@pytest.mark.parametrize("derived", [True, False], ids=["full", "slim"])
async def test_canonical_and_selected_days_carry_their_own_labels(package_sessions, derived):
    """Unit G, part Pa: the canonical /14 day is a ready proof; a warmed selected /15 day under
    today's key is retained for its method, and the manifest says so in both modes."""
    from app.services.dashboard_views import selected_build_context
    from app.services.interpretation import derived as days
    from app.services.interpretation.canonical_daily import METHOD

    await _seed(package_sessions)
    context = selected_build_context(CHECKS_SETTINGS)
    day = T0.date()
    async with package_sessions.begin() as session:
        await days.register_range(session, day, day, "UTC", context=context)
    assert await days.build_range(package_sessions, day, day, "UTC", context=context) == 1
    selected = f"source-daily/15:{context.selection_key}"
    archive = await archive_at(package_sessions, export.ExportOptions(derived=derived), CHECKS)
    lines = [line for line in _lines(archive)(REBUILD_KEYS) if line["table"] == "derived_days"]
    assert METHOD == "source-daily/14"
    assert sorted(
        (line["key"]["method"], line["source_readiness"], line.get("replay_input_unavailable"))
        for line in lines
    ) == [(METHOD, "ready", None), (selected, "retained", "derived_day_method")]
    manifest = json.loads(archive.read("MANIFEST.json"))
    assert manifest["read_context"]["methods"]["daily"] == "dashboard_selected_days/2"
    assert [(i["table"], i["reason"], i["rows"]) for i in manifest["replay_limitations"]] == [
        ("derived_days", "derived_day_method", 1)
    ]
    # A slim package still carries the retained selected row; the canonical day is rebuilt.
    packaged = sorted(row["method"] for row in table_rows(archive, "derived_days"))
    assert packaged == ([METHOD, selected] if derived else [selected])


# --- Round 7: line vocabulary (plain input validation) -------------------------------------

_HOUR = {"bucket": "2026-09-29T10:00:00.000000+00:00"}
_DAY = {"day": "2026-09-29", "timezone": "UTC", "method": "source-daily/12"}
# Unit G, part Pa: the current canonical day and a selected day (/15 and a 16-hex-digit key).
_DAY14 = _DAY | {"method": "source-daily/14"}
_SELECTED = _DAY | {"method": "source-daily/15:0123456789abcdef"}
_CELLS = {"source_count": 1, "sources_sha256": "1" * 64}
_NONE = {"source_count": 0, "sources_sha256": __import__("hashlib").sha256().hexdigest()}


def _line(table, key, readiness, method, **extra):
    return {"table": table, "key": key, "method": method, "source_readiness": readiness, **extra}


@pytest.mark.parametrize(
    ("line", "accepted"),
    [
        # A retained or error label carries one of its declared reasons, never an empty one.
        (_line("steps", {"k": 1}, "retained", "normalized/1", replay_input_unavailable=""), False),
        (_line("steps", {"k": 1}, "retained", "normalized/1", replay_input_unavailable="x"), False),
        (_line("derived_days", _DAY, "retained", "source-daily/12"), False),
        (
            _line("derived_days", _DAY, "retained", "source-daily/12", replay_input_unavailable=""),
            False,
        ),
        (
            _line(
                "derived_days",
                _DAY,
                "retained",
                "source-daily/12",
                replay_input_unavailable="invented",
            ),
            False,
        ),
        (
            _line(
                "derived_days",
                _DAY,
                "retained",
                "source-daily/12",
                replay_input_unavailable="derived_day_method",
            ),
            True,
        ),
        (
            _line(
                "derived_days",
                _DAY,
                "error",
                "source-daily/12",
                replay_input_unavailable="derived_day_method",
            ),
            False,
        ),
        (
            _line(
                "derived_days",
                _DAY,
                "error",
                "source-daily/12",
                replay_input_unavailable="derived_day_error",
            ),
            True,
        ),
        # The current canonical day: ready without a reason, or retained for a fallback.
        (_line("derived_days", _DAY14, "ready", "source-daily/14"), True),
        (_line("derived_days", _DAY14, "ready", "source-daily/12"), False),
        (
            _line(
                "derived_days",
                _DAY14,
                "retained",
                "source-daily/14",
                replay_input_unavailable="derived_day_fallback",
            ),
            True,
        ),
        # A selected day is retained for its method; its line may not claim the canonical one.
        (
            _line(
                "derived_days",
                _SELECTED,
                "retained",
                "source-daily/15:0123456789abcdef",
                replay_input_unavailable="derived_day_method",
            ),
            True,
        ),
        (
            _line(
                "derived_days",
                _SELECTED,
                "retained",
                "source-daily/14",
                replay_input_unavailable="derived_day_method",
            ),
            False,
        ),
        (
            _line(
                "coverage_sources",
                {"digest": "a" * 64},
                "retained",
                "google-coverage/1",
                replay_input_unavailable="",
            ),
            False,
        ),
        # A track pack is retained exactly when its method version is not 1, for that reason.
        (
            _line(
                "garmin_tracks",
                {"source_sha256": "a" * 64, "method_version": 2},
                "recorded",
                "garmin-fit-track/2",
            ),
            False,
        ),
        (
            _line(
                "garmin_tracks",
                {"source_sha256": "a" * 64, "method_version": 1},
                "retained",
                "garmin-fit-track/1",
                replay_input_unavailable="garmin_track_method",
            ),
            False,
        ),
        (
            _line(
                "garmin_tracks",
                {"source_sha256": "a" * 64, "method_version": 2},
                "retained",
                "garmin-fit-track/2",
                replay_input_unavailable="garmin_track_method",
            ),
            True,
        ),
        # A ready coverage hour read its cells: it lists at least one; none means the empty
        # digest; only coverage lines carry a cell index.
        (
            _line("coverage_hours", _HOUR | {"data_type": "d"}, "ready", "google-coverage/1"),
            False,
        ),
        (
            _line(
                "coverage_hours",
                _HOUR | {"data_type": "d"},
                "ready",
                "google-coverage/1",
                physical=_NONE,
            ),
            False,
        ),
        (
            _line(
                "coverage_hours",
                _HOUR | {"data_type": "d"},
                "stale",
                "google-coverage/1",
                physical=_NONE | {"sources_sha256": "1" * 64},
            ),
            False,
        ),
        (
            _line(
                "coverage_hours",
                _HOUR | {"data_type": "d"},
                "stale",
                "google-coverage/1",
                physical=_NONE,
            ),
            True,
        ),
        (
            _line(
                "coverage_hours",
                _HOUR | {"data_type": "d"},
                "ready",
                "google-coverage/1",
                physical=_CELLS,
            ),
            True,
        ),
        (_line("steps", {"k": 1}, "recorded", "normalized/1", physical=_CELLS), False),
    ],
)
def test_a_line_must_use_the_exporters_vocabulary(line, accepted):
    if accepted:
        _ledger_of((REBUILD_KEYS, line))
        return
    with pytest.raises(RebuildError) as caught:
        _ledger_of((REBUILD_KEYS, line))
    assert caught.value.code == "member_line"


def test_the_dictionary_reports_its_labels_and_limitations():
    coverage = _digest_line("coverage_hours", 0)
    entry = _line("coverage_sources", {"digest": "a" * 64}, "recorded", "google-coverage/1")
    source = _ledger_of(
        (REBUILD_KEYS, entry),
        (DERIVED_DIGESTS, _digest_line("coverage_sources", 1, "1" * 64)),
        (DERIVED_DIGESTS, coverage),
    )
    target = _ledger_of(
        (DERIVED_DIGESTS, _digest_line("coverage_sources", 0)), (DERIVED_DIGESTS, coverage)
    )
    outcome = compare_proofs(source, target)["coverage_sources"]
    assert outcome.source_readiness == {"recorded": 1} and outcome.target_readiness == {}
    assert outcome.physical_only == (1, 0)
