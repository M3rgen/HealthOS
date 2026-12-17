"""support.process_state tells an ended process kept as a zombie from one that still runs.

The kill checks of the watchdog and of the hook supervisor rely on it, so it must not answer
"ended" for a live process: both answers are checked here, through /proc where it exists and
through ps everywhere.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from support import process_state

SOURCES = ["ps", *(["procfs"] if Path("/proc/self/stat").is_file() else [])]


@pytest.fixture(params=SOURCES)
def source(request, monkeypatch):
    if request.param == "ps":
        monkeypatch.setattr(process_state, "_PROC", Path("/nonexistent-procfs"))
    return request.param


def test_a_running_process_and_its_group_run(source):
    child = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        assert process_state.running(child.pid)
        assert process_state.group_running(child.pid)
    finally:
        child.kill()
        child.wait()
    assert not process_state.running(child.pid)
    assert not process_state.group_running(child.pid)


def _until_zombie(pid: int) -> None:
    for _ in range(200):
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
        ).stdout.strip()
        if state.startswith("Z"):
            return
        time.sleep(0.05)
    pytest.fail(f"process {pid} did not become a zombie")


def test_an_unreaped_child_has_ended_though_it_is_still_listed(source):
    child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    try:
        # Not reaped (no wait yet): once it exits the child stays a zombie of this process.
        _until_zombie(child.pid)
        os.kill(child.pid, 0)  # still listed, as under a PID 1 that never reaps
        assert not process_state.running(child.pid)
        assert not process_state.group_running(child.pid)
    finally:
        child.wait()
