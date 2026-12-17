"""Whether a process, or any process of a group, still runs; a zombie has ended.

A killed process whose parent is gone is handed to PID 1, which reaps it. A container whose
PID 1 never reaps (act runs a job container under `tail -f /dev/null`) keeps it as a zombie for
good: `kill(pid, 0)` and `killpg(group, 0)` still succeed though nothing runs. So existence alone
is not the answer; the process state is read too (Linux /proc, otherwise ps).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

_PROC = Path("/proc")


def _proc_fields(stat: str) -> list[str]:
    """The fields after `pid (comm)`: state, parent, group, ... (comm may hold spaces)."""
    return stat[stat.rindex(")") + 2 :].split()


def _processes() -> Iterator[tuple[int, int, str]]:
    """(pid, process group, state letter) of every process this user can see."""
    if (_PROC / "self/stat").is_file():
        for entry in _PROC.iterdir():
            if entry.name.isdigit():
                try:
                    fields = _proc_fields((entry / "stat").read_text())
                except OSError:
                    continue  # it ended while the table was read
                yield int(entry.name), int(fields[2]), fields[0]
        return
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, check=True
    ).stdout
    for line in listing.splitlines():
        pid, group, state = line.split()
        yield int(pid), int(group), state[0]


def running(pid: int) -> bool:
    """`pid` exists and is not a zombie."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return any(found == pid and state != "Z" for found, _, state in _processes())


def group_running(group: int) -> bool:
    """Some process of `group` exists and is not a zombie."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # macOS answers so for a group of zombies alone; the process table decides
    return any(found == group and state != "Z" for _, found, state in _processes())
