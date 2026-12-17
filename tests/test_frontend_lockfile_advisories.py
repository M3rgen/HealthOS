"""frontend/package-lock.json keeps cross-spawn outside the range `npm audit` reports."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# GHSA-ghv9-86vm-4v8m, GHSA-m6qr-m48x-3xhh and GHSA-w3gc-668g-rf8f: affected 7.0.0 up to 7.1.0.
FIXED = (7, 1, 1)


def affected_cross_spawn(lock: dict) -> list[str]:
    found = []
    for path, entry in lock["packages"].items():
        if path.rsplit("node_modules/", 1)[-1] != "cross-spawn":
            continue
        version = entry["version"]
        parts = tuple(int(part) for part in re.match(r"(\d+)\.(\d+)\.(\d+)", version).groups())
        if (7, 0, 0) <= parts < FIXED:
            found.append(f"{path} {version}")
    return found


def test_lockfile_has_no_affected_cross_spawn():
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text("utf-8"))
    assert not affected_cross_spawn(lock)


def test_an_affected_version_is_reported():
    lock = {"packages": {"node_modules/cross-spawn": {"version": "7.0.6"}}}
    assert affected_cross_spawn(lock) == ["node_modules/cross-spawn 7.0.6"]
    lock["packages"]["node_modules/cross-spawn"]["version"] = "7.1.2"
    assert not affected_cross_spawn(lock)
