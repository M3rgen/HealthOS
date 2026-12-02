"""Local migration helper consent, authenticated framing and immutable publication."""

import hashlib
import json
import os
import socket
import tempfile
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread

import pytest
from support.plugin_migration_bundle import CREATE, revision
from test_plugin_archives import DEFAULT_ENTRYPOINT, MANIFEST, archive_bytes, local_catalog, member
from test_plugin_catalog import encoded
from test_plugin_models import OPERATION_ID, OWNER

from app.core.plugin_manifest import read_manifest
from scripts import plugin_migration_protocol as protocol
from scripts import plugin_migration_runner as runner
from scripts import plugin_migration_worker as worker


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def prepare(tmp_path, *, with_migration=False, entrypoint=DEFAULT_ENTRYPOINT):
    manifest = MANIFEST
    files, migrations = [], []
    if with_migration:
        manifest += b'\n[migrations]\ndirectory = "versions"\nhead = "p1"\n'
        path, data = "versions/daily.py", revision("p1", ddl=CREATE).encode()
        files.append(member("repository/" + path, data))
        migrations.append({"path": path, "sha256": sha(data)})
    archive = archive_bytes(*files, manifest=manifest, entrypoint=entrypoint)
    catalog, release, artifact = local_catalog(tmp_path, archive)
    release["migrations"] = migrations
    root = artifact.parent.parent
    index = root / "index.json"
    now = datetime.now(UTC).replace(microsecond=0)
    document = json.loads(index.read_bytes())
    document["generated_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    document["plugins"][0]["releases"][0] = release
    raw = encoded(document)
    index.write_bytes(raw)
    candidate = dict(
        registry=catalog.origin,
        session_hash="a" * 64,
        snapshot_generation=document["generation"],
        snapshot_digest=sha(raw),
        archive_digest=sha(archive),
        manifest_digest=sha(manifest),
        version=release["version"],
        commit=release["commit"],
    )
    request = protocol.MigrationRequest(
        OPERATION_ID, OWNER, sha(archive), sha(manifest), "p1" if with_migration else None, 1, 2, 1
    )
    row = dict(
        candidate=candidate,
        slot_candidate=candidate | {"before_state": "disabled", "before_pointer": None},
        enrolled=catalog.origin,
        action="install",
        repository=release["publisher"]["repository"],
        tag=release["tag"],
        commit=release["commit"],
        publisher=release["publisher"],
        migrations=release["migrations"],
        archive_sha256=sha(archive),
        manifest_sha256=sha(manifest),
        manifest=read_manifest(manifest, release=release, plugin_id=OWNER),
        manifest_bytes=manifest,
        generation=document["generation"],
        digest=sha(raw),
        generated_at=now,
        verified_at=now,
        raw=raw,
    )
    code_root = tmp_path / "code"
    code_root.mkdir(mode=0o755)
    config = worker.HelperConfig(str(root), code_root, tmp_path / "credential", "runtime")
    return config, request, row


def test_consent_joins_independent_version_publisher_and_target(tmp_path):
    config, request, row = prepare(tmp_path)
    origin = worker.registry_origin(config.registry)
    assert worker.check_intent(row, request, origin).release["sha256"] == request.archive_hash
    for changed in ({"repository": "example"}, {"archive_sha256": "1" * 64}, {"enrolled": "off"}):
        with pytest.raises(protocol.HelperError, match="^candidate_mismatch$"):
            worker.check_intent(row | changed, request, origin)
    with pytest.raises(protocol.HelperError, match="^candidate_mismatch$"):
        worker.check_intent(row, replace(request, target_revision="new"), origin)
    with pytest.raises(protocol.HelperError, match="^stale_operation$"):
        worker.check_intent(row | {"slot_candidate": {}}, request, origin)


def test_closed_request_and_result_contract(tmp_path):
    _, request, _ = prepare(tmp_path)
    fields = asdict(request)
    assert protocol.decode_request(fields) == request
    for changes in ({"directory": "example"}, {"generation": False}, {"fencing_token": 0}):
        with pytest.raises(protocol.HelperError, match="^invalid_request$"):
            protocol.decode_request(fields | changes)
    with pytest.raises(protocol.HelperError, match="^helper_unavailable$"):
        protocol.response_graph({"error": "an unrecognized diagnostic"})
    left, right = socket.socketpair()
    with left, right:
        left.shutdown(socket.SHUT_WR)
        with pytest.raises(protocol.HelperError, match="^quarantine_required$"):
            protocol.dispatched_result(right)


def connected_request(config, request, *, server_uid=None):
    # Unix socket paths on BSD are short. pytest's default temporary directory may already be long.
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        path = Path(tmp) / "socket"
        with worker.listener(path) as listener:
            listener.settimeout(10)

            def once():
                conn, _ = listener.accept()
                with conn:
                    uid = os.geteuid() if server_uid is None else server_uid
                    worker.serve_connection(conn, uid, config)

            thread = Thread(target=once)
            thread.start()
            try:
                return protocol.request_migration(path, request, helper_uid=os.geteuid())
            finally:
                thread.join(timeout=protocol.OPERATION_SECONDS + 10)
                assert not thread.is_alive()


def test_socket_authenticates_local_client_and_server(tmp_path, monkeypatch):
    config, request, _ = prepare(tmp_path)
    received = []

    def accept(configured, checked):
        received.append((configured, checked))
        return ()

    monkeypatch.setattr(worker, "run_child", accept)
    assert connected_request(config, request) == ()
    assert received == [(config, request)]
    with pytest.raises(protocol.HelperError, match="^peer_denied$"):
        connected_request(config, request, server_uid=os.geteuid() + 1)
    assert received == [(config, request)]


async def test_fresh_artifact_publication_requires_second_fence(tmp_path, monkeypatch):
    config, request, row = prepare(tmp_path)
    approved = worker.check_intent(row, request, worker.registry_origin(config.registry))
    checks = []
    expected = config.code_root / request.archive_hash

    def intent(*args):
        checks.append(request)
        return approved

    def apply(conn, root, validated, release, manifest, runtime):
        assert root != expected
        assert (root / "healthos-plugin.toml").stat().st_mode & 0o777 == 0o444
        assert validated == request and runtime == config.runtime_role
        return ()

    monkeypatch.setattr(worker, "fenced_connection", lambda *args: nullcontext(None))
    monkeypatch.setattr(worker, "fetch_intent", intent)
    monkeypatch.setattr(runner, "run_migrations", apply)
    try:
        assert await worker.handle(config, None, request) == ()
        assert len(checks) == 2
        inode = expected.stat().st_ino
        assert expected.stat().st_mode & 0o777 == 0o555
        assert (expected / "healthos-plugin.toml").read_bytes() == MANIFEST
        # Recover where the previous publisher stopped between the cross-parent rename and seal.
        expected.chmod(0o700)
        orphan = config.code_root / ".inspection/inspection/verified/build"
        orphan.mkdir(parents=True)
        (orphan / "file").write_bytes(b"old scratch")
        orphan.chmod(0o555)
        orphan.parent.chmod(0o555)
        assert await worker.handle(config, None, request) == ()
        assert expected.stat().st_ino == inode
        assert expected.stat().st_mode & 0o777 == 0o555 and not orphan.exists()
        saved_index = Path(config.registry) / "index.json"
        newer = json.loads(saved_index.read_bytes())
        newer["generation"] += 1
        saved_index.write_bytes(encoded(newer))
        with pytest.raises(protocol.HelperError, match="^candidate_mismatch$"):
            await worker.handle(config, None, request)
        assert len(checks) == 5 and expected.stat().st_ino == inode
    finally:
        worker.unseal_directories(expected)


async def test_history_uncertainty_leaves_current_directory_untouched(tmp_path, monkeypatch):
    config, request, row = prepare(tmp_path)
    approved = worker.check_intent(row, request, worker.registry_origin(config.registry))
    monkeypatch.setattr(worker, "fenced_connection", lambda *args: nullcontext(None))
    monkeypatch.setattr(worker, "fetch_intent", lambda *args: approved)

    def uncertain(*args):
        raise runner.MigrationRefused("migration_history")

    monkeypatch.setattr(runner, "run_migrations", uncertain)
    with pytest.raises(protocol.HelperError, match="^quarantine_required$"):
        await worker.handle(config, None, request)
    assert not (config.code_root / request.archive_hash).exists()
