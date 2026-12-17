#!/usr/bin/env python3
"""Split one pytest run into disjoint shards that together are exactly that run.

ci.yml runs each long suite as several jobs per Python version, so that every job ends well
inside a hosted runner's limits. A job sets

  HEALTHOS_TEST_SHARD=<suite>:<index>    suite in SUITES, 1 <= index <= SUITES[suite]
  HEALTHOS_TEST_SHARD_DIR=<directory>    where the shard leaves its manifest and durations

and runs the suite's usual command; tests/support/shards.py, which tests/conftest.py registers,
does the selection. After every other selection (``-m``, the PostgreSQL backend's SQLite-only
tests) the items are grouped by test file, so that a file's tests always share a process and its
module fixtures; the files go, longest measured first, to the least loaded shard (DURATIONS; a
file without a measurement weighs its test count times the suite's fallback per test), and only
this shard's files stay. The assignment depends on nothing but the collected node IDs and the
checked-in table, so every shard and every xdist worker of a shard computes the same one.

  python3 scripts/ci_shards.py verify <directory> [--require <file>]   (make ci-coverage-report)

reads the manifests of every shard (one subdirectory each, named as ci.yml names the artifacts,
``shard-<python>-<suite>-<index>``) and fails unless, for each suite, shards 1..N are all
present, saw the same collection, do not overlap and together hold every collected test. A new
test file is in the collection, so it is in exactly one shard or the check fails.

  python3 scripts/ci_shards.py durations <directory>

rewrites DURATIONS from the ``durations.json`` files the shards left there.

Standard library only: the coverage job runs it before judging any floor.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

# The number of shards per suite; ci.yml's matrices list exactly 1..N (tests/test_ci_gates.py).
SUITES = {"sqlite": 4, "postgres-integration": 4, "postgres-unit": 6}
SHARD_VARIABLE = "HEALTHOS_TEST_SHARD"
DIRECTORY_VARIABLE = "HEALTHOS_TEST_SHARD_DIR"
DURATIONS = Path(__file__).resolve().parents[1] / "tests/support/shard_durations.json"
MANIFEST = "manifest.json"
TIMES = "durations.json"
FORMAT = 1


class ShardError(Exception):
    """A shard request that cannot be honoured; the message says why."""


@dataclass(frozen=True)
class Shard:
    suite: str
    index: int

    @property
    def count(self) -> int:
        return SUITES[self.suite]


def parse(value: str) -> Shard:
    suite, _, index = value.partition(":")
    if suite not in SUITES:
        raise ShardError(f"{SHARD_VARIABLE}={value!r}: the suite must be one of {sorted(SUITES)}")
    if not index.isdigit() or not 1 <= int(index) <= SUITES[suite]:
        raise ShardError(
            f"{SHARD_VARIABLE}={value!r}: the index must be 1 to {SUITES[suite]} for {suite}"
        )
    return Shard(suite, int(index))


def file_of(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def load_durations(path: Path = DURATIONS) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def weights(nodeids: Iterable[str], suite: str, table: Mapping) -> dict[str, float]:
    """Expected seconds per test file of this run: measured, else test count times fallback."""
    entry = table["suites"][suite]
    measured = entry["files"]
    fallback = float(entry["fallback_seconds_per_test"])
    counts = Counter(file_of(nodeid) for nodeid in nodeids)
    return {
        name: float(measured[name]) if name in measured else count * fallback
        for name, count in counts.items()
    }


def assign(file_weights: Mapping[str, float], count: int) -> list[list[str]]:
    """Longest first to the least loaded shard (ties: lower index); order-independent."""
    shards: list[list[str]] = [[] for _ in range(count)]
    loads = [0.0] * count
    for name in sorted(file_weights, key=lambda name: (-file_weights[name], name)):
        target = min(range(count), key=lambda index: (loads[index], index))
        shards[target].append(name)
        loads[target] += file_weights[name]
    return [sorted(files) for files in shards]


def digest(nodeids: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(nodeids)).encode("utf-8")).hexdigest()


def manifest(shard: Shard, nodeids: list[str], table: Mapping) -> dict:
    """What shard ``shard`` of a run that collected ``nodeids`` keeps, as verify reads it."""
    file_weights = weights(nodeids, shard.suite, table)
    files = assign(file_weights, shard.count)[shard.index - 1]
    kept = set(files)
    return {
        "format": FORMAT,
        "suite": shard.suite,
        "shard": shard.index,
        "shards": shard.count,
        "collected": len(set(nodeids)),
        "collected_sha256": digest(set(nodeids)),
        "files": files,
        "planned_seconds": round(sum(file_weights[name] for name in files), 1),
        "selected": sorted(nodeid for nodeid in set(nodeids) if file_of(nodeid) in kept),
    }


def problems(manifests: list[dict], suites: Mapping[str, int] = SUITES) -> list[str]:
    """Why the shards in ``manifests`` are not exactly the whole of each suite's run."""
    found: list[str] = []
    by_suite: dict[str, list[dict]] = {}
    for entry in manifests:
        if entry.get("format") != FORMAT:
            found.append(f"a manifest has format {entry.get('format')!r}, expected {FORMAT}")
            continue
        by_suite.setdefault(entry["suite"], []).append(entry)
    for suite in sorted(set(by_suite) - set(suites)):
        found.append(f"{suite}: not a suite this checkout knows")
    for suite, count in suites.items():
        entries = by_suite.get(suite, [])
        indexes = sorted(entry["shard"] for entry in entries)
        if indexes != list(range(1, count + 1)):
            found.append(f"{suite}: shards {indexes} reported, expected 1 to {count}")
        if any(entry["shards"] != count for entry in entries):
            found.append(f"{suite}: a shard was planned for another shard count than {count}")
        seen = {(entry["collected"], entry["collected_sha256"]) for entry in entries}
        if len(seen) > 1:
            found.append(f"{suite}: the shards collected different tests ({len(seen)} variants)")
        for entry in entries:
            if not entry["selected"]:
                found.append(f"{suite}: shard {entry['shard']} holds no test")
        selected = Counter(nodeid for entry in entries for nodeid in entry["selected"])
        twice = sorted(nodeid for nodeid, times in selected.items() if times > 1)
        if twice:
            found.append(f"{suite}: {len(twice)} tests are in more than one shard, e.g. {twice[0]}")
        if len(seen) == 1:
            ((collected, expected),) = seen
            if len(selected) != collected or digest(selected) != expected:
                found.append(
                    f"{suite}: the shards hold {len(selected)} distinct tests, the collection "
                    f"{collected}; some test is in no shard"
                )
    return found


def read_manifests(directory: Path) -> list[dict]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(directory.glob(f"*/{MANIFEST}"))
    ]


def verify(directory: Path, require: Iterable[str] = ()) -> list[str]:
    """``problems`` for the shard directories under ``directory``, plus their layout: every
    directory is one shard, named ``...-<suite>-<index>`` after what its manifest says, and
    holds each required file. A directory without a manifest would be combined unchecked."""
    if not directory.is_dir():
        return [f"{directory} does not exist"]
    found = []
    for path in sorted(entry for entry in directory.iterdir() if entry.is_dir()):
        manifest_path = path / MANIFEST
        if not manifest_path.is_file():
            found.append(f"{path.name}: no {MANIFEST}")
            continue
        entry = json.loads(manifest_path.read_text(encoding="utf-8"))
        name = f"{entry.get('suite')}-{entry.get('shard')}"
        if not path.name.endswith(f"-{name}"):
            found.append(f"{path.name}: holds the manifest of {name}")
        found.extend(f"{path.name}: no {file}" for file in require if not (path / file).is_file())
    return found + problems(read_manifests(directory))


def merged_durations(directory: Path, previous: Mapping, source: str = "") -> dict:
    """The table rebuilt from every shard's measured seconds; fallbacks from the new totals."""
    suites: dict[str, dict] = {}
    for path in sorted(directory.glob(f"*/{TIMES}")):
        entry = json.loads(path.read_text(encoding="utf-8"))
        target = suites.setdefault(entry["suite"], {"files": {}, "tests": 0})
        for name, seconds in entry["files"].items():
            target["files"][name] = round(target["files"].get(name, 0.0) + seconds, 1)
        target["tests"] += entry["tests"]
    table = {"source": source or previous.get("source", ""), "suites": dict(previous["suites"])}
    for suite, entry in suites.items():
        total = sum(entry["files"].values())
        table["suites"][suite] = {
            "fallback_seconds_per_test": round(total / max(entry["tests"], 1), 3),
            "files": dict(sorted(entry["files"].items())),
        }
    return table


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("verify", help="fail unless the shards are complete and disjoint")
    check.add_argument("directory", type=Path)
    check.add_argument(
        "--require", action="append", default=[], help="a file every shard must have left"
    )
    times = commands.add_parser("durations", help="rewrite the duration table from shard output")
    times.add_argument("directory", type=Path)
    times.add_argument("--source", default="", help="where and how the seconds were measured")
    args = parser.parse_args(argv)
    if args.command == "durations":
        table = merged_durations(args.directory, load_durations(), args.source)
        DURATIONS.write_text(json.dumps(table, indent=1, sort_keys=True) + "\n")
        print(f"shards: wrote {DURATIONS}")
        return 0
    found = verify(args.directory, args.require)
    for problem in found:
        print(f"shards: {problem}", file=sys.stderr)
    if found:
        print("shards: refused; no floor is judged on incomplete data", file=sys.stderr)
        return 1
    for suite, count in SUITES.items():
        total = next(
            entry["collected"]
            for entry in read_manifests(args.directory)
            if entry["suite"] == suite
        )
        print(f"shards: {suite}: {count} shards, {total} tests, each in exactly one shard")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
