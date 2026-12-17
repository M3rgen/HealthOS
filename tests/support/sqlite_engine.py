"""The SQLite library of the test engine must be one the unit suite supports.

SQLite is only the test engine; production runs PostgreSQL, which has no comparable limit.
From 3.54.0 SQLite refuses a statement once expanding its common table expressions (each
reference is a copy) has opened about a thousand cursors ("VIEWs and/or subqueries nested too
deep"; 3.55 replaced that with a cap on expansions, "too many CTEs"). Several archive ownership
and plugin admission statements of the suite expand far beyond that, so on such a build about a
hundred tests fail for the engine's reason, not the product's. Python builds carry their own
SQLite: python-build-standalone from 20261201 on (what uv installs for 3.12.16 since December
2026) ships 3.54.1. See docs/DEVELOPMENT.md, "Known limit of the test engine".

  python tests/support/sqlite_engine.py      exit 0 and the version, or exit 1 and the way out
"""

from __future__ import annotations

import sqlite3
import sys

# The first SQLite release with the cap; everything before it runs the whole suite.
FIRST_UNSUPPORTED = (3, 54, 0)
PIN_FILE = ".github/python-builds.json"


def problem(version: tuple[int, int, int] | None = None) -> str | None:
    """Why this SQLite cannot run the unit suite, with the way out; None when it can."""
    version = sqlite3.sqlite_version_info if version is None else version
    if version < FIRST_UNSUPPORTED:
        return None
    found = ".".join(map(str, version))
    first = ".".join(map(str, FIRST_UNSUPPORTED))
    return (
        f"the test engine's SQLite is {found}; the unit suite needs a SQLite before {first}. "
        f"From {first} on, SQLite refuses statements whose common table expressions expand to "
        "more than about a thousand cursors, which several archive statements of the suite do "
        "(PostgreSQL, the production database, is not affected). Python builds carry their own "
        "SQLite. Install the pinned build and recreate the environment: "
        f"UV_PYTHON_DOWNLOADS_JSON_URL={PIN_FILE} uv python install --reinstall "
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro} && "
        "rm -rf .venv && uv sync --frozen --extra dev (docs/DEVELOPMENT.md, Known limit of the "
        "test engine)"
    )


def main() -> int:
    found = problem()
    if found is not None:
        print(f"sqlite_engine: {found}", file=sys.stderr)
        return 1
    print(f"sqlite_engine: SQLite {sqlite3.sqlite_version} (Python {sys.version.split()[0]}) ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
