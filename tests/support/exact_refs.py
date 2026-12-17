"""Read a branch the way the publication programs must: the exact raw ref, never a resolved name.

`exact_ref` uses the real Git (not a fixture's shim) and answers "absent", "symbolic", the raw
object ID the ref holds (whether or not that object is available), or "unreadable".
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

REAL_GIT = shutil.which("git") or "git"
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [REAL_GIT, *args], cwd=path, capture_output=True, text=True, check=False, timeout=60
    )


def exact_ref(path: Path, name: str) -> str:
    """`refs/heads/<name>` exactly: "absent", "symbolic", its raw object ID, or "unreadable".

    Like the programs: absence proven by `show-ref --exists`; the ID and the symbolic target from
    one exact-name `for-each-ref` row, which must be listed successfully; a symbolic ref to a
    missing target (no row) recognised by `symbolic-ref`.
    """
    ref = f"refs/heads/{name}"
    exists = _git(path, "show-ref", "--exists", ref).returncode
    if exists == 2:
        return "absent"
    if exists != 0:
        return "unreadable"
    listed = _git(path, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", ref)
    if listed.returncode != 0:
        return "unreadable"
    rows = [line.split(" ") for line in listed.stdout.splitlines()]
    rows = [row for row in rows if row[0] == ref]
    if not rows:
        return "symbolic" if _git(path, "symbolic-ref", "-q", ref).returncode == 0 else "unreadable"
    if len(rows) != 1 or len(rows[0]) != 3:
        return "unreadable"
    _, oid, target = rows[0]
    if target:
        return "symbolic"
    return oid if OID.fullmatch(oid) else "unreadable"


def hide_object_shim(real_git: str, hidden: Path, ready: Path | None = None) -> str:
    """A `git` that runs `update-ref` for real, then makes the object the ref now holds
    unavailable (its loose file, else every pack, moved to `hidden`), and with `ready` waits."""
    wait = f'touch "{ready}"; exec sleep 30' if ready else "exit $status"
    return f"""#!/bin/sh
if [ "$1" = update-ref ]; then
  "{real_git}" "$@"; status=$?
  ref=""
  for argument do case "$argument" in refs/heads/*) ref="$argument" ;; esac; done
  oid=$("{real_git}" for-each-ref --format='%(objectname)' "$ref")
  objects=$("{real_git}" rev-parse --git-path objects)
  head=$(printf '%s' "$oid" | cut -c1-2); rest=$(printf '%s' "$oid" | cut -c3-)
  mkdir -p "{hidden}/packs"
  if [ -n "$oid" ] && [ -f "$objects/$head/$rest" ]; then
    mv "$objects/$head/$rest" "{hidden}/"
  else
    mv "$objects"/pack/pack-* "{hidden}/packs/" 2>/dev/null
  fi
  {wait}
fi
exec "{real_git}" "$@"
"""
