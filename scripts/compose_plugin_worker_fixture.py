"""Generate the smoke stack's offline marketplace artifact from the API-1 starter."""

import hashlib
import io
import json
import tarfile
from datetime import UTC, datetime
from pathlib import Path

OWNER = "example.worker-smoke"
VERSION = "0.1.0"
REGISTRY = "/run/healthos-worker-smoke-registry"
JOURNAL = "/var/lib/healthos/plugins/state/compose-worker-smoke.jsonl"

BACKEND = """
import json
import os
import resource
import sys
from pathlib import Path

JOURNAL = Path(__JOURNAL__)


def record(event):
    # A single append also detects a transient import or an import in the web process.
    with JOURNAL.open("a", encoding="ascii") as output:
        output.write(json.dumps([event, os.getpid(), os.getppid()]) + "\\n")


record("import")


def oom_diagnostic():
    # The worker reports this in ACCEPT, but the public API does not expose it.
    # Read the already-computed bootstrap result without importing host internals.
    frame = sys._getframe()
    while frame is not None:
        if (frame.f_code.co_name == "worker_main"
                and frame.f_globals.get("__name__") == "app.services.operations.plugin_process"):
            return frame.f_locals["limits"]["diagnostic"]
        frame = frame.f_back
    return "unobserved"


async def probe(call):
    try:
        oom = int(Path("/proc/self/oom_score_adj").read_text(encoding="ascii"))
    except (OSError, ValueError):
        oom = None
    return {
        "pid": os.getpid(), "parent": os.getppid(), "uid": os.getuid(), "euid": os.geteuid(),
        "address_space": list(resource.getrlimit(resource.RLIMIT_AS)),
        "files": list(resource.getrlimit(resource.RLIMIT_NOFILE)),
        "core": list(resource.getrlimit(resource.RLIMIT_CORE)),
        "nice": os.getpriority(os.PRIO_PROCESS, 0), "oom": oom,
        "oom_diagnostic": oom_diagnostic(),
    }


async def exceed_address_space(call):
    soft, _ = resource.getrlimit(resource.RLIMIT_AS)
    if not 0 < soft <= 768 * 1024**2:
        return {"valid_limit": False}
    # The one allocation exceeds the entire AS limit. It fails before touching that memory.
    return {"allocated": len(bytearray(soft + 1))}


class Hooks:
    async def start(self):
        pass

    async def stop(self):
        record("stop")


def setup(ctx):
    ctx.routes.add("GET", "/probe", probe)
    ctx.routes.add("POST", "/exceed-address-space", exceed_address_space)
    return Hooks()
""".replace("__JOURNAL__", repr(JOURNAL))


def write_registry(root: Path) -> None:
    # Keep application imports out of the in-container /proc probe's startup.
    from app.cli.plugin_author_template import project_files
    from app.cli.plugin_authoring import check_index
    from app.core.plugin_manifest import read_manifest

    repository = "https://github.com/example/healthos-worker-smoke"
    files = project_files(OWNER, repository)
    manifest = read_manifest(files["healthos-plugin.toml"].encode())
    module = manifest["entrypoint"].split(":")[0]
    files[module + "/__init__.py"] = BACKEND
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz", format=tarfile.USTAR_FORMAT) as archive:
        for name, content in files.items():
            payload = content.encode()
            entry = tarfile.TarInfo("release/" + name)
            entry.size = len(payload)
            archive.addfile(entry, io.BytesIO(payload))
    raw = output.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    archives = root / "archives"
    archives.mkdir(parents=True)
    publisher = {"owner_id": 1, "repository_id": 2, "repository": repository}
    release = {
        "version": VERSION,
        "tag": "v" + VERSION,
        "commit": "0" * 40,
        "sha256": digest,
        "publisher": publisher,
        "migrations": [],
        "compatibility": manifest["compatibility"],
    }
    entry = {key: manifest[key] for key in ("id", "name", "description", "repository")}
    entry.update(publisher=publisher, listed=True, security_status=[], releases=[release])
    index = root / "index.json"
    index.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "generation": 1,
                "plugins": [entry],
            }
        ),
        encoding="utf-8",
    )
    archive_file = archives / f"{digest}.tar.gz"
    archive_file.write_bytes(raw)
    for path in (root, archives):
        path.chmod(0o755)
    for path in (index, archive_file):
        path.chmod(0o644)
    check_index(index)


def prepare(root: Path) -> Path:
    root.mkdir(mode=0o755, exist_ok=True)
    root.chmod(0o755)  # The app and migration helper have different, unprivileged UIDs.
    registry = root / "worker-registry"
    write_registry(registry)
    volume = {"type": "bind", "source": str(registry), "target": REGISTRY, "read_only": True}
    override = root / "worker-registry.yml"
    override.write_text(
        json.dumps(
            {
                "services": {name: {"volumes": [volume]} for name in ("app", "plugin-migrations")},
            }
        ),
        encoding="utf-8",
    )
    return override
