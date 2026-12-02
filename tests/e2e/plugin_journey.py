"""Run the dashboard plugin journey against a disposable instance of the shipped Compose stack.

From the checkout run `uv run --frozen --extra dev python tests/e2e/plugin_journey.py`.
The test creates its own catalog, PostgreSQL volume, helper and restricted web role.
Requires Docker Compose, Node and Playwright Chromium. No operator .env is loaded.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from run_journey import ROOT, free_port

PLUGIN = "example.daily"
MODULE = """export function mount(root, host) {
  const card = root.ownerDocument.createElement('p');
  card.dataset.journeyCard = host.slot;
  card.textContent = host.t('title');
  host.storage.setItem('visited', host.slot);
  root.append(card);
  return () => card.remove();
}
"""
BACKEND = """def setup(ctx):
    async def webhook(call, body):
        return dict(status="complete", records=1, new=0, rows=0, skipped=0, invalid=0)

    async def receive(call, chunks, operation):
        data = b"".join([chunk async for chunk in chunks])
        async with call.archive.batch() as batch:
            record = dict(key="journey", kind="synthetic", body={"size":len(data)})
            await batch.append_records([record])
        return dict(status="complete", records=1, new=1, rows=0, skipped=0, invalid=0)

    ctx.imports.add("file", receive, media_types=["application/octet-stream"],
                    max_upload_bytes=1024, max_uncompressed_bytes=1024)
    ctx.webhooks.add("daily", webhook, secret="receiver_token", max_body_bytes=33554432,
                     requests_per_minute=30)
"""
FRONTEND = b"""
[frontend]
module = "frontend/main.js"
styles = ["frontend/card.css"]
slots = ["overview.card", "plugin.page"]
strings = { tr = "locales/tr.json", en = "locales/en.json" }
assets = []
"""


def catalog(folder: Path) -> str:
    from tests.test_plugin_api import MANIFEST
    from tests.test_plugin_archives import archive_bytes, local_catalog, member

    manifest = (
        MANIFEST.replace(b'["webhooks"]', b'["webhooks","imports","frontend"]')
        .replace(b'health_data = "read"', b'health_data = "write"')
        .replace(b'healthos_min = "0.3.0"', b'healthos_min = "0.2.5.1"')
        + """
[settings_schema.properties.receiver_enabled]
type = "boolean"
default = true
x-labels = { tr = "Alıcı açık", en = "Receiver enabled" }
[settings_schema.properties.receiver_endpoint_uri]
type = "string"
maxLength = 512
default = "https://receiver.example/webhooks/example-daily"
x-labels = { tr = "Alıcı adresi", en = "Receiver endpoint" }
""".encode()
        + FRONTEND
    )
    files = {
        "frontend/main.js": MODULE,
        "frontend/card.css": "[data-journey-card]{color:inherit}",
        "locales/en.json": '{"title":"Journey card"}',
        "locales/tr.json": '{"title":"Yolculuk kartı"}',
    }
    raw = archive_bytes(
        *(member("repository/" + path, data.encode()) for path, data in files.items()),
        manifest=manifest,
        entrypoint=BACKEND.encode(),
    )
    _, release, _ = local_catalog(folder, raw)
    path = folder / "registry/index.json"
    document = json.loads(path.read_bytes())
    release["compatibility"]["healthos_min"] = "0.2.5.1"
    document["generated_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    document["plugins"][0]["releases"] = [release]
    path.write_text(json.dumps(document))
    return release["sha256"]


def exercise(work: Path) -> None:
    from app.services.operations.plugin_restart import COMPOSE_POLICY_SECONDS

    digest = catalog(work)
    project = "healthos-journey-" + uuid4().hex[:12]
    env = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "HOME", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"}
    }
    env.update(
        COMPOSE_PROJECT_NAME=project,
        APP_UI_TOKEN=secrets.token_urlsafe(36),
        POSTGRES_PASSWORD=secrets.token_urlsafe(36),
        POSTGRES_APP_USER="healthos_app",
        POSTGRES_APP_PASSWORD=secrets.token_urlsafe(36),
        HEALTHOS_SOURCES="none",
        HEALTHOS_PLUGIN_REGISTRY="/registry",
        BACKUP_STATUS_HOST_DIR=str(work / "status"),
        WATCHDOG_ENABLED="false",
        RECONCILIATION_ENABLED="false",
        IDENTITY_RECONCILE_ENABLED="false",
    )
    (work / "status").mkdir()
    mount = {"volumes": [f"{work}/registry:/registry:ro"]}
    override = work / "compose.json"
    override.write_text(json.dumps({"services": {"app": mount, "plugin-migrations": mount}}))
    command = [
        "docker",
        "compose",
        "--env-file",
        os.devnull,
        "-p",
        project,
        "-f",
        str(ROOT / "docker-compose.yml"),
        "-f",
        str(override),
    ]

    def compose(*args: str, check: bool = True) -> str:
        result = subprocess.run(
            [*command, *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=600
        )
        if check and result.returncode:
            message = result.stderr
            if args[0] == "up":
                message += compose(
                    "logs", "--tail", "8", "app", "migrate", "plugin-migrations", check=False
                )
            for key in ("POSTGRES_PASSWORD", "POSTGRES_APP_PASSWORD", "APP_UI_TOKEN"):
                message = message.replace(env[key], "[redacted]")
            raise RuntimeError(f"Disposable Compose step failed: {args[0]}\n{message[-2500:]}")
        return result.stdout.strip()

    try:
        compose("build", "app")
        # A Docker-assigned ephemeral port can change across PID 1 restarts. Keep the
        # original browser origin for this stack, including its host-only session cookie.
        port = str(free_port())
        env["APP_PORT"] = port
        compose("up", "-d", "--wait", "--wait-timeout", "120", "--no-build", "app")
        assert compose("port", "app", "8000") == "127.0.0.1:" + port
        subprocess.run(
            ["node", str(Path(__file__).with_suffix(".cjs"))],
            check=True,
            cwd=ROOT / "frontend",
            env={
                **{k: v for k, v in env.items() if k in {"PATH", "HOME", "TMPDIR"}},
                "HEALTHOS_JOURNEY_URL": f"http://healthos.localhost:{port}",
                "HEALTHOS_JOURNEY_TOKEN": env["APP_UI_TOKEN"],
                "HEALTHOS_JOURNEY_DIGEST": digest,
                "HEALTHOS_JOURNEY_POLICY_MS": str(1000 * COMPOSE_POLICY_SECONDS),
            },
            timeout=400,
        )
        statements = (
            "SELECT state FROM installed_plugins WHERE id='example.daily';"
            "SELECT count(*) FROM plugin_operations WHERE plugin_id='example.daily' "
            "AND action='install' AND status='succeeded';"
            "SELECT body->>'size' FROM plugin_records WHERE plugin_id='example.daily' "
            "AND source_key='journey' AND kind='synthetic';"
            "SELECT count(*) FROM manual_measurements WHERE value=70;"
        )
        stored = compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "health",
            "-d",
            "health",
            "-c",
            statements,
        )
        assert stored.splitlines() == ["removed", "1", "5", "1"], "Retained archive mismatch"
        print("PostgreSQL retained the plugin record and the original measurement after removal.")
    finally:
        compose("down", "--volumes", "--remove-orphans")
        subprocess.run(
            ["docker", "image", "rm", project + "-app:latest"],
            env=env,
            check=False,
            capture_output=True,
            timeout=30,
        )


if __name__ == "__main__":
    sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
    # Docker Desktop/Colima must be able to read the bind-mounted catalog under the checkout.
    with tempfile.TemporaryDirectory(prefix=".env.plugin-journey-", dir=ROOT) as directory:
        exercise(Path(directory))
