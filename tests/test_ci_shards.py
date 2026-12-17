"""CI's test shards (scripts/ci_shards.py, tests/support/shards.py).

The plan is a function of the collection alone; the shards of a suite are disjoint and together
are the collection; and the check the coverage job runs refuses every way of losing a test: a
missing, extra or empty shard, an overlap, a test in no shard, shards of different collections.
A real pytest run, with and without xdist, keeps exactly its shard and does not pass the shard
on to a pytest that a test starts.
"""

from __future__ import annotations

import copy
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import ci_shards
from scripts.ci_shards import SUITES, Shard, ShardError, manifest, parse, problems, verify

ROOT = Path(__file__).resolve().parents[1]
TABLE = {
    "source": "synthetic",
    "suites": {
        suite: {"fallback_seconds_per_test": 0.5, "files": {"tests/test_f00.py": 40.0}}
        for suite in SUITES
    },
}


def collection(files: int = 14, seed: int = 0) -> list[str]:
    rng = random.Random(seed)
    return [
        f"tests/test_f{index:02d}.py::test_{case}[{rng.randint(0, 9)}]"
        for index in range(files)
        for case in range(rng.randint(1, 9))
    ]


def shards_of(nodeids: list[str], table: dict = TABLE) -> list[dict]:
    return [
        manifest(Shard(suite, index), nodeids, table)
        for suite, count in SUITES.items()
        for index in range(1, count + 1)
    ]


@pytest.mark.parametrize("seed", range(6))
def test_every_collected_test_is_in_exactly_one_shard(seed):
    nodeids = collection(seed=seed)
    entries = shards_of(nodeids)
    assert problems(entries) == []
    for suite in SUITES:
        kept = [n for e in entries if e["suite"] == suite for n in e["selected"]]
        assert sorted(kept) == sorted(set(nodeids))
        # Whole files: a file's tests share one shard, so its process and module fixtures.
        owners = {}
        for entry in (e for e in entries if e["suite"] == suite):
            for name in entry["files"]:
                assert owners.setdefault(name, entry["shard"]) == entry["shard"]


def test_the_plan_does_not_depend_on_collection_order():
    nodeids = collection(seed=3)
    shuffled = list(nodeids)
    random.Random(1).shuffle(shuffled)
    assert shards_of(nodeids) == shards_of(shuffled)


def test_a_new_test_file_lands_in_exactly_one_shard_without_a_measurement():
    nodeids = collection(seed=4)
    grown = [*nodeids, "tests/test_new.py::test_one", "tests/test_new.py::test_two"]
    entries = shards_of(grown)
    assert problems(entries) == []
    for suite in SUITES:
        holders = [
            e["shard"] for e in entries if e["suite"] == suite and "tests/test_new.py" in e["files"]
        ]
        assert len(holders) == 1


def test_measured_files_are_balanced_longest_first():
    weights = {"a": 50.0, "b": 40.0, "c": 30.0, "d": 20.0, "e": 10.0, "f": 10.0}
    shards = ci_shards.assign(weights, 3)
    loads = sorted(sum(weights[name] for name in files) for files in shards)
    assert loads == [50.0, 50.0, 60.0]
    assert sorted(name for files in shards for name in files) == sorted(weights)


def remove_shard(entries):
    last = SUITES["postgres-unit"]
    entries.remove(next(e for e in entries if e["suite"] == "postgres-unit" and e["shard"] == last))


def add_shard(entries):
    last = SUITES["sqlite"]
    extra = copy.deepcopy(next(e for e in entries if e["suite"] == "sqlite" and e["shard"] == last))
    extra["shard"] = last + 1
    entries.append(extra)


def overlap(entries):
    first, second = [e for e in entries if e["suite"] == "sqlite"][:2]
    second["selected"] = sorted([*second["selected"], first["selected"][0]])


def lose_a_test(entries):
    next(e for e in entries if e["suite"] == "postgres-integration")["selected"].pop()


def other_collection(entries):
    entry = [e for e in entries if e["suite"] == "sqlite"][-1]
    entry["collected_sha256"] = "0" * 64


def empty_shard(entries):
    entry = [e for e in entries if e["suite"] == "postgres-unit"][-1]
    entry["selected"] = []


def other_count(entries):
    next(e for e in entries if e["suite"] == "sqlite")["shards"] = SUITES["sqlite"] + 1


def unknown_suite(entries):
    extra = copy.deepcopy(entries[0])
    extra["suite"] = "sqlite-fast"
    entries.append(extra)


def old_format(entries):
    entries[0]["format"] = 0


LOSSES = {
    "shard-missing": (
        remove_shard,
        f"postgres-unit: shards {list(range(1, SUITES['postgres-unit']))} reported",
    ),
    "shard-extra": (add_shard, f"sqlite: shards {list(range(1, SUITES['sqlite'] + 2))} reported"),
    "overlap": (overlap, "tests are in more than one shard"),
    "test-in-no-shard": (lose_a_test, "some test is in no shard"),
    "other-collection": (other_collection, "the shards collected different tests"),
    "empty-shard": (empty_shard, f"shard {SUITES['postgres-unit']} holds no test"),
    "other-count": (other_count, "another shard count"),
    "unknown-suite": (unknown_suite, "sqlite-fast: not a suite"),
    "old-format": (old_format, "format 0"),
}


@pytest.mark.parametrize("name", sorted(LOSSES))
def test_the_check_refuses_every_way_of_losing_a_test(name):
    change, message = LOSSES[name]
    entries = shards_of(collection(files=20, seed=5))
    change(entries)
    found = problems(entries)
    assert any(message in problem for problem in found), found


def write_shards(directory: Path, entries: list[dict], data: str = "coverage.data") -> None:
    for entry in entries:
        shard = directory / f"shard-3.12.16-{entry['suite']}-{entry['shard']}"
        shard.mkdir(parents=True)
        (shard / "manifest.json").write_text(json.dumps(entry))
        if data:
            (shard / data).write_text("x")


def test_verify_checks_the_downloaded_layout(tmp_path):
    entries = shards_of(collection(seed=6))
    write_shards(tmp_path / "ok", entries)
    assert verify(tmp_path / "ok", ["coverage.data"]) == []
    write_shards(tmp_path / "nodata", entries, data="")
    assert "no coverage.data" in "\n".join(verify(tmp_path / "nodata", ["coverage.data"]))
    write_shards(tmp_path / "stray", entries)
    (tmp_path / "stray/shard-3.12.16-sqlite-9").mkdir()
    assert "shard-3.12.16-sqlite-9: no manifest.json" in verify(tmp_path / "stray")
    write_shards(tmp_path / "renamed", entries)
    (tmp_path / "renamed/shard-3.12.16-sqlite-1").rename(tmp_path / "renamed/shard-3.12.16-x-1")
    assert any("holds the manifest of sqlite-1" in p for p in verify(tmp_path / "renamed"))
    assert verify(tmp_path / "absent") == [f"{tmp_path / 'absent'} does not exist"]


def test_cli_exit_status_and_message(tmp_path):
    entries = shards_of(collection(seed=7))
    write_shards(tmp_path / "ok", entries)
    assert ci_shards.main(["verify", str(tmp_path / "ok")]) == 0
    remove_shard(entries)
    write_shards(tmp_path / "short", entries)
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_shards.py"), "verify", str(tmp_path / "short")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "no floor is judged on incomplete data" in result.stderr


@pytest.mark.parametrize("value", ["sqlite", "sqlite:0", "sqlite:5", "fast:1", "sqlite:x", ":1"])
def test_a_shard_request_names_a_known_suite_and_index(value):
    with pytest.raises(ShardError):
        parse(value)


def test_the_duration_table_is_rebuilt_from_shard_output(tmp_path):
    for index, files in ((1, {"tests/test_a.py": 3.0}), (2, {"tests/test_b.py": 1.0})):
        shard = tmp_path / f"shard-3.12.16-sqlite-{index}"
        shard.mkdir()
        times = {"suite": "sqlite", "shard": index, "tests": 4, "files": files}
        (shard / "durations.json").write_text(json.dumps(times))
    table = ci_shards.merged_durations(tmp_path, TABLE, "synthetic run")
    assert table["suites"]["sqlite"] == {
        "fallback_seconds_per_test": 0.5,
        "files": {"tests/test_a.py": 3.0, "tests/test_b.py": 1.0},
    }
    assert table["suites"]["postgres-unit"] == TABLE["suites"]["postgres-unit"]
    assert table["source"] == "synthetic run"


def test_the_checked_in_table_names_every_suite():
    table = ci_shards.load_durations()
    assert set(table["suites"]) == set(SUITES)
    for entry in table["suites"].values():
        assert entry["fallback_seconds_per_test"] > 0
        assert all(name.startswith("tests/") for name in entry["files"])
        # The table is published: a name of a file the public tree leaves out would show there.
        # `make ci-gate` runs this on that tree.
        assert [name for name in entry["files"] if not (ROOT / name).is_file()] == []


# --- a real pytest run -------------------------------------------------------------------------

CONFTEST = """
from support import shards

def pytest_configure(config):
    shards.register(config)
"""
TEST_FILE = """
import os

def test_{name}_one():
    assert "HEALTHOS_TEST_SHARD" not in os.environ
    assert "HEALTHOS_TEST_SHARD_DIR" not in os.environ

def test_{name}_two():
    pass
"""


def run_shards(project: Path, out: Path) -> list[str]:
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(ROOT / "tests"), str(ROOT)]),
        "PYTEST_ADDOPTS": "",
    }
    outcomes = []
    for index in range(1, SUITES["sqlite"] + 1):
        # The first shard without xdist, the others with two workers: both paths keep the shard.
        workers = ["-p", "no:xdist"] if index == 1 else ["-n", "2"]
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *workers],
            cwd=project,
            env={
                **env,
                "HEALTHOS_TEST_SHARD": f"sqlite:{index}",
                "HEALTHOS_TEST_SHARD_DIR": str(out / f"shard-3.12.16-sqlite-{index}"),
            },
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        # The run says what it kept, even under -q.
        assert f"shard {index} of {SUITES['sqlite']} (sqlite): kept " in result.stdout
        outcomes.append(result.stdout.strip().splitlines()[-1])
    return outcomes


def collected(project: Path) -> set[str]:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--co", "-p", "no:cacheprovider", "-p", "no:xdist"],
        cwd=project,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(ROOT / "tests"), str(ROOT)]),
            "PYTEST_ADDOPTS": "",
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return {line for line in result.stdout.splitlines() if "::" in line}


def test_real_runs_keep_their_shard_and_together_run_everything(tmp_path):
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "conftest.py").write_text(CONFTEST)
    for name in ("alpha", "beta", "gamma", "delta", "epsilon", "zeta"):
        (project / f"tests/test_{name}.py").write_text(TEST_FILE.format(name=name))
    out = tmp_path / "first"
    assert all(line.endswith("passed") or " passed" in line for line in run_shards(project, out))
    entries = ci_shards.read_manifests(out)
    assert problems(entries, {"sqlite": SUITES["sqlite"]}) == []
    assert {n for e in entries for n in e["selected"]} == collected(project)
    assert all(
        (out / f"shard-3.12.16-sqlite-{i}/durations.json").is_file()
        for i in range(1, SUITES["sqlite"] + 1)
    )
    # A file added later is planned without a measurement and still runs exactly once.
    (project / "tests/test_later.py").write_text(TEST_FILE.format(name="later"))
    out = tmp_path / "second"
    run_shards(project, out)
    entries = ci_shards.read_manifests(out)
    assert problems(entries, {"sqlite": SUITES["sqlite"]}) == []
    assert len([e for e in entries if "tests/test_later.py" in e["files"]]) == 1
