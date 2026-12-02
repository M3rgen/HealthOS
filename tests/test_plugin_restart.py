"""Run the shipped native supervisor around one synthetic child at a time."""

import json
import signal
import subprocess
import sys
import time
from uuid import UUID

import pytest

from app.services.operations.plugin_restart import Boot, ManagedSupervisor, RestartUnavailable
from scripts.start_plugin_app import mark_safe_boot, supervise

OP = UUID("af3080de-225c-4695-9377-126be4ce89ce")
CHILD = """
import json, os, signal, sys, time
from pathlib import Path
from uuid import UUID
from app.services.operations.plugin_restart import ManagedSupervisor, RestartUnavailable

root = Path(sys.argv[1])
op = UUID(sys.argv[2])
mode = sys.argv[3]
supervisor = ManagedSupervisor.from_environment()
boot = supervisor.probe()
def stopped(sig, frame):
    with (root / "events").open("a") as f: f.write("term\\n")
    sys.exit(1 if mode == "failed" else 0)
signal.signal(signal.SIGTERM, stopped)
with (root / "events").open("a") as f:
    record = [boot.generation, str(boot.operation), os.getenv("HEALTHOS_PLUGINS_SAFE_MODE")]
    f.write(json.dumps(record) + "\\n")
if mode == "wait":
    time.sleep(30)
if mode != "storm" and (boot.generation > 1 or mode == "observe"):
    sys.exit(0)
try:
    supervisor.restart(op, boot.generation)
except RestartUnavailable:
    sys.exit(0 if mode == "storm" else 1)
# The serving worker returns to its Python event loop every 100 ms.
while True:
    time.sleep(0.1)
"""


def command(root, mode):
    return [sys.executable, "-c", CHILD, str(root), str(OP), mode]


def events(root):
    return [
        json.loads(line) if line.startswith("[") else line
        for line in (root / "events").read_text().splitlines()
    ]


def test_native_supervisor_accepts_one_generation_and_reaps_old_child(tmp_path):
    assert (
        supervise(command(tmp_path, "restart"), tmp_path, compose=False, healthy=lambda: True) == 0
    )
    assert events(tmp_path) == [[1, "None", None], "term", [2, str(OP), None]]


def test_failed_exit_drops_transfer_and_operator_safe_mode_precedes_child(tmp_path):
    assert (
        supervise(command(tmp_path, "failed"), tmp_path, compose=False, healthy=lambda: True) == 1
    )
    mark_safe_boot(True, tmp_path)
    assert (
        supervise(command(tmp_path, "observe"), tmp_path, compose=False, healthy=lambda: True) == 0
    )
    assert events(tmp_path)[-1] == [2, "None", "1"]
    mark_safe_boot(False, tmp_path)
    assert not (tmp_path / "safe-mode").exists()


def test_durable_limit_survives_wrapper_relaunch(tmp_path):
    assert supervise(command(tmp_path, "storm"), tmp_path, compose=False, healthy=lambda: True) == 0
    assert [v[0] for v in events(tmp_path) if isinstance(v, list)] == [1, 2, 3, 4]
    assert supervise(command(tmp_path, "storm"), tmp_path, compose=False, healthy=lambda: True) == 0
    assert events(tmp_path)[-1] == [5, "None", None]


def test_shutdown_forwards_signal_without_arming_a_restart(tmp_path):
    runner = (
        "from pathlib import Path; import sys; from scripts.start_plugin_app import supervise; "
        "sys.exit(supervise(sys.argv[2:], Path(sys.argv[1]), compose=False, healthy=lambda: True))"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", runner, str(tmp_path), *command(tmp_path, "wait")]
    )
    try:
        deadline = time.monotonic() + 8
        while not (tmp_path / "events").exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        assert (tmp_path / "events").exists()
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=5) == 0
        assert events(tmp_path) == [[1, "None", None], "term"]
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_unmanaged_host_or_missing_helper_blocks_activation(monkeypatch, tmp_path):
    monkeypatch.delenv("HEALTHOS_SUPERVISOR_FD", raising=False)
    unsupported = ManagedSupervisor.from_environment()
    with pytest.raises(RestartUnavailable, match="unsupported_runtime"):
        unsupported.probe()
    assert not unsupported.activation_supported(tmp_path / "missing", 23000)
    monkeypatch.setattr(unsupported, "probe", lambda: Boot(1, None, True))
    assert not unsupported.activation_supported(tmp_path / "missing", 23000)


def test_admitted_restart_retries_unhandled_term_before_original_deadline(tmp_path, monkeypatch):
    from app.cli import plugin_supervisor

    monkeypatch.setattr(plugin_supervisor, "STOP_TIMEOUT", 2)
    child = CHILD.replace(
        "def stopped(sig, frame):",
        "def stopped(sig, frame):\n"
        "    first = root / 'first-term'\n"
        "    if not first.exists():\n"
        "        first.touch()\n"
        "        return",
    )
    cmd = [sys.executable, "-c", child, str(tmp_path), str(OP), "restart"]
    assert supervise(cmd, tmp_path, compose=False, healthy=lambda: True) == 0
    assert (tmp_path / "first-term").exists()
    assert events(tmp_path) == [[1, "None", None], "term", [2, str(OP), None]]
