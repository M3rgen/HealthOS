"""Part I: proof-line edits are refused or counted, measured against an unedited control.

Under the rebuild's threat model a package rewritten together with its
checksums and manifest digest is out of model: only the owner's manifest digest tells it apart.
The sweep below proves, edit by edit (each other readiness label, a moved key, another method) on
every proof line of a package whose rows are unchanged, full and slim:

- an edit the exporter's own vocabulary makes impossible (a label its table never has, a
  "retained" or "error" label without a reason, another method on a single-method table) is
  refused as ``member_line`` while the lines are read;
- any other edit has its exact outcome stated per table, mode and (where it matters) engine:
  the refusal code, or the edited table's unverified counts with the label histogram changed
  only where the edit is visible: it was counted, not checked.

A second test states the exact outcome of a representative control and of representative edits
(which check refuses, or which counts change), so a refusal moving to another check is seen.
Invented values only.
"""

from datetime import date, datetime, timedelta

import pytest
from derived_records import read, steps, store
from test_package_export import export_settings as export_settings
from test_package_export import package_sessions as package_sessions
from test_package_rebuild import OPTIONS
from test_package_rebuild_caches import (
    COVERAGE,
    DIGEST,
    HOUR_10,
    PLATFORM,
    POSTGRES,
    _cells_on_candidate,
    _distance_point,
    _heart_on_candidate,
    _heart_source,
    _proof_lines,
    _restore,
    _restore_slim,
)
from test_package_rebuild_snapshot import _derived_rows

from app.cli.package_rebuild import RebuildOptions
from app.models.coverage_projection import CoverageHour
from app.services.archive.package.admission import PreflightError
from app.services.archive.package.encode import utc_timestamp
from app.services.archive.package.rebuild_contract import REBUILD_KEYS
from app.services.archive.package.rebuild_normalized import RebuildError

LABELS = ("recorded", "ready", "stale", "error", "retained")


async def _source(sessions):
    correct = await _heart_source(sessions)  # first: it reads the only raw record
    await store(sessions, "steps", steps("walk", 4321))
    await read(sessions)
    await store(sessions, "distance", _distance_point("leg", 1000, PLATFORM))
    await _cells_on_candidate(sessions)
    async with sessions.begin() as session:
        retired = HOUR_10 + timedelta(hours=1)
        session.add(
            CoverageHour(data_type="distance", bucket=retired, source_digest=DIGEST, counted=0)
        )
    return correct


async def _candidate_options(correct):
    if POSTGRES:
        return OPTIONS
    heart = (await _heart_on_candidate(correct)).plugin_replay

    async def build(sessions):
        await heart(sessions)
        await _cells_on_candidate(sessions)

    return RebuildOptions("Garmin", plugin_replay=build)


def _moved(value):
    for parse, step in ((datetime.fromisoformat, timedelta(hours=1)), (date.fromisoformat, None)):
        try:
            moment = parse(value)
        except (TypeError, ValueError):
            continue
        if step is None:
            return (moment + timedelta(days=1)).isoformat()
        return (moment + step).isoformat(timespec="microseconds")
    if isinstance(value, int):
        return value + 1
    return f"{value}-moved"


def _mutations(line):
    for label in LABELS:
        if not POSTGRES and line["table"] == COVERAGE and label == "stale":
            continue  # A stale coverage hour's fallback is PostgreSQL SQL: run there.
        if label != line["source_readiness"]:
            yield "label", lambda moved, label=label: moved.update(source_readiness=label)
    name = sorted(line["key"])[0]
    yield "key", lambda moved: moved["key"].update({name: _moved(moved["key"][name])})
    yield "method", lambda moved: moved.update(method="invented")


async def _outcome(tmp_path, sessions, derived, rows, lines, options):
    """The report, or the refusal's code (``admission`` for E or H1)."""
    try:
        if derived:
            return await _restore(tmp_path, sessions, rows, lines, options)
        return await _restore_slim(tmp_path, sessions, lines, options)
    except RebuildError as error:
        return error.code
    except PreflightError:
        return "admission"


# What the exporter can write (the expectation is stated here, not read from the code).
CACHE = {
    "derived_days": {"ready", "stale", "error", "retained"},
    "google_heart_hours": {"ready", "stale", "retained"},
    "google_step_hours": {"ready", "stale", "retained"},
    "coverage_hours": {"ready", "stale"},
}
SINGLE_METHOD = {
    "coverage_hours",
    "coverage_sources",
    "garmin_track_sessions",
    "plugin_projection_outputs",
}


def _impossible(kind, line, edited):
    table = line["table"]
    if kind == "label":
        label = edited["source_readiness"]
        if label not in CACHE.get(table, {"recorded"}):
            return True
        return label in {"retained", "error"}  # the edit adds no reason
    if kind == "method":
        normalized = line["method"] == "normalized/1"
        return normalized or table in SINGLE_METHOD or table in {"derived_days", "garmin_tracks"}
    return False


HOUR_TABLES = ("google_heart_hours", "google_step_hours")


def _expected(kind, line, edited, derived):
    """The exact outcome of one edit: a refusal code ("admission" for E or H1), or
    ("counted", labels_unverified, lines_unverified) of the edited table. Stated here from
    the checks' design, not read from the code; the engine matters only where it says so."""
    table = line["table"]
    if _impossible(kind, line, edited):
        return "member_line"
    if kind == "label":  # "stale" on a cache line: the only possible other label
        if table == "derived_days":
            return "snapshot_proof" if derived else ("counted", 1, 0)
        return ("counted", 2, 0 if derived else 1) if table == COVERAGE else ("counted", 1, 0)
    if kind == "method":
        return "rebuild_keys"  # another packet method: the key sums differ
    # A moved key. With derived data E finds no packaged row for it: refused at admission.
    if derived:
        return "admission"
    if table in HOUR_TABLES:
        # The listed hour is built (empty) by PostgreSQL's hour reconciliation and its value
        # differs; the test engine has no reconciliation, so the key sums differ.
        return "semantic_digest" if POSTGRES else "rebuild_keys"
    if table == "derived_days":
        return "member_line"  # a day line's key must be a registered day's
    if table == COVERAGE and line["key"]["bucket"] != utc_timestamp(HOUR_10):
        return ("counted", 2, 1)  # the retired hour's line: no row backs it, counted
    if table == "coverage_sources":
        return ("counted", 0, 1)  # the dictionary line likewise
    return "admission"  # a normalized key, or 10:00 moved onto the retired 11:00: duplicate


def _moved_label(histogram, old, new):
    moved = dict(histogram)
    moved[old] -= 1
    moved[new] = moved.get(new, 0) + 1
    return {name: count for name, count in moved.items() if count}


# Lines are split over parts so that each test stays within the suite's per-test timeout.
PARTS = 4


@pytest.mark.parametrize("part", range(PARTS))
@pytest.mark.parametrize("derived", [True, False])
async def test_proof_line_edits_are_refused_or_counted_against_a_control(
    tmp_path, package_sessions, derived, part
):
    import copy

    correct = await _source(package_sessions)
    lines = await _proof_lines(package_sessions, derived=derived)
    rows = await _derived_rows(package_sessions) if derived else {}
    options = await _candidate_options(correct)
    (tmp_path / "base").mkdir(mode=0o700)  # H1's run directory must be private
    control = await _outcome(tmp_path / "base", package_sessions, derived, rows, lines, options)
    assert not isinstance(control, str), control
    assert {line["table"] for line in lines[REBUILD_KEYS]} >= {COVERAGE, "derived_days", "steps"}
    refused, counted, tried = 0, [], 0
    listed = enumerate(lines[REBUILD_KEYS])
    mine = [(index, line) for index, line in listed if index % PARTS == part]
    for index, line in mine:
        for kind, change in _mutations(line):
            tried += 1
            changed = copy.deepcopy(lines)
            edited = changed[REBUILD_KEYS][index]
            change(edited)
            place = tmp_path / f"{index}-{kind}-{edited['source_readiness']}"
            place.mkdir(mode=0o700)
            result = await _outcome(place, package_sessions, derived, rows, changed, options)
            table, label = line["table"], (kind, line["source_readiness"], edited)
            expected = _expected(kind, line, edited, derived)
            if isinstance(expected, str):
                assert result == expected, (label, result)
                refused += 1
                continue
            assert not isinstance(result, str), (label, result)
            outcome = result.tables[table]
            found = ("counted", outcome.labels_unverified, outcome.lines_unverified)
            assert found == expected, label
            if kind == "label":
                old, new = line["source_readiness"], edited["source_readiness"]
                assert dict(outcome.source_readiness) == _moved_label(
                    control.tables[table].source_readiness, old, new
                )
            assert result.partially_verified
            counted.append(label[:2])
    assert tried >= 5 * len(mine)  # every line: its other labels, key, method
    mode = "full" if derived else "slim"
    print("EDITS", mode, part, tried, "tried,", refused, "refused,", len(counted), "counted")


# --- Representative controls and edits, each with its stated outcome -----------------------

# Per mode, the control's (labels_unverified, lines_unverified) for the tables that have any:
# with derived data a ready label hangs on projection state no package carries (a day's is
# fixed by its row); without it every cache label is unverified, and so are the dictionary
# line and the retired coverage hour's line, which no row backs.
CONTROL = {
    True: {
        COVERAGE: (2, 0),
        "google_heart_hours": (1, 0),
        "google_step_hours": (1, 0),
        "derived_days": (0, 0),
        "coverage_sources": (0, 0),
    },
    False: {
        COVERAGE: (2, 1),
        "google_heart_hours": (1, 0),
        "google_step_hours": (1, 0),
        "derived_days": (1, 0),
        "coverage_sources": (0, 1),
    },
}
# (table, edit) -> per mode: a refusal code, or ("counted", labels_unverified, lines_unverified)
# for the edited table. "admission" is a refusal before the rebuild (E or H1).
EDITS = {
    ("google_heart_hours", "stale"): {True: ("counted", 1, 0), False: ("counted", 1, 0)},
    # Slim, a moved hour line: on PostgreSQL the hour reconciliation builds the listed hour
    # (empty) and the digest differs; SQLite has no hour reconciliation, so the key sums do.
    ("google_heart_hours", "key"): {
        True: "admission",
        False: "semantic_digest" if POSTGRES else "rebuild_keys",
    },
    ("google_heart_hours", "method"): {True: "rebuild_keys", False: "rebuild_keys"},
    ("google_step_hours", "stale"): {True: ("counted", 1, 0), False: ("counted", 1, 0)},
    ("google_step_hours", "method"): {True: "rebuild_keys", False: "rebuild_keys"},
    ("derived_days", "stale"): {True: "snapshot_proof", False: ("counted", 1, 0)},
    ("steps", "stale"): {True: "member_line", False: "member_line"},
    ("steps", "key"): {True: "admission", False: "admission"},
    ("coverage_sources", "key"): {True: "admission", False: ("counted", 0, 1)},
    (COVERAGE, "stale"): {True: ("counted", 2, 0), False: ("counted", 2, 1)},
    (COVERAGE, "method"): {True: "member_line", False: "member_line"},
}


def _line(lines, table):
    """The table's first line (for coverage, the counted 10:00 hour, inside the digest)."""
    counted = utc_timestamp(HOUR_10)
    for index, line in enumerate(lines[REBUILD_KEYS]):
        if line["table"] == table and (table != COVERAGE or line["key"]["bucket"] == counted):
            return index, line
    raise AssertionError(table)


@pytest.mark.parametrize("derived", [True, False])
async def test_representative_edits_have_their_stated_outcomes(tmp_path, package_sessions, derived):
    import copy

    correct = await _source(package_sessions)
    lines = await _proof_lines(package_sessions, derived=derived)
    rows = await _derived_rows(package_sessions) if derived else {}
    options = await _candidate_options(correct)
    (tmp_path / "base").mkdir(mode=0o700)
    control = await _outcome(tmp_path / "base", package_sessions, derived, rows, lines, options)
    assert not isinstance(control, str), control
    steps_held = any(line["table"] == "google_step_hours" for line in lines[REBUILD_KEYS])
    assert steps_held == POSTGRES  # step packets exist where their triggers do
    for table, counts in CONTROL[derived].items():
        if table == "google_step_hours" and not POSTGRES:
            counts = (0, 0)
        outcome = control.tables[table]
        assert (outcome.labels_unverified, outcome.lines_unverified) == counts, table
    assert control.partially_verified
    for (table, edit), expected in EDITS.items():
        if not POSTGRES and (table, edit) == (COVERAGE, "stale"):
            continue  # A stale coverage hour's fallback is PostgreSQL SQL.
        if not POSTGRES and table == "google_step_hours":
            continue
        index, line = _line(lines, table)
        changed = copy.deepcopy(lines)
        edited = changed[REBUILD_KEYS][index]
        if edit == "key":
            name = sorted(edited["key"])[0]
            edited["key"][name] = _moved(edited["key"][name])
        elif edit == "method":
            edited["method"] = "invented"
        else:
            edited["source_readiness"] = edit
        place = tmp_path / f"{table}-{edit}"
        place.mkdir(mode=0o700)
        result = await _outcome(place, package_sessions, derived, rows, changed, options)
        wanted = expected[derived]
        if isinstance(wanted, str):
            assert result == wanted, (table, edit, result)
            continue
        assert not isinstance(result, str), (table, edit, result)
        outcome = result.tables[table]
        assert ("counted", outcome.labels_unverified, outcome.lines_unverified) == wanted
        if edit != "key":
            assert dict(outcome.source_readiness) == _moved_label(
                control.tables[table].source_readiness, line["source_readiness"], edit
            )
        assert result.partially_verified
