"""Build and enroll generated releases for the managed-worker lifecycle tests."""

import os
from copy import deepcopy

from test_plugin_state import (
    ACTOR,
    PLUGIN,
    activate_release,
    catalog_document,
    manifest_toml,
    snapshot_for,
)

from app.core.plugin_code import tree_inventory
from app.core.plugin_types import (
    ActorId,
    ArchiveDigest,
    CandidateIdentity,
    ManifestDigest,
    PluginId,
)
from app.services.operations.plugin_state import ActivationRequest, DatabaseCatalogStore, digest
from scripts.plugin_migration_worker import publish

OTHER = "example.second"
PRIVATE = "synthetic-confidential-callback-detail"
SOURCE = """
import asyncio
import os
import sys
import threading

def notify(path, value):
    if path:
        with open(path, "wb") as stream:
            stream.write(value)

def setup(ctx):
    async def status(call):
        return {
            "pid": os.getpid(),
            "heavy_modules": any(name in sys.modules for name in (
                "app.main", "app.db.session", "sqlalchemy", "alembic", "fastapi",
            )),
            "database_environment": "DATABASE_URL" in os.environ,
        }

    async def fail(call):
        action = call.path["action"]
        if action == "ordinary":
            raise RuntimeError(PRIVATE)
        notify(ENTERED, b"call")
        if action == "exit":
            os._exit(39)
        if action == "cpu":
            while True:
                pass
        if action == "work":
            await ctx.work.run(threading.Event().wait)
        if action == "memory":
            held = []
            while True:
                held.append(bytearray(8 * 1024 * 1024))
        if action == "cancel":
            try:
                await asyncio.Event().wait()
            finally:
                notify(CANCELLED, b"cancelled")

    async def refresh(call):
        return None

    async def event(call, notice):
        return None

    ctx.routes.add("GET", "/status", status)
    ctx.routes.add("GET", "/fault/{action}", fail)
    ctx.jobs.add("refresh", refresh, interval_seconds=600)
    ctx.events.subscribe("sync.completed", event)

    class Hooks:
        async def start(self):
            notify(STARTED, b"start")
            if BLOCKED_START:
                await asyncio.Event().wait()
            if RESUME:
                def wait():
                    with open(RESUME, "rb") as stream:
                        stream.read(1)
                await asyncio.to_thread(wait)
            if REFUSE_START:
                raise RuntimeError(PRIVATE)

        async def stop(self):
            notify(STOPPED, b"stop")
            if BLOCKED_STOP:
                await asyncio.Event().wait()

    return Hooks()
"""


def source(**changes):
    values = dict(
        PRIVATE=PRIVATE,
        ENTERED=None,
        STARTED=None,
        STOPPED=None,
        CANCELLED=None,
        RESUME=None,
        BLOCKED_START=False,
        REFUSE_START=False,
        BLOCKED_STOP=False,
    )
    values.update(changes)
    return "".join(f"{key} = {value!r}\n" for key, value in values.items()) + SOURCE


def manifest(release, owner):
    return (
        manifest_toml(release)
        .split(b"[settings_schema]")[0]
        .replace(b'["webhooks"]', b'["routes","jobs"]')
        .replace(b"secrets = true", b"secrets = false")
        .replace(b'healthos_min = "0.3.0"', b'healthos_min = "0.2.0"')
        .replace(PLUGIN.encode(), owner.encode())
    )


def catalog_entries():
    doc, now = catalog_document()
    first = doc["plugins"][0]
    second = deepcopy(first)
    repository = "https://github.com/example/synthetic-second"
    second.update(id=OTHER, repository=repository, security_status=[])
    second["publisher"] = dict(owner_id=17, repository_id=43, repository=repository)
    second["releases"] = [second["releases"][0]]
    second["releases"][0].update(
        publisher=second["publisher"],
        sha256="e" * 64,
        commit="a" * 40,
    )
    for entry in (first, second):
        release = entry["releases"][0]
        release["migrations"] = []
        release["compatibility"]["healthos_min"] = "0.2.0"
    doc["plugins"].append(second)
    return doc, now


def request_for(snapshot, owner, release, raw, *, action="install", key=None):
    identity = CandidateIdentity(
        ActorId(ACTOR),
        "synthetic-lifecycle",
        snapshot.registry,
        snapshot.generation,
        snapshot.digest,
        PluginId(owner),
        release["version"],
        release["commit"],
        ArchiveDigest(release["sha256"]),
        ManifestDigest(digest(raw)),
    )
    return ActivationRequest(
        owner,
        action,
        ACTOR,
        "operator",
        key or ("initial-" + owner),
        "f" * 64,
        identity,
    )


def write_release(app, root, release, raw, text):
    code = root / "code"
    code.mkdir(mode=0o755, exist_ok=True)
    candidate = root / ("source-" + release["sha256"])
    package = candidate / "daily_plugin"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(text)
    (candidate / "healthos-plugin.toml").write_bytes(raw)
    for filename in ("LICENSE", "README.md", "PROVENANCE.md"):
        (candidate / filename).write_text("Generated lifecycle fixture")
    publish(code, candidate, release["sha256"], tree_inventory(candidate, seal=True))
    if os.geteuid() == 0:
        uid = app.state.settings.healthos_plugin_helper_uid
        for path in (code, *code.rglob("*")):
            os.chown(path, uid, -1)


async def install_pair(app, root, *, first, second):
    host = app.state.runtime.plugins
    (root / "state").mkdir(mode=0o700)
    doc, now = catalog_entries()
    snapshot, data = snapshot_for(doc, now)
    await DatabaseCatalogStore(host.sessions).accept(snapshot, data, previous=None)
    for entry, text in zip(doc["plugins"], (first, second), strict=True):
        owner, release = entry["id"], entry["releases"][0]
        raw = manifest(release, owner)
        write_release(app, root, release, raw, text)
        request = request_for(snapshot, owner, release, raw)
        await activate_release(host.lifecycle.state, request, release, raw, boot=1)
    return snapshot, doc
