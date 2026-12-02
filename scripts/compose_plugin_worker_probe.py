"""Read Linux process evidence from inside the smoke app's PID namespace."""

import json
import os
import resource
import signal
import sys
import time
from pathlib import Path

from .compose_plugin_worker_fixture import JOURNAL

WORKER = b"from app.plugin_worker import main"


def process(path: Path) -> dict:
    # comm may contain spaces or parentheses. The fields after its closing ) are fixed.
    fields = (path / "stat").read_text(encoding="ascii").rsplit(")", 1)[1].split()
    cmd = (path / "cmdline").read_bytes().split(b"\0")
    return {
        "pid": int(path.name),
        "state": fields[0],
        "parent": int(fields[1]),
        "nice": int(fields[16]),
        "start": int(fields[19]),
        "cmd": cmd,
    }


def is_worker(item: dict) -> bool:
    return any(WORKER in arg for arg in item["cmd"])


def ids(pid: int) -> list[int]:
    for line in Path(f"/proc/{pid}/status").read_text(encoding="ascii").splitlines():
        if line.startswith("Uid:"):
            return [int(value) for value in line.split()[1:3]]
    raise RuntimeError("uid_unavailable")


def oom(pid: int) -> int | None:
    try:
        return int(Path(f"/proc/{pid}/oom_score_adj").read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None


def journal() -> list:
    try:
        raw = Path(JOURNAL).read_text(encoding="ascii")
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in raw.splitlines()]


def snapshot(previous: tuple[int, int] | None = None) -> dict:
    supervisor = process(Path("/proc/1"))
    apps, workers, zombies = [], [], []
    previous_present = False
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal():
            continue
        try:
            item = process(path)
        except (FileNotFoundError, ProcessLookupError):
            continue
        previous_present |= previous == (item["pid"], item["start"])
        if item["state"] == "Z":
            zombies.append(item["pid"])
        if is_worker(item):
            workers.append({key: item[key] for key in ("pid", "parent", "start")})
        if item["parent"] == 1 and b"uvicorn" in item["cmd"] and b"app.main:app" in item["cmd"]:
            pid = item["pid"]
            apps.append(
                {
                    "pid": pid,
                    "start": item["start"],
                    "nice": item["nice"],
                    "uids": ids(pid),
                    "address_space": resource.prlimit(pid, resource.RLIMIT_AS),
                    "oom": oom(pid),
                }
            )
    return {
        "supervised": b"scripts.start_plugin_app" in supervisor["cmd"]
        and b"--compose" in supervisor["cmd"],
        "boot": supervisor["start"],
        "age_ms": int(
            1000
            * (
                time.clock_gettime(time.CLOCK_BOOTTIME)
                - supervisor["start"] / os.sysconf("SC_CLK_TCK")
            )
        ),
        "apps": apps,
        "workers": workers,
        "zombies": zombies,
        "journal": journal(),
        "previous_present": previous_present,
    }


def kill_worker(pid: int, start: int) -> None:
    if pid <= 1:
        raise RuntimeError("worker_identity_changed")
    target = os.pidfd_open(pid)
    try:
        item = process(Path(f"/proc/{pid}"))
        if item["start"] != start or not is_worker(item) or ids(pid) != [os.getuid(), os.geteuid()]:
            raise RuntimeError("worker_identity_changed")
        signal.pidfd_send_signal(target, signal.SIGKILL)
    finally:
        os.close(target)


def main() -> None:
    match sys.argv[1:]:
        case ["snapshot"]:
            print(json.dumps(snapshot()))
        case ["snapshot", pid, start]:
            print(json.dumps(snapshot((int(pid), int(start)))))
        case ["kill", pid, start]:
            kill_worker(int(pid), int(start))
        case _:
            raise SystemExit("invalid_worker_probe_command")


if __name__ == "__main__":
    main()
