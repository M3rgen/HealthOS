"""Exercise make ci-coverage-report on synthetic shards, and a shard step's real output.

The report refuses shards that are not complete, and judges every floor on the combined data:
the SQLite floors on the SQLite shards alone (what make coverage-security enforces locally), then
both floors on SQLite and PostgreSQL together.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import coverage
import pytest
import yaml

from scripts.ci_shards import SUITES, Shard, manifest

ROOT = Path(__file__).resolve().parents[1]
NODEIDS = [f"tests/test_{index:02d}.py::test_case" for index in range(8)]
TABLE = {"suites": {suite: {"fallback_seconds_per_test": 1.0, "files": {}} for suite in SUITES}}


def shards(tmp_path: Path, lines: dict[str, list[int]]) -> Path:
    """One directory per shard, as the coverage job downloads them; each shard measured a share
    of its suite's lines, so only the shards together reach the suite's coverage."""
    source = tmp_path / "app/core/auth.py"
    source.parent.mkdir(parents=True)
    source.write_text("\n".join(f"value_{i} = {i}" for i in range(10)) + "\n")
    saved = tmp_path / ".test-tmp-ci-coverage"
    for suite, count in SUITES.items():
        for index in range(1, count + 1):
            shard = saved / f"shard-3.12.16-{suite}-{index}"
            shard.mkdir(parents=True)
            entry = manifest(Shard(suite, index), NODEIDS, TABLE)
            (shard / "manifest.json").write_text(json.dumps(entry))
            share = lines.get(suite, [])[index - 1 :: count]
            data = coverage.CoverageData(basename=str(shard / "coverage.data"))
            data.add_lines({str(source): share})
            data.write()
    return saved


def report(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    config = tmp_path / ".coveragerc"
    config.write_text("[run]\nsource = app\n[report]\nfail_under = 92.6\n")
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    return subprocess.run(
        [
            "make",
            "-f",
            str(ROOT / "Makefile"),
            "ci-coverage-report",
            f"UV_RUN={sys.executable} -m",
            "SECURITY_MODULES=app/core/auth.py",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "COVERAGE_RCFILE": str(config),
            "COVERAGE_FILE": ".coverage",
            # make's python3 is this interpreter, as uv run's would be in CI.
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]]),
        },
        text=True,
        capture_output=True,
        check=False,
    )


ALL = list(range(1, 11))


@pytest.mark.parametrize(
    "case,lines,expected",
    [
        ("complete", {"sqlite": ALL, "postgres-unit": [1, 2]}, None),
        # SQLite alone at 90 % fails fail_under although PostgreSQL brings the total to 100 %.
        ("sqlite-below", {"sqlite": ALL[:9], "postgres-unit": [10]}, "less than fail-under=92.6"),
        ("both-below", {"sqlite": ALL[:5], "postgres-integration": ALL[5:9]}, "fail-under"),
    ],
)
def test_floors_are_judged_on_combined_shards(tmp_path, case, lines, expected):
    shards(tmp_path, lines)
    result = report(tmp_path)
    output = result.stdout + result.stderr
    if expected is None:
        assert result.returncode == 0, output
        assert "100%" in output
        assert "each in exactly one shard" in output
    else:
        assert result.returncode != 0, output
        assert expected in output


@pytest.mark.parametrize("loss", ["shard", "data"])
def test_incomplete_shards_are_refused_before_any_floor(tmp_path, loss):
    saved = shards(tmp_path, {"sqlite": ALL, "postgres-unit": ALL})
    lost = saved / f"shard-3.12.16-postgres-unit-{SUITES['postgres-unit']}"
    if loss == "shard":
        for path in lost.iterdir():
            path.unlink()
        lost.rmdir()
    else:
        (lost / "coverage.data").unlink()
    result = report(tmp_path)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "no floor is judged on incomplete data" in output
    assert "coverage combine" not in output


def test_a_postgres_shard_step_leaves_the_data_the_report_reads(tmp_path):
    """The step's own run block, after a real pytest with xdist and the step's PYTEST_ADDOPTS:
    pytest-cov combines the workers into .coverage, and the step hands that on."""
    source = tmp_path / "app/core/auth.py"
    source.parent.mkdir(parents=True)
    source.write_text("value = 1\n")
    config = tmp_path / ".coveragerc"
    config.write_text("[run]\nsource = app\nparallel = true\n[report]\nfail_under = 92.6\n")
    (tmp_path / "test_phase.py").write_text(
        "import runpy\ndef test_phase():\n    runpy.run_path('app/core/auth.py')\n"
    )
    job = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["postgres_unit"]
    step = next(s for s in job["steps"] if "make test-postgres-unit" in s.get("run", ""))
    shard = tmp_path / "shard"
    shard.mkdir()
    env = {
        **os.environ,
        "COVERAGE_FILE": ".coverage",
        "COVERAGE_RCFILE": str(config),
        "HEALTHOS_TEST_SHARD_DIR": str(shard),
    }
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n", "2", "test_phase.py"]
        + step["env"]["PYTEST_ADDOPTS"].split(),
        cwd=tmp_path,
        env={**env, "PYTEST_ADDOPTS": ""},
        text=True,
        capture_output=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    hand_on = "\n".join(step["run"].splitlines()[1:])
    subprocess.run(["bash", "-ec", hand_on], cwd=tmp_path, env=env, check=True)
    data = coverage.CoverageData(basename=str(shard / "coverage.data"))
    data.read()
    assert data.lines(str(source)) == [1]
