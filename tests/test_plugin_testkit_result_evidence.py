"""Decision 6 (13 December 2026): the plugin test kit refuses a read tool's result that echoes
evidence issued to its call with the host's own rule and reply (invented values only).

One tool source runs in both places: loaded as a project by ``PluginHost.read_tool`` (synthetic
fixtures) and published to the real host's Umay dispatch through the worker wire (a seeded
SQLite archive). For these valid plain-JSON results, every echo the host refuses is refused by
the kit with the same fixed reply, and a result without issued evidence comes back unchanged from
both. The parity is limited to that: the worker's result codec has checks the kit does not run.

The kit also refuses to import beside a host build that lacks the helpers it uses (review T1),
and every refusal reply is a fresh object down to its ``reason_codes`` list (review T3)."""

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import time_machine
from derived_records import DAY
from test_plugin_health_wire import WINDOW as KIT_WINDOW
from test_plugin_health_wire import as_coverage, page
from test_plugin_read_tool_health import WireDispatch, publish
from test_plugin_umay import LABEL, SCHEMA, dispatch
from test_umay_plugin_result_evidence import ECHOES, host_for
from test_umay_selection_witness import seed_garmin

from app.cli.plugin_authoring import new_project
from app.core.plugin_health_contract import Sleep, evidence_for, session_id
from app.core.plugin_result_evidence import PLUGIN_RESULT_EVIDENCE_REFUSAL, evidence_refusal
from app.services.umay.plugin_transfer import wire
from plugin_testkit.healthos_plugin_testkit import HOST_MISMATCH
from plugin_testkit.healthos_plugin_testkit.host import PluginHost as FixtureHost

ROOT = Path(__file__).resolve().parents[1]

METHODS = ("daily", "sleep", "coverage")
CASES = (
    *((method, how) for method in METHODS for how in ECHOES),
    ("sleep", "sleep session id"),
    *((method, "none") for method in METHODS),
)
HOST_WINDOW = (str(DAY - timedelta(days=1)), str(DAY + timedelta(days=1)), "UTC")

# The tool under test, the same text in the kit's project and on the host. It mirrors the
# echoes of ``test_umay_plugin_result_evidence`` and its result without evidence.
TOOL = """
from app.core.plugin_evidence_codec import wire_data
from app.core.plugin_sdk import CivilWindow

WINDOW = CivilWindow(*{window!r})
METRIC = {metric!r}
CASES = {cases!r}


async def read_evidence(call, args):
    method, how = CASES[args["n"] - 1]
    if method == "daily":
        page = await call.health.daily(METRIC, window=WINDOW)
    elif method == "sleep":
        page = await call.health.sleep_sessions(window=WINDOW)
    else:
        page = await call.health.coverage(METRIC, window=WINDOW)
    rows = getattr(page, "rows", ())
    found = [row.evidence for row in rows if row.evidence.ids]
    evidence = found[-1] if found else page.evidence
    member = evidence.ids[0]
    if how == "member in a sentence":
        return {{"note": f"read {{member}} today"}}
    if how == "member upper case":
        return {{"id": member.upper()}}
    if how == "stored body digest":
        return {{"tag": "sha=" + member.rsplit(".", 1)[1] + ";"}}
    if how == "set digest":
        return {{"digests": [evidence.digest]}}
    if how == "set digest inside hex":
        return {{"blob": "00" + evidence.digest + "ff"}}
    if how == "whole page":
        return wire_data(page)
    if how == "sleep session id":
        return {{"night": "session " + rows[-1].session_id.removeprefix("s.") + " was long"}}
    return {{
        "values": [row.value for row in rows],
        "count": evidence.count,
        "ref": page.ref,
        "other hex": "ab" * 32,
    }}
"""


def tool_source(metric: str, window: tuple[str, str, str]) -> str:
    return TOOL.format(metric=metric, window=window, cases=CASES)


def member(index: int, archive: str) -> str:
    """An invented projection member whose digest part differs per record."""
    digest = hashlib.sha256(f"invented-record-{index}".encode()).hexdigest()
    return f"projection.{archive}.fixture.{index:08x}-0000-4000-8000-000000000000.{digest}"


def kit_fixtures():
    """Daily, sleep and coverage reads for ``hrv_ms`` over the kit window, distinct members."""
    daily = page()
    first = replace(daily.rows[0], evidence=evidence_for((member(1, "apple"), member(2, "apple"))))
    daily = replace(daily, rows=(first, daily.rows[1]))
    night = Sleep(
        "",
        "2042-01-05T23:20:00.000000Z",
        "2042-01-06T01:20:00.000000Z",
        KIT_WINDOW.first,
        first.selected,
        3600.0,
        "s",
        "estimated_asleep_duration",
        "apple/sleep/stages/1",
        (),
        None,
        evidence_for((member(3, "apple"),)),
        first.ref,
    )
    sleep = page(metric="sleep_sessions", rows=(replace(night, session_id=session_id(night)),))
    return daily, sleep, as_coverage(daily)


def kit_project(tmp_path):
    root = new_project("example.daily", tmp_path / "project")
    manifest = root / "healthos-plugin.toml"
    manifest.write_text(
        manifest.read_text().replace(
            '["routes", "frontend"]', '["routes", "frontend", "umay_tools"]'
        )
    )
    window = (KIT_WINDOW.first, KIT_WINDOW.until, KIT_WINDOW.timezone)
    entry = root / "plugin_example__daily" / "__init__.py"
    entry.write_text(
        tool_source("hrv_ms", window)
        + f"""

def setup(ctx):
    async def route(call):
        return {{}}

    ctx.routes.add("GET", "/status", route)
    ctx.umay.add("status", read_evidence, description={LABEL!r}, input_schema={SCHEMA!r})
"""
    )
    return root


async def kit_results(tmp_path) -> dict[tuple[str, str], object]:
    host = FixtureHost(tmp_path / "runtime")
    daily, sleep, coverage = kit_fixtures()
    with time_machine.travel(datetime(2042, 1, 10, tzinfo=UTC), tick=False):
        await host.load(kit_project(tmp_path))
        try:
            host.health.add(daily)
            host.health.add(sleep)
            host.health.add(coverage, rows=daily.rows)
            return {
                case: await host.read_tool("status", {"n": n})
                for n, case in enumerate(CASES, start=1)
            }
        finally:
            await host.stop()


async def test_testkit_refuses_every_echo_the_host_refuses(tmp_path):
    results = await kit_results(tmp_path)
    for case, result in results.items():
        if case[1] == "none":
            continue
        assert result == PLUGIN_RESULT_EVIDENCE_REFUSAL, case
        assert result is not PLUGIN_RESULT_EVIDENCE_REFUSAL
    assert PLUGIN_RESULT_EVIDENCE_REFUSAL["code"] == "plugin_result_evidence_refused"
    # Review T3: a test that changes one reply cannot change the next one or the constant.
    first, second = (results[method, "set digest"] for method in ("daily", "sleep"))
    first["reason_codes"].append("demo")
    first["code"] = "demo"
    assert second == PLUGIN_RESULT_EVIDENCE_REFUSAL
    assert second["reason_codes"] == ["plugin_result_evidence_refused"]
    assert PLUGIN_RESULT_EVIDENCE_REFUSAL["reason_codes"] == ["plugin_result_evidence_refused"]


def test_each_refusal_reply_is_new_and_serializes_as_before():
    reply = evidence_refusal()
    reply["reason_codes"].append("demo")
    reply["error"] = "demo"
    following = evidence_refusal()
    assert following == PLUGIN_RESULT_EVIDENCE_REFUSAL
    assert following["reason_codes"] is not PLUGIN_RESULT_EVIDENCE_REFUSAL["reason_codes"]
    # The bytes are those of the base's shallow copy of the constant: 489, unchanged.
    assert wire(following) == wire(dict(PLUGIN_RESULT_EVIDENCE_REFUSAL))
    assert len(wire(following)) == 489
    assert json.dumps(following) == json.dumps(dict(PLUGIN_RESULT_EVIDENCE_REFUSAL))


async def test_testkit_returns_a_result_without_issued_evidence_unchanged(tmp_path):
    results = await kit_results(tmp_path)
    daily, sleep, _ = kit_fixtures()
    expected_values = {
        "daily": [row.value for row in daily.rows],
        "sleep": [row.value for row in sleep.rows],
        "coverage": [],
    }
    for method in METHODS:
        result = results[method, "none"]
        assert isinstance(result, dict) and result != PLUGIN_RESULT_EVIDENCE_REFUSAL
        assert set(result) == {"values", "count", "ref", "other hex"}
        assert result["values"] == expected_values[method]
        assert result["other hex"] == "ab" * 32
        assert isinstance(result["count"], int) and result["count"] >= 1
        # The per-call ref token is random and is not evidence.
        assert isinstance(result["ref"], str) and len(result["ref"]) < 64


@pytest.mark.parametrize("method", METHODS)
async def test_host_and_testkit_agree_on_the_same_tool(sessions, tmp_path, method):
    """The same source on the installed host: refused where the kit refuses, sent where it
    passes, with the identical fixed refusal."""
    kit = await kit_results(tmp_path / "kit")
    await seed_garmin(sessions, 2)
    host = host_for(sessions, tmp_path / "host")
    namespace: dict = {}
    exec(compile(tool_source("resting_bpm", HOST_WINDOW), "parity tool", "exec"), namespace)
    snapshot = publish(host, namespace["read_evidence"], dispatcher=WireDispatch())
    for n, case in enumerate(CASES, start=1):
        if case[0] != method:
            continue
        result, ok = await dispatch(host.tools, snapshot, {"n": n})
        if case[1] == "none":
            assert ok and kit[case] != PLUGIN_RESULT_EVIDENCE_REFUSAL, case
            assert result["other hex"] == kit[case]["other hex"] == "ab" * 32
        else:
            assert not ok and result == kit[case] == PLUGIN_RESULT_EVIDENCE_REFUSAL, case


# A host build of the same version without the kit's helpers, as at the base: the
# evidence module exists with its tracker but without the result check and the refusal.
OLDER_HOST = """
import sys, types
import app.core.plugin_result_evidence as current
older = types.ModuleType(current.__name__)
older.IssuedEvidence = current.IssuedEvidence
older.issued_evidence = current.issued_evidence
sys.modules[current.__name__] = older
"""
RUN_PYTEST = """
import sys
import pytest
sys.exit(pytest.main(["-q", "-p", "no:cacheprovider"]))
"""


def run_generated_project(tmp_path, prelude):
    root = new_project("owner.daily", tmp_path / "demo")
    return subprocess.run(
        [sys.executable, "-c", prelude + RUN_PYTEST],
        cwd=root,
        env={
            **{name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")},
            "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "plugin_testkit", ROOT))),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_kit_upgraded_alone_stops_before_collection_with_one_instruction(tmp_path):
    proc = run_generated_project(tmp_path, OLDER_HOST)
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0, output
    assert "passed" not in proc.stdout
    assert f"ImportError: {HOST_MISMATCH}" in output
    assert "python -m pip install --force-reinstall . ./plugin_testkit" in HOST_MISMATCH
    # The fixed instruction, not a bare ImportError naming a helper from inside the kit.
    assert "evidence_refusal" not in output and "holds_issued_evidence" not in output


def test_kit_with_the_matching_host_collects_and_runs(tmp_path):
    proc = run_generated_project(tmp_path, "")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout
    assert HOST_MISMATCH not in proc.stdout + proc.stderr


def test_readme_and_changelog_carry_the_same_upgrade_instruction():
    command = "python -m pip install --force-reinstall . ./plugin_testkit"
    for path in ("plugin_testkit/README.md", "CHANGELOG.md", "docs/plugins/STANDARD.md"):
        assert command in " ".join((ROOT / path).read_text().split()), path
    assert '"healthos>=0.3.0.1,<0.4"' in (ROOT / "plugin_testkit/pyproject.toml").read_text()
