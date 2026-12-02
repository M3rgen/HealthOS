"""Supervisor ledger, control messages and launch guards, exercised in this process."""

import http.server
import json
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from uuid import UUID

import pytest
from test_plugin_restart import CHILD, OP, command, events

from app.cli import plugin_supervisor
from app.cli.plugin_development import ServeRequest
from app.cli.plugin_supervisor import (
    LEDGER,
    MAX_PLANNED_STARTS,
    ServingChild,
    launch,
    live,
    locked_ledger,
    mark_safe_boot,
    supervise,
)
from app.services.operations.plugin_restart import Boot

NONCE = "n" * 24


def private_root(tmp_path: Path) -> Path:
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


def write_ledger(root: Path, state) -> None:
    path = root / LEDGER
    path.write_text(json.dumps(state))
    path.chmod(0o600)


@pytest.mark.parametrize(
    "state",
    [
        [],
        {"generation": 0, "starts": []},
        {"generation": True, "starts": []},
        {"generation": 1, "starts": {}},
        {"generation": 1, "starts": [0, 1, 2, 3]},
    ],
    ids=["list", "zero", "boolean", "starts-object", "too-many-starts"],
)
def test_invalid_ledger_refuses_to_start(tmp_path, state):
    root = private_root(tmp_path)
    write_ledger(root, state)
    with pytest.raises(ValueError, match="^supervisor_state_invalid$"):
        with locked_ledger(root):
            pytest.fail("invalid ledger was accepted")


def test_ledger_root_must_be_private(tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    root.chmod(0o750)
    with pytest.raises(ValueError, match="^supervisor_state_not_private$"):
        with locked_ledger(root):
            pytest.fail("shared ledger root was accepted")


def test_ledger_lock_must_be_a_regular_file(tmp_path):
    root = private_root(tmp_path)
    os.mkfifo(root / "supervisor.lock", 0o600)
    with pytest.raises(ValueError, match="^supervisor_lock_invalid$"):
        with locked_ledger(root):
            pytest.fail("special lock file was accepted")


def test_recent_transfer_carries_operation_and_original_anchor(tmp_path):
    root = private_root(tmp_path)
    write_ledger(
        root,
        {
            "generation": 4,
            "starts": [],
            "transfer": [str(OP), time.time(), time.monotonic(), 1000.0, 50.0],
        },
    )
    with locked_ledger(root) as ledger:
        boot = ledger.begin()
    assert boot == Boot(5, OP, False, 1000.0, 50.0)
    saved = json.loads((root / LEDGER).read_text())
    assert saved["generation"] == 5 and saved["transfer"] is None


def test_stale_transfer_starts_without_operation(tmp_path):
    root = private_root(tmp_path)
    write_ledger(
        root,
        {
            "generation": 1,
            "starts": [],
            "transfer": [str(OP), time.time() - 3600, time.monotonic() - 3600, 1.0, 1.0],
        },
    )
    with locked_ledger(root) as ledger:
        boot = ledger.begin()
    assert boot.generation == 2 and boot.operation is None and boot.wall != 1.0


def test_planned_starts_are_limited_per_interval(tmp_path):
    root = private_root(tmp_path)
    with locked_ledger(root) as ledger:
        assert all(ledger.admit() for _ in range(MAX_PLANNED_STARTS))
        assert not ledger.admit()
        ledger.state["starts"] = [time.time() - 3600] * MAX_PLANNED_STARTS
        assert ledger.admit()
    assert len(json.loads((root / LEDGER).read_text())["starts"]) == 1


def test_safe_mode_switch_is_idempotent(tmp_path):
    root = private_root(tmp_path)
    mark_safe_boot(True, root)
    mark_safe_boot(True, root)
    assert (root / "safe-mode").exists()
    mark_safe_boot(False, root)
    mark_safe_boot(False, root)
    assert not (root / "safe-mode").exists()


def test_safe_mode_switch_uses_configured_state_directory(tmp_path, monkeypatch):
    root = private_root(tmp_path)
    monkeypatch.setenv("HEALTHOS_PLUGIN_STATE_DIR", str(root))
    mark_safe_boot(True)
    assert (root / "safe-mode").exists()


def test_liveness_probe_reports_refused_and_healthy_servers():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    assert live(closed) is False

    class Live(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/health/live" else 404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Live)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert live(server.server_address[1]) is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


class MemoryLedger:
    def __init__(self, admitted=True):
        self.admitted = admitted

    def admit(self):
        return self.admitted


def exchange(child, packet):
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with left, right:
        right.send(packet)
        accepted = child.message(left)
        right.setblocking(False)
        try:
            reply = right.recv(512).decode()
        except BlockingIOError:
            reply = None
    return accepted, reply


@pytest.mark.parametrize(
    "packet",
    [b"x" * 257, "é".encode() * 4, b"short probe", NONCE.encode()],
    ids=["oversized", "non-ascii", "short-nonce", "no-command"],
)
def test_malformed_control_packets_get_no_reply(packet):
    child = ServingChild(MemoryLedger(), Boot(3, None, False, 1.0, 2.0), lambda: True)
    assert exchange(child, packet) == (False, None)


def test_probe_and_deadline_replies_describe_boot_without_stopping_child():
    child = ServingChild(MemoryLedger(), Boot(3, None, False, 1.5, 2.5), lambda: True)
    assert exchange(child, f"{NONCE} probe".encode()) == (False, f"{NONCE} ok 3 - 1 1.5 2.5")
    assert exchange(child, f"{NONCE} shutdown-deadline".encode()) == (False, f"{NONCE} ok 0")
    child.deadline = 12.5
    assert exchange(child, f"{NONCE} shutdown-deadline".encode())[1] == f"{NONCE} ok 12.5"
    child.external_stop = True
    assert exchange(child, f"{NONCE} probe".encode())[1] == f"{NONCE} ok 3 - 0 1.5 2.5"


@pytest.mark.parametrize(
    ("generation", "operation", "ready", "admitted"),
    [
        ("3", "not-a-uuid", True, True),
        ("2", str(OP), True, True),
        ("3", str(OP), False, True),
        ("3", str(OP), True, False),
    ],
    ids=["bad-uuid", "other-generation", "not-ready", "start-limit"],
)
def test_restart_requests_are_refused_unless_admitted(generation, operation, ready, admitted):
    child = ServingChild(MemoryLedger(admitted), Boot(3, None, False, 1.0, 2.0), lambda: ready)
    packet = f"{NONCE} restart {generation} {operation}".encode()
    assert exchange(child, packet) == (False, f"{NONCE} refused")
    assert child.operation is None


def test_admitted_restart_records_operation_once():
    child = ServingChild(MemoryLedger(), Boot(3, None, False, 1.0, 2.0), lambda: True)
    packet = f"{NONCE} restart 3 {OP}".encode()
    assert exchange(child, packet) == (True, f"{NONCE} ok")
    assert child.operation == OP
    assert exchange(child, packet) == (False, f"{NONCE} refused")


def test_child_ignoring_stop_is_killed_and_reported_forced(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin_supervisor, "STOP_TIMEOUT", 0.3)
    stubborn = CHILD.replace("def stopped(sig, frame):", "def stopped(sig, frame):\n    return")
    cmd = [sys.executable, "-c", stubborn, str(tmp_path), str(OP), "restart"]
    assert supervise(cmd, tmp_path, compose=False, healthy=lambda: True) == 1
    assert events(tmp_path) == [[1, "None", None]]


def test_compose_restart_records_transfer_for_container_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin_supervisor, "COMPOSE_POLICY_SECONDS", 0)
    assert (
        supervise(command(tmp_path, "restart"), tmp_path, compose=True, healthy=lambda: True) == 0
    )
    assert events(tmp_path) == [[1, "None", None], "term"]
    transfer = json.loads((tmp_path / LEDGER).read_text())["transfer"]
    assert UUID(transfer[0]) == OP


def test_compose_refuses_restart_until_healthy(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin_supervisor, "COMPOSE_POLICY_SECONDS", 0)
    assert (
        supervise(command(tmp_path, "restart"), tmp_path, compose=True, healthy=lambda: False) == 1
    )
    assert json.loads((tmp_path / LEDGER).read_text())["transfer"] is None


def test_external_stop_is_forwarded_and_exits_cleanly(tmp_path):
    started = tmp_path / "events"

    def stop_when_started():
        deadline = time.monotonic() + 8
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if started.exists():
            os.kill(os.getpid(), signal.SIGTERM)

    previous = signal.getsignal(signal.SIGTERM)
    timer = threading.Thread(target=stop_when_started, daemon=True)
    timer.start()
    try:
        code = supervise(command(tmp_path, "wait"), tmp_path, compose=False, healthy=lambda: True)
    finally:
        timer.join(10)
    assert code == 0
    assert events(tmp_path) == [[1, "None", None], "term"]
    assert signal.getsignal(signal.SIGTERM) == previous


@pytest.mark.parametrize(
    ("request_", "compose", "code"),
    [
        (ServeRequest("192.0.2.10", 8000, False), False, "loopback_required"),
        (ServeRequest("example.invalid", 8000, False), False, "loopback_required"),
        (ServeRequest("127.0.0.1", 0, False), False, "loopback_required"),
        (ServeRequest("0.0.0.0", 8000, False), False, "loopback_required"),
        (ServeRequest("0.0.0.0", 8000, False), True, "compose_pid1_required"),
    ],
)
def test_launch_refuses_public_binding_and_compose_outside_pid1(request_, compose, code):
    with pytest.raises(ValueError, match=f"^{code}$"):
        launch(request_, compose=compose)


def test_launch_runs_loopback_uvicorn_with_requested_modes(tmp_path, monkeypatch):
    calls = []

    def capture(command, root, *, compose, healthy, env):
        calls.append((command, root, compose, env))
        return 0

    monkeypatch.setattr(plugin_supervisor, "supervise", capture)
    development = tmp_path / "development"
    request = ServeRequest("localhost", 8123, True, development)
    assert launch(request, state_root=tmp_path) == 0
    [(cmd, root, compose, env)] = calls
    assert cmd[1:4] == ["-m", "uvicorn", "app.main:app"]
    assert cmd[cmd.index("--host") + 1] == "localhost"
    assert cmd[cmd.index("--port") + 1] == "8123"
    assert root == tmp_path and compose is False
    assert env["HEALTHOS_PLUGINS_SAFE_MODE"] == "1"
    assert env["HEALTHOS_PLUGIN_DEV_DIR"] == str(development)


def test_main_reports_unavailable_supervisor_without_details(monkeypatch, capsys):
    def refuse(request, *, compose):
        assert (request.host, request.port, compose) == ("127.0.0.1", 8124, True)
        raise OSError("synthetic private detail")

    monkeypatch.setattr(plugin_supervisor, "launch", refuse)
    monkeypatch.setattr(sys, "argv", ["supervisor", "--compose"])
    monkeypatch.setenv("APP_HOST", "127.0.0.1")
    monkeypatch.setenv("APP_PORT", "8124")
    assert plugin_supervisor.main() == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == "supervisor_unavailable"
    assert "synthetic" not in captured.err + captured.out
