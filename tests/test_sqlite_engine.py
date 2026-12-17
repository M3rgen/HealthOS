"""The suite stops before any test on a SQLite it cannot run on, and says why and what to do."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from support import sqlite_engine

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("version", [(3, 45, 1), (3, 53, 1), (3, 53, 99)])
def test_a_sqlite_before_the_cap_runs_the_suite(version):
    assert sqlite_engine.problem(version) is None


@pytest.mark.parametrize("version", [(3, 54, 0), (3, 54, 1), (3, 55, 0), (4, 0, 0)])
def test_a_sqlite_with_the_cap_is_refused_with_reason_and_way_out(version):
    message = sqlite_engine.problem(version)
    assert message is not None
    assert ".".join(map(str, version)) in message
    assert "PostgreSQL" in message and "not affected" in message
    assert "UV_PYTHON_DOWNLOADS_JSON_URL=.github/python-builds.json" in message
    assert "uv python install --reinstall" in message
    assert "Known limit of the test engine" in message
    assert (ROOT / sqlite_engine.PIN_FILE).is_file()


def run_with_sqlite(version: str, **env: str) -> subprocess.CompletedProcess[str]:
    """A pytest session whose sqlite3 reports ``version``, on one fast test of this suite."""
    code = (
        "import sqlite3, sys\n"
        f"sqlite3.sqlite_version_info = tuple(map(int, {version!r}.split('.')))\n"
        f"sqlite3.sqlite_version = {version!r}\n"
        "import pytest\n"
        "sys.exit(pytest.main(['-q', '-p', 'no:cacheprovider', '-p', 'no:xdist',\n"
        "    'tests/test_ci_workflows.py::test_ci_yaml_and_immutable_actions']))\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        # The check is for the SQLite backend, also when this suite itself runs on PostgreSQL.
        env={**os.environ, "PYTEST_ADDOPTS": "", "HEALTHOS_TEST_BACKEND": "sqlite", **env},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_conftest_stops_the_session_before_any_test():
    result = run_with_sqlite("3.54.1")
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "the test engine's SQLite is 3.54.1" in result.stderr
    assert " passed" not in result.stdout
    assert run_with_sqlite("3.53.1").returncode == 0


def test_the_postgresql_backend_does_not_need_the_sqlite_limit():
    result = run_with_sqlite("3.54.1", HEALTHOS_TEST_BACKEND="postgres")
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_command_line_check_fails_with_the_message():
    result = subprocess.run(
        [sys.executable, "tests/support/sqlite_engine.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    supported = sqlite_engine.problem() is None
    assert result.returncode == (0 if supported else 1)
    assert ("ok" in result.stdout) if supported else ("Known limit" in result.stderr)
