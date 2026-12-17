"""CI's test shards as a pytest plugin; the plan and its check are scripts/ci_shards.py.

tests/conftest.py calls ``register`` for every run. Without ``HEALTHOS_TEST_SHARD`` nothing
happens. With it, the run keeps one shard's test files and leaves a manifest (what it kept, out
of which collection) and the measured seconds per file in ``HEALTHOS_TEST_SHARD_DIR``. Both
variables are removed from the environment once read, so a pytest that a test starts in a
subprocess runs whole; xdist workers get them through their worker input instead.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from scripts.ci_shards import (
    DIRECTORY_VARIABLE,
    MANIFEST,
    SHARD_VARIABLE,
    TIMES,
    Shard,
    ShardError,
    file_of,
    load_durations,
    manifest,
    parse,
)

_INPUT = "healthos_shard"


class Plugin:
    """Keeps one shard's files of the collection; records what it kept and how long files took."""

    def __init__(self, shard: Shard, value: str, directory: str) -> None:
        self.shard = shard
        self.value = value
        self.directory = Path(directory) if directory else None
        self.seconds: dict[str, float] = {}
        self.tests: set[str] = set()

    def pytest_report_header(self) -> str:
        return (
            f"shard {self.shard.index} of {self.shard.count} ({self.shard.suite}, "
            "tests/support/shards.py); ci.yml checks the shards together against the collection"
        )

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node) -> None:
        # xdist controller: a worker starts without the variables, so hand them over.
        node.workerinput[_INPUT] = (self.value, str(self.directory or ""))

    @pytest.hookimpl(wrapper=True)
    def pytest_collection_modifyitems(self, config, items):
        # After every other implementation: -m, the PostgreSQL split and markers are applied.
        result = yield
        entry = manifest(self.shard, [item.nodeid for item in items], load_durations())
        kept = set(entry["files"])
        dropped = [item for item in items if file_of(item.nodeid) not in kept]
        items[:] = [item for item in items if file_of(item.nodeid) in kept]
        if dropped:
            config.hook.pytest_deselected(items=dropped)
        worker = getattr(config, "workerinput", None)
        # One copy per shard: the first worker's, or the process's own without xdist.
        if self.directory is not None and (worker is None or worker["workerid"] == "gw0"):
            self.directory.mkdir(parents=True, exist_ok=True)
            (self.directory / MANIFEST).write_text(json.dumps(entry, indent=1) + "\n")
        return result

    def pytest_runtest_logreport(self, report) -> None:
        name = file_of(report.nodeid)
        self.seconds[name] = self.seconds.get(name, 0.0) + report.duration
        self.tests.add(report.nodeid)

    def pytest_terminal_summary(self, terminalreporter) -> None:
        # Said even under -q: what this run left out is the other shards' part, on record.
        path = self.directory / MANIFEST if self.directory else None
        if path is None or not path.is_file():
            terminalreporter.write_line(
                f"shard {self.shard.index} of {self.shard.count} ({self.shard.suite}): no manifest "
                "(HEALTHOS_TEST_SHARD_DIR is not set)"
            )
            return
        entry = json.loads(path.read_text())
        terminalreporter.write_line(
            f"shard {entry['shard']} of {entry['shards']} ({entry['suite']}): kept "
            f"{len(entry['selected'])} of {entry['collected']} collected tests in "
            f"{len(entry['files'])} files; the coverage job checks all shards together"
        )

    def pytest_sessionfinish(self, session) -> None:
        if self.directory is None or hasattr(session.config, "workerinput"):
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        times = {
            "suite": self.shard.suite,
            "shard": self.shard.index,
            "tests": len(self.tests),
            "files": {name: round(value, 2) for name, value in sorted(self.seconds.items())},
        }
        (self.directory / TIMES).write_text(json.dumps(times, indent=1) + "\n")


def register(config) -> None:
    """Activate sharding when the environment (or, on an xdist worker, its input) asks for it."""
    worker = getattr(config, "workerinput", None)
    if worker is not None:
        value, directory = worker.get(_INPUT, ("", ""))
    else:
        value = os.environ.pop(SHARD_VARIABLE, "")
        directory = os.environ.pop(DIRECTORY_VARIABLE, "")
    if not value:
        if directory:
            raise pytest.UsageError(f"{DIRECTORY_VARIABLE} is set without {SHARD_VARIABLE}")
        return
    try:
        shard = parse(value)
    except ShardError as error:
        raise pytest.UsageError(str(error)) from None
    config.pluginmanager.register(Plugin(shard, value, directory), "healthos-shard")
