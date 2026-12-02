"""Exercise the deployed restart adapters with synthetic data and private transports."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]


def probe_services(image, owner, runtime, ui):
    import yaml

    shipped = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    client = ROOT / "tests/support/plugin_restart_browser_session.py"
    app = ROOT / "tests/support/plugin_restart_child.py"
    return {
        "postgres": {
            "image": shipped["postgres"]["image"],
            "environment": {
                "POSTGRES_PASSWORD": owner,
                "POSTGRES_USER": "health",
                "POSTGRES_DB": "health",
            },
            "healthcheck": {
                "test": ["CMD", "pg_isready", "-U", "health", "-d", "health"],
                "interval": "1s",
                "timeout": "2s",
                "retries": 25,
            },
        },
        "prepare": {
            "image": image,
            "pull_policy": "never",
            "restart": "no",
            "environment": {
                "APP_ENV": "test",
                "POSTGRES_APP_USER": "healthos_app",
                "POSTGRES_APP_PASSWORD": runtime,
                "DATABASE_URL": f"postgresql+asyncpg://health:{owner}@postgres/health",
            },
            "depends_on": {"postgres": {"condition": "service_healthy"}},
            "command": [
                "sh",
                "-ec",
                "alembic upgrade head && python -m scripts.provision_app_role",
            ],
        },
        "app": {
            "build": {"context": str(ROOT)},
            "image": image,
            "restart": shipped["app"]["restart"],
            "command": shipped["app"]["command"],
            "environment": {
                "APP_ENV": "test",
                "APP_HOST": "0.0.0.0",
                "APP_PORT": "8000",
                "APP_UI_TOKEN": ui,
                "DATABASE_URL": f"postgresql+asyncpg://healthos_app:{runtime}@postgres/health",
                "HEALTHOS_PLUGIN_STATE_DIR": "/var/lib/healthos/plugins/state",
            },
            "depends_on": {"prepare": {"condition": "service_completed_successfully"}},
            "read_only": True,
            "cap_drop": ["ALL"],
            "tmpfs": ["/tmp"],
            "volumes": [f"{app}:/app/app/main.py:ro", "state:/var/lib/healthos/plugins/state"],
        },
        "probe": {
            "image": image,
            "pull_policy": "never",
            "depends_on": ["app"],
            "restart": "no",
            "read_only": True,
            "cap_drop": ["ALL"],
            "tmpfs": ["/tmp"],
            "command": ["python", "/probe.py"],
            "environment": {"APP_UI_TOKEN": ui},
            "volumes": [f"{client}:/probe.py:ro"],
        },
    }


def adapters():
    project = f"healthos-restart-{uuid4().hex[:12]}"
    image = f"{project}:temporary"
    with tempfile.TemporaryDirectory(prefix=f".env.{project}-", dir=ROOT) as tmp:
        folder = Path(tmp)
        spec = folder / "compose.json"
        # Short-lived synthetic credentials. Only the prepare service gets the database owner.
        services = probe_services(image, *(secrets.token_urlsafe(36) for _ in range(3)))
        spec.write_text(
            json.dumps(
                {
                    "services": services,
                    "volumes": {"state": {}},
                    "networks": {"default": {"internal": True}},
                }
            )
        )
        spec.chmod(0o600)
        compose = ["docker", "compose", "-p", project, "-f", str(spec)]

        def run(*args, check=True):
            result = subprocess.run(
                [*compose, *args], check=False, capture_output=True, text=True, timeout=240
            )
            if check and result.returncode:
                # Compose failures may contain expanded environment values.
                raise RuntimeError(f"disposable Compose {args[0]} failed")
            return result

        def wait_client(marker):
            deadline = time.monotonic() + 65
            while time.monotonic() < deadline:
                log = run("logs", "--no-color", "probe").stdout
                if marker in log:
                    return
                if "Traceback" in log:
                    raise RuntimeError("synthetic HTTP client failed its checks")
                time.sleep(0.3)
            raise RuntimeError("timed out waiting for synthetic HTTP proof")

        try:
            run("build", "app")
            run("up", "-d", "--no-build")
            wait_client("PLANNED_TRANSFER_VERIFIED")
            identity = run("ps", "-q", "app").stdout.strip()
            count = subprocess.check_output(
                ["docker", "inspect", "-f", "{{.RestartCount}}", identity], text=True, timeout=15
            ).strip()
            assert int(count) == 1
            run("restart", "app")
            wait_client("ORDINARY_LOGIN_REQUIRED")
            print(
                "Compose PID 1 and PostgreSQL: one planned restart. Two connections reused "
                "the original login cookie, another login received 401, and an ordinary restart "
                "required both to log in again."
            )
        finally:
            run("down", "--volumes", "--remove-orphans", check=False)
            subprocess.run(
                ["docker", "image", "rm", image], capture_output=True, check=False, timeout=30
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--adapters", action="store_true", help="exercise the Compose adapter")
    group.add_argument("--systemd", action="store_true", help="run the native Linux systemd probe")
    group.add_argument(
        "--integrated",
        action="store_true",
        help="exercise Compose restart and the composed web app behind local TLS ingress",
    )
    args = parser.parse_args()
    if args.integrated:
        if not os.environ.get("DATABASE_URL"):
            parser.error("--integrated requires a disposable PostgreSQL DATABASE_URL")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "tests/support/plugin_ingress_host_probe.py",
                "tests/test_plugin_receiver_ingress.py",
                "tests/test_plugin_composition.py",
            ],
            cwd=ROOT,
            check=True,
            env=os.environ
            | {
                "HEALTHOS_TEST_BACKEND": "postgres",
                "HEALTHOS_REQUIRE_POSTGRES": "1",
                "HEALTHOS_REQUIRE_INGRESS_TOOLS": "1",
                "APP_ENV": "test",
            },
        )
        adapters()
    elif args.systemd:
        from plugin_systemd_probe import systemd

        systemd()
    else:
        adapters()
