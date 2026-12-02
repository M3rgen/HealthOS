"""Verify the core Apple receiver in the isolated verify_compose.py project."""

from __future__ import annotations

import http.client
import json
import os
import tempfile
from pathlib import Path

from app.core.receiver_endpoints import APPLE_RECEIVER_PATH

MIB = 1024**2
GIB = 1024**3
MOUNTED_TOKEN = "/run/secrets/apple-receiver-token"

ROOT = Path(__file__).resolve().parents[1]
HOST_FILE = "APPLE_RECEIVER_TOKEN_HOST_FILE"
RECEIVER_SETTINGS = {
    "APPLE_RECEIVER_ENABLED": "true",
    "APPLE_RECEIVER_ENDPOINT_URI": "https://phone.example/webhooks/apple-health",
    "APPLE_RECEIVER_MAX_BODY_BYTES": str(3 * MIB),
    "APPLE_RECEIVER_REQUESTS_PER_MINUTE": "17",
}
IMPORT_LIMITS = {
    "APPLE_IMPORT_MAX_UPLOAD_BYTES": str(2 * GIB),
    "APPLE_IMPORT_MAX_UNCOMPRESSED": str(4 * GIB),
}
SYNTHETIC = RECEIVER_SETTINGS | IMPORT_LIMITS

WRITE_PRIVATE = """
import os, secrets, sys
p = "/stage/new"
with open(p, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
    out.write(secrets.token_hex(int(sys.argv[1])))
    os.fchown(out.fileno(), 10001, 10001)
os.replace(p, "/stage/receiver")
"""

CHECK_MOUNT = """
import errno, os, stat, sys
from pathlib import Path
from app.core.apple_receiver_token import read_receiver_token
from app.core.config import get_settings

settings = get_settings()
path = settings.apple_receiver_token_file
assert os.geteuid() == 10001 and path == Path("/run/secrets/apple-receiver-token")
assert settings.active_apple_receiver_endpoint == "https://phone.example/webhooks/apple-health"
assert settings.apple_receiver_max_body_bytes == 3*1024**2
assert settings.apple_receiver_requests_per_minute == 17
assert settings.apple_import_max_upload_bytes == 2*1024**3
assert settings.apple_import_max_uncompressed == 4*1024**3
assert "APPLE_RECEIVER_TOKEN_HOST_FILE" not in os.environ
try:
    with path.open("rb") as mounted:
        assert stat.S_IMODE(os.fstat(mounted.fileno()).st_mode) == 0o600
except OSError as exc:
    # A shared file mount can lose its old inode after an atomic host replacement.
    if sys.argv[1:] != ["48", "64"] or exc.errno not in (errno.ENOENT, errno.ESTALE):
        raise
    assert read_receiver_token(path) is None
    print("unavailable until remount")
else:
    token = read_receiver_token(path)
    assert token is not None and len(token) in {int(x) for x in sys.argv[1:]}
    print("previous" if len(token) == 48 else "rotated")
"""

CHECK_DEFAULT = """
from pathlib import Path
from app.core.config import get_settings

settings = get_settings()
assert not settings.apple_receiver_enabled
assert settings.active_apple_receiver_endpoint is None
assert settings.apple_receiver_token_file is None
assert not Path("/run/secrets/apple-receiver-token").exists()
"""


def check_resolved(model: dict, *, source: str | None, host_port: str) -> None:
    if not model["name"].startswith("healthos-smoke-"):
        raise RuntimeError("Apple receiver probe needs an isolated smoke project")
    for name, service in model["services"].items():
        mounts = [v for v in service.get("volumes", []) if v["target"] == MOUNTED_TOKEN]
        environment = service.get("environment", {})
        receiver = {k: v for k, v in environment.items() if k.startswith("APPLE_RECEIVER_")}
        if source is None or name != "app":
            if mounts or receiver:
                raise RuntimeError("unexpected Apple receiver mount or setting")
        elif (
            len(mounts) != 1
            or mounts[0].get("type") != "bind"
            or mounts[0].get("source") != source
            or not mounts[0].get("read_only")
            or mounts[0].get("bind", {}).get("create_host_path", False)
            or receiver != RECEIVER_SETTINGS | {"APPLE_RECEIVER_TOKEN_FILE": MOUNTED_TOKEN}
            or any(environment.get(key) != value for key, value in IMPORT_LIMITS.items())
        ):
            raise RuntimeError("incorrect resolved Apple receiver mount or settings")
    ports = model["services"]["app"].get("ports", [])
    if len(ports) != 1 or (
        ports[0].get("host_ip"),
        str(ports[0]["published"]),
        ports[0]["target"],
    ) != ("127.0.0.1", host_port, 8000):
        raise RuntimeError("app port must remain on loopback")


def check_public_auth(port: str, *, enabled: bool = False) -> None:
    client = http.client.HTTPConnection("127.0.0.1", int(port), timeout=5)
    try:
        client.request("POST", APPLE_RECEIVER_PATH, headers={"Host": "phone.example"})
        response = client.getresponse()
        response.read()
        if response.status not in ({401} if enabled else {400, 404}):
            raise RuntimeError("unexpected response from the Apple receiver")
    finally:
        client.close()


def run(*, env: dict[str, str], compose, docker) -> None:
    """Exercise a default app and an overlay in the smoke project; restore its original app."""

    def model(current):
        return json.loads(compose("config", "--format", "json", env=current, capture=True).stdout)

    def probe(current, script, *args):
        result = compose(
            "exec", "-T", "app", "python", "-c", script, *args, env=current, capture=True
        )
        return result.stdout.strip()

    def recreate(current):
        compose(
            "up",
            "-d",
            "--no-deps",
            "--force-recreate",
            "--wait",
            "--wait-timeout",
            "90",
            "app",
            env=current,
            capture=True,
        )

    port = str(env["APP_PORT"])
    check_resolved(model(env), source=None, host_port=port)
    probe(env, CHECK_DEFAULT)
    check_public_auth(port)
    image = compose("images", "--quiet", "app", env=env, capture=True).stdout.strip()
    if not image or "\n" in image:
        raise RuntimeError("ambiguous smoke app image")

    # The Docker VM already shares this checkout. Keep the synthetic secret outside
    # the image build context via the existing .env* exclusion.
    with tempfile.TemporaryDirectory(prefix=".env.compose-smoke-apple-", dir=ROOT) as temp:
        source = str(Path(temp) / "receiver")
        overlay = (
            env
            | SYNTHETIC
            | {
                HOST_FILE: source,
                "HEALTHOS_SOURCES": "apple",
                "COMPOSE_FILE": os.pathsep.join(
                    [env["COMPOSE_FILE"], str(ROOT / "docker-compose.apple.yml")]
                ),
            }
        )
        check_resolved(model(overlay), source=source, host_port=port)

        def write_token(size):
            docker(
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                "0:0",
                "--entrypoint",
                "python",
                "-v",
                f"{temp}:/stage",
                image,
                "-c",
                WRITE_PRIVATE,
                str(size),
                env=env,
                capture=True,
            )

        write_token(24)
        try:
            recreate(overlay)
            probe(overlay, CHECK_MOUNT, "48")
            check_public_auth(port, enabled=True)
            write_token(32)  # atomic host replacement; some file binds retain the old inode
            visible = probe(overlay, CHECK_MOUNT, "48", "64")
            recreate(overlay)
            probe(overlay, CHECK_MOUNT, "64")
            check_public_auth(port, enabled=True)
            print("Apple receiver rotation before recreate:", visible)
        finally:
            recreate(env)
        probe(env, CHECK_DEFAULT)
        check_public_auth(port)
