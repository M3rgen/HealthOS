"""Run the native app unit's supervisor and hardening properties in a transient Linux service."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
OPERATION = "661cb082-90f9-4fb3-8e14-d15b685719fe"
# A synthetic child with the same interpreter entry point as the native service.
NATIVE_CHILD = """
import json, os, signal, time
from pathlib import Path
from uuid import UUID
from app.services.operations.plugin_restart import ManagedSupervisor

supervisor = ManagedSupervisor.from_environment()
boot = supervisor.probe()
assert os.getuid() != 0
events = Path(os.environ["HEALTHOS_PLUGIN_STATE_DIR"]) / "events"
def end(*_):
    raise SystemExit(0)
signal.signal(signal.SIGTERM, end)
with events.open("a") as stream:
    stream.write(json.dumps([boot.generation, str(boot.operation), os.getppid()])+"\\n")
if boot.generation == 1:
    supervisor.restart(UUID("661cb082-90f9-4fb3-8e14-d15b685719fe"), boot.generation)
if boot.generation == 2:
    raise SystemExit(5)
while True:
    time.sleep(0.2)
"""


def privileged(*args, check=True):
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    result = subprocess.run(
        [*prefix, *args], check=False, capture_output=True, text=True, timeout=35
    )
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or f"{args[0]} failed")
    return result


def systemd():
    uid = 65534
    unit = f"healthos-restart-probe-{uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix=unit, dir="/var/tmp") as directory:
        work = Path(directory)
        work.chmod(0o755)
        source = work / "source"
        state = work / "state"
        settings = work / "secrets"
        state.mkdir(mode=0o700)
        settings.mkdir(mode=0o700)
        privileged("chown", f"{uid}:{uid}", str(state), str(settings))
        modules = [
            *sorted((ROOT / "app/core").glob("plugin_*.py")),
            ROOT / "scripts/start_plugin_app.py",
            ROOT / "app/services/operations/plugin_restart.py",
            ROOT / "app/cli/plugin_development.py",
            ROOT / "app/cli/plugin_supervisor.py",
        ]
        for module in modules:
            dest = source / module.relative_to(ROOT)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(module, dest)
        binary = source / ".venv/bin/python"
        binary.parent.mkdir(parents=True)
        binary.symlink_to(sys.executable)
        (source / "uvicorn.py").write_text(NATIVE_CHILD)
        # Verify both complete unit definitions using the system's Python in this fixture.
        for name in ("healthos-app", "healthos-plugin-migrations"):
            definition = (ROOT / f"deploy/systemd/{name}.service").read_text()
            (work / f"{name}.service").write_text(
                definition.replace("/opt/healthos/.venv/bin/python", sys.executable)
            )
        privileged(
            "systemd-analyze",
            "verify",
            str(work / "healthos-app.service"),
            str(work / "healthos-plugin-migrations.service"),
        )
        properties = [
            "--property=TemporaryFileSystem=/opt /var/lib",
            f"--property=BindReadOnlyPaths={source}:/opt/healthos",
            f"--property=BindPaths={state}:/var/lib/healthos/plugins/state "
            f"{settings}:/var/lib/healthos/plugins/secrets",
        ]
        # The temporary unit uses the shipped service properties; private mounts supply its
        # normal absolute paths and numeric test identity. No installed app/unit is involved.
        definition = (ROOT / "deploy/systemd/healthos-app.service").read_text()
        executable = []
        for line in definition.splitlines():
            key, sep, value = line.partition("=")
            if not sep:
                continue
            if key == "ExecStart":
                executable = value.split()
            elif key == "Environment":
                properties.append("--setenv=" + value)
            elif key in {
                "Type",
                "WorkingDirectory",
                "StartLimitIntervalSec",
                "StartLimitBurst",
                "Restart",
                "RestartSec",
                "KillMode",
                "TimeoutStopSec",
                "UMask",
                "NoNewPrivileges",
                "PrivateTmp",
                "PrivateDevices",
                "ProtectHome",
                "ProtectSystem",
                "ReadWritePaths",
                "InaccessiblePaths",
                "CapabilityBoundingSet",
                "RestrictAddressFamilies",
                "RestrictSUIDSGID",
            }:
                properties.append("--property=" + line)
        try:
            privileged(
                "systemd-run",
                "--quiet",
                "--collect",
                f"--unit={unit}",
                f"--uid={uid}",
                f"--gid={uid}",
                *properties,
                "/usr/bin/env",
                *executable,
            )
            deadline = time.monotonic() + 35
            records = []
            while time.monotonic() < deadline:
                data = privileged("cat", str(state / "events"), check=False)
                if data.returncode == 0:
                    records = [json.loads(row) for row in data.stdout.splitlines() if row]
                    if len(records) >= 3:
                        break
                time.sleep(0.25)
            assert [row[:2] for row in records] == [[1, "None"], [2, OPERATION], [3, "None"]], (
                records
            )
            assert records[0][2] == records[1][2] != records[2][2]
            count = privileged("systemctl", "show", "--property=NRestarts", "--value", unit)
            assert int(count.stdout.strip()) == 1
            print(
                "Native systemd: planned child restart, one service recovery after failure, "
                "fresh ordinary boot and explicit stop under the shipped service restrictions."
            )
        finally:
            privileged("systemctl", "stop", unit, check=False)
            privileged("chown", "-R", f"{os.getuid()}:{os.getgid()}", str(state), str(settings))
