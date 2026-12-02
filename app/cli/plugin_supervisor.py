"""Single-child HealthOS supervisor for native service, CLI and Compose PID 1."""

from __future__ import annotations

import argparse
import fcntl
import http.client
import ipaddress
import json
import os
import select
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from uuid import UUID, uuid4

from app.cli.plugin_development import ServeRequest
from app.core.plugin_code import configured_directory
from app.core.plugin_paths import read_regular_file
from app.services.operations.plugin_restart import (
    CHANNEL_ENV,
    COMPOSE_POLICY_SECONDS,
    HANDOFF_SECONDS,
    Boot,
)

MAX_PLANNED_STARTS = 3
RESTART_INTERVAL = 60
STOP_TIMEOUT = 15
LEDGER = "supervisor.json"


class Ledger:
    """One writer across launches, with fsynced generation/operation state before PID 1 exits."""

    def __init__(self, directory: int) -> None:
        self.directory = directory
        try:
            raw = read_regular_file(Path(LEDGER), 2048, dir_fd=directory)
        except FileNotFoundError:
            self.state = {"generation": 0, "starts": [], "transfer": None}
        else:
            self.state = json.loads(raw)
            if (
                not isinstance(self.state, dict)
                or type(self.state.get("generation")) is not int
                or not 0 < self.state["generation"] < 2**63 - 1
                or not isinstance(self.state.get("starts"), list)
                or len(self.state["starts"]) > MAX_PLANNED_STARTS
            ):
                raise ValueError("supervisor_state_invalid")

    def save(self) -> None:
        name = f".supervisor-{uuid4().hex}"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(self.state, allow_nan=False).encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, LEDGER, src_dir_fd=self.directory, dst_dir_fd=self.directory)
            os.fsync(self.directory)
        finally:
            try:
                os.unlink(name, dir_fd=self.directory)
            except FileNotFoundError:
                pass

    def begin(self) -> Boot:
        self.state["generation"] += 1
        transfer = self.state.pop("transfer", None)
        self.state["transfer"] = None
        self.save()
        generation = self.state["generation"]
        if transfer:
            op, wall, mono, anchor_wall, anchor_mono = transfer
            wall_delta = time.time() - wall
            elapsed = time.monotonic() - mono
            if (
                0 <= wall_delta < HANDOFF_SECONDS
                and 0 <= elapsed < HANDOFF_SECONDS
                and abs(wall_delta - elapsed) <= 1
            ):
                return Boot(generation, UUID(op), False, anchor_wall, anchor_mono)
        return Boot(generation, None, False, time.time(), time.monotonic())

    def admit(self) -> bool:
        now = time.time()
        self.state["starts"] = [at for at in self.state["starts"] if now - at < RESTART_INTERVAL]
        if len(self.state["starts"]) >= MAX_PLANNED_STARTS:
            return False
        self.state["starts"].append(now)
        self.save()
        return True


@contextmanager
def locked_ledger(root: Path):
    with configured_directory(root) as directory:
        if os.fstat(directory).st_mode & 0o077:
            raise ValueError("supervisor_state_not_private")
        fd = os.open(
            "supervisor.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=directory,
        )
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("supervisor_lock_invalid")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield Ledger(directory)
        finally:
            os.close(fd)


def mark_safe_boot(enabled: bool, root: Path | None = None) -> None:
    """Persistent operator recovery switch, checked before the serving interpreter starts."""
    root = root or Path(
        os.environ.get("HEALTHOS_PLUGIN_STATE_DIR", "/var/lib/healthos/plugins/state")
    )
    with configured_directory(root) as directory:
        if enabled:
            try:
                marker = os.open(
                    "safe-mode", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory
                )
            except FileExistsError:
                pass
            else:
                os.close(marker)
        else:
            try:
                os.unlink("safe-mode", dir_fd=directory)
            except FileNotFoundError:
                pass
        os.fsync(directory)


def live(port: int) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        connection.request("GET", "/health/live")
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


class ServingChild:
    def __init__(self, ledger: Ledger, boot: Boot, ready: Callable[[], bool]) -> None:
        self.ledger = ledger
        self.boot = boot
        self.ready = ready
        self.operation: UUID | None = None
        self.deadline: float | None = None
        self.retry_term_at: float | None = None
        self.external_stop = False
        self.forced = False

    def message(self, channel: socket.socket) -> bool:
        packet = channel.recv(257)
        if len(packet) > 256 or not packet.isascii():
            return False
        fields = packet.decode("ascii").split()
        if len(fields) < 2 or len(fields[0]) != 24:
            return False
        nonce, *command = fields
        reply = "refused"
        if command == ["probe"]:
            b = self.boot
            ready = self.operation is None and not self.external_stop and self.ready()
            reply = f"ok {b.generation} {b.operation or '-'} {int(ready)} {b.wall} {b.monotonic}"
        elif command == ["shutdown-deadline"]:
            reply = f"ok {self.deadline or 0}"
        elif len(command) == 3 and command[:2] == ["restart", str(self.boot.generation)]:
            try:
                op = UUID(command[2])
            except ValueError:
                op = None
            if (
                op is not None
                and self.operation is None
                and not self.external_stop
                and self.ready()
                and self.ledger.admit()
            ):
                self.operation = op
                reply = "ok"
        channel.send(f"{nonce} {reply}".encode("ascii"))
        return reply == "ok"

    def run(self, command: Sequence[str], env: dict[str, str]) -> int:
        with _pair() as pair:
            parent, child = pair
            env = {**env, CHANNEL_ENV: str(child.fileno())}
            with subprocess.Popen(
                command, env=env, pass_fds=(child.fileno(),), start_new_session=True
            ) as process:
                child.close()

                def forward(signum: int, _frame: FrameType | None) -> None:
                    self.external_stop = True
                    self.stop(process, signum)

                previous = {
                    sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT)
                }
                try:
                    while (code := process.poll()) is None:
                        now = time.monotonic()
                        if self.deadline is not None and now >= self.deadline:
                            self.forced = True
                            self.stop(process, signal.SIGKILL)
                        elif self.retry_term_at is not None and now >= self.retry_term_at:
                            # The first TERM can reach the child as it returns from the
                            # control socket, before its main loop handles shutdown. Uvicorn
                            # treats a second TERM as graceful. Keep the original kill deadline.
                            self.retry_term_at = None
                            self.stop(process, signal.SIGTERM)
                        if select.select([parent], [], [], 0.1)[0] and self.message(parent):
                            self.stop(process, signal.SIGTERM)
                            self.retry_term_at = time.monotonic() + min(1.0, STOP_TIMEOUT / 2)
                    return code
                finally:
                    # Children may have spawned subprocesses in the managed process group.
                    self.stop(process, signal.SIGKILL)
                    for sig, handler in previous.items():
                        signal.signal(sig, handler)

    def stop(self, process: subprocess.Popen[bytes], signum: int) -> None:
        if self.deadline is None:
            self.deadline = time.monotonic() + STOP_TIMEOUT
        try:
            if signum == signal.SIGKILL:
                os.killpg(process.pid, signum)
            else:
                # The server owns the workers' STOP protocol through its lifespan.
                os.kill(process.pid, signum)
        except ProcessLookupError:
            pass


@contextmanager
def _pair():
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with parent, child:
        yield parent, child


def supervise(
    command: Sequence[str],
    root: Path,
    *,
    compose: bool,
    healthy: Callable[[], bool],
    env: dict[str, str] | None = None,
) -> int:
    started = time.monotonic()
    with locked_ledger(root) as ledger:
        while True:
            boot = ledger.begin()
            child_env = dict(os.environ if env is None else env)
            try:
                os.stat("safe-mode", dir_fd=ledger.directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                child_env["HEALTHOS_PLUGINS_SAFE_MODE"] = "1"
            if child_env.get("HEALTHOS_PLUGINS_SAFE_MODE", "").lower() in {
                "1",
                "true",
                "yes",
                "on",
            }:
                boot = Boot(boot.generation, None, False, boot.wall, boot.monotonic)
            child = ServingChild(
                ledger,
                boot,
                lambda: (
                    not compose
                    or (time.monotonic() - started >= COMPOSE_POLICY_SECONDS and healthy())
                ),
            )
            code = child.run(command, child_env)
            if child.forced:
                return 1
            if child.external_stop:
                return 0
            if child.operation is None or code not in (0, -signal.SIGTERM):
                return code if code >= 0 else 128 - code
            ledger.state["transfer"] = [
                str(child.operation),
                time.time(),
                time.monotonic(),
                boot.wall,
                boot.monotonic,
            ]
            ledger.save()
            if compose:
                # Docker's service restart policy owns the next container start.
                return 0


def launch(request: ServeRequest, *, compose: bool = False, state_root: Path | None = None) -> int:
    try:
        is_local = request.host == "localhost" or ipaddress.ip_address(request.host).is_loopback
    except ValueError:
        is_local = False
    if (
        not is_local and not (compose and request.host == "0.0.0.0")
    ) or not 1 <= request.port <= 65535:
        raise ValueError("loopback_required")
    if compose and os.getpid() != 1:
        raise ValueError("compose_pid1_required")
    env = dict(os.environ)
    if request.safe_mode:
        env["HEALTHOS_PLUGINS_SAFE_MODE"] = "1"
    if request.development_directory is not None:
        env["HEALTHOS_PLUGIN_DEV_DIR"] = str(request.development_directory)
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        request.host,
        "--port",
        str(request.port),
        "--no-access-log",
        "--no-proxy-headers",
        "--timeout-graceful-shutdown",
        "5",
    ]
    root = state_root or Path(
        env.get("HEALTHOS_PLUGIN_STATE_DIR", "/var/lib/healthos/plugins/state")
    )
    return supervise(command, root, compose=compose, healthy=lambda: live(request.port), env=env)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", action="store_true")
    args = parser.parse_args()
    try:
        return launch(
            ServeRequest(
                os.environ.get("APP_HOST", "127.0.0.1"),
                int(os.environ.get("APP_PORT", "8000")),
                False,
            ),
            compose=args.compose,
        )
    except (ValueError, OSError):
        print("supervisor_unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
