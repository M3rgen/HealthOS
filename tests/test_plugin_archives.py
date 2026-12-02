"""Archive limits and admission through disposable preflight."""

import asyncio
import gzip
import io
import json
import os
import random
import subprocess
import sys
import tarfile
import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_plugin_catalog import HOST_VERSION, NOW, MemoryCatalogStore, catalog_document, encoded

from app.core.plugin_types import DEFAULT_BUDGETS, ActivationBusy, ManifestDigest
from app.core.plugin_validation import PluginValidationError
from app.services.operations import plugin_install
from app.services.operations.plugin_catalog import CatalogError, PluginCatalog, digest_bytes
from app.services.operations.plugin_install import (
    ArchiveError,
    PluginPreflight,
    PreviewStore,
    inflate,
    staging_lock,
    verified_archive,
)

MANIFEST = b"""manifest_version = 1
id = "example.daily"
name = {tr = "Ornek", en = "Example"}
description = {tr = "Ornek", en = "Example"}
version = "0.1.0"
repository = "https://github.com/example/healthos-daily"
license = "MIT"
authors = ["Example"]
entrypoint = "daily_plugin:setup"
extensions = ["routes"]
[compatibility]
healthos_min = "0.3.0"
healthos_max_exclusive = "0.4.0"
plugin_api = 1
[permissions]
health_data = "read"
secrets = false
outbound_hosts = []
purposes = {tr = "Ornek", en = "Example"}
"""

RECEIVER_MANIFEST = (
    MANIFEST.replace(b'extensions = ["routes"]', b'extensions = ["webhooks"]').replace(
        b"secrets = false", b"secrets = true"
    )
    + b"""
[[secrets]]
name = "receiver_token"
title = {tr = "Alici", en = "Receiver"}
min_length = 32
required_for_activation = false
[[public_receivers]]
handler = "inbox"
method = "POST"
path = "/webhooks/example-daily"
secret = "receiver_token"
max_body_bytes = 33554432
requests_per_minute = 30
"""
)


def member(name, body=b"", *, kind=tarfile.REGTYPE, mode=0o644, size=None, pax=None):
    info = tarfile.TarInfo(name)
    info.type, info.mode = kind, mode
    info.size = len(body) if size is None else size
    info.linkname = "elsewhere" if kind in {tarfile.SYMTYPE, tarfile.LNKTYPE} else ""
    info.pax_headers = pax or {}
    return info, body


DEFAULT_ENTRYPOINT = b"raise RuntimeError('never import')\ndef setup(ctx): pass\n"


def archive_bytes(
    *extra, manifest=MANIFEST, format=tarfile.USTAR_FORMAT, entrypoint=DEFAULT_ENTRYPOINT
):
    output = io.BytesIO()
    files = [
        member("repository", kind=tarfile.DIRTYPE),
        member("repository/healthos-plugin.toml", manifest),
        member("repository/LICENSE", b"MIT"),
        member("repository/README.md", b"Synthetic example"),
        member("repository/PROVENANCE.md", b"Original synthetic code"),
        member(
            "repository/daily_plugin/__init__.py",
            entrypoint,
        ),
        *extra,
    ]
    with tarfile.open(fileobj=output, mode="w", format=format) as archive:
        for info, body in files:
            archive.addfile(info, io.BytesIO(body))
    return gzip.compress(output.getvalue(), mtime=0)


def release_for(raw):
    release = catalog_document()["plugins"][0]["releases"][0]
    release["sha256"] = digest_bytes(raw)
    return release


def local_catalog(tmp_path, raw=None, *, clock=lambda: NOW):
    raw = archive_bytes() if raw is None else raw
    release = release_for(raw)
    document = catalog_document()
    document["plugins"][0]["releases"][0] = release
    root = tmp_path.resolve() / "registry"
    (root / "archives").mkdir(parents=True, exist_ok=True)
    (root / "index.json").write_bytes(encoded(document))
    archive = root / "archives" / (release["sha256"] + ".tar.gz")
    archive.write_bytes(raw)
    return PluginCatalog(root, MemoryCatalogStore(), clock=clock), release, archive


def preflight(tmp_path, raw=None, *, clock=lambda: NOW):
    catalog, _, archive = local_catalog(tmp_path, raw, clock=clock)
    root = tmp_path / "staging"
    return PluginPreflight(catalog, PreviewStore(clock), root), archive


async def details(service, *, actor="operator", session_hash="session"):
    return await service.details(
        "example.daily", "0.1.0", actor=actor, session_hash=session_hash, host_version=HOST_VERSION
    )


async def click(service, handle, claim, **kwargs):
    options = {"actor": "operator", "session_hash": "session", "host_version": HOST_VERSION}
    return await service.admit(handle, "request-key", claim, **(options | kwargs))


async def test_click_reserves_consent_once_and_allows_retry_after_busy_slot(tmp_path):
    service, _ = preflight(tmp_path)
    handle = (await details(service)).candidate.handle
    entered, release = asyncio.Event(), asyncio.Event()

    async def busy(identity, key):
        entered.set()
        await release.wait()
        raise ActivationBusy("activation_busy")

    pending = asyncio.create_task(click(service, handle, busy))
    await asyncio.wait_for(entered.wait(), timeout=5)
    unused = AsyncMock()
    try:
        with pytest.raises(ArchiveError, match="candidate_claim_in_progress"):
            await click(service, handle, unused)
        unused.assert_not_awaited()
    finally:
        release.set()
        with pytest.raises(ActivationBusy):
            await pending
    claim = AsyncMock(return_value="operation")
    assert await click(service, handle, claim) == "operation"
    with pytest.raises(ArchiveError, match="candidate_expired_or_unbound"):
        await click(service, handle, claim)
    claim.assert_awaited_once()


async def test_uncertain_claim_consumes_handle_for_durable_replay(tmp_path):
    service, _ = preflight(tmp_path)
    handle = (await details(service)).candidate.handle
    claim = AsyncMock(side_effect=ConnectionError("commit outcome unknown"))
    with pytest.raises(ConnectionError):
        await click(service, handle, claim)
    with pytest.raises(ArchiveError, match="candidate_expired_or_unbound"):
        await click(service, handle, claim)
    claim.assert_awaited_once()


def empty_scratch(root):
    assert sorted(path.name for path in root.iterdir()) == ["inspection.lock"]


async def test_preview_disposes_tree_and_only_fresh_pinned_bytes_reach_helper(
    tmp_path, monkeypatch
):
    service, source = preflight(tmp_path)
    original = service.catalog.archive
    download = AsyncMock(side_effect=original)
    monkeypatch.setattr(service.catalog, "archive", download)
    preview = await details(service)
    identity = preview.candidate.identity
    assert preview.manifest["id"] == identity.plugin_id == "example.daily"
    assert identity.manifest_digest == digest_bytes(MANIFEST)
    assert identity.archive_digest == digest_bytes(source.read_bytes())
    assert identity.session_hash == "session"
    assert not hasattr(preview, "staged")
    empty_scratch(service.staging_root)
    claim = AsyncMock(return_value="claimed")
    with pytest.raises(PluginValidationError, match="unknown_setting"):
        await click(service, preview.candidate.handle, claim, settings={"unexpected": True})
    assert await click(service, preview.candidate.handle, claim) == "claimed"
    claim.assert_awaited_once_with(identity, "request-key")
    assert download.await_count == 1
    with pytest.raises(ArchiveError, match="expired_or_unbound"):
        await click(service, preview.candidate.handle, claim)
    release = release_for(source.read_bytes())
    async with verified_archive(
        service.catalog,
        release,
        identity.plugin_id,
        service.staging_root,
        expected_manifest=identity.manifest_digest,
    ) as artifact:
        assert artifact.manifest == preview.manifest
        assert artifact.root.stat().st_mode & 0o777 == 0o700
        assert (artifact.root / "healthos-plugin.toml").stat().st_mode & 0o777 == 0o600
        assert (artifact.root / "daily_plugin/__init__.py").read_bytes().startswith(b"raise")
    assert download.await_count == 2 and "daily_plugin" not in sys.modules
    empty_scratch(service.staging_root)


async def test_pinned_hash_and_manifest_mismatch_never_reach_helper_or_replace_active(tmp_path):
    catalog, release, source = local_catalog(tmp_path)
    root = tmp_path / "scratch"
    active = tmp_path / "active"
    active.write_bytes(b"current pinned version")
    with pytest.raises(ArchiveError, match="^archive_manifest_mismatch$"):
        async with verified_archive(
            catalog, release, "example.daily", root, expected_manifest=ManifestDigest("f" * 64)
        ):
            pytest.fail("mismatched consent reached helper")
    source.write_bytes(b"invalid gzip")
    with pytest.raises(ArchiveError, match="^archive_hash_mismatch$"):
        async with verified_archive(catalog, release, "example.daily", root):
            pytest.fail("unverified bytes reached helper")
    assert active.read_bytes() == b"current pinned version"
    empty_scratch(root)


@pytest.mark.parametrize(
    "kind",
    [
        tarfile.SYMTYPE,
        tarfile.LNKTYPE,
        tarfile.FIFOTYPE,
        tarfile.CHRTYPE,
        tarfile.BLKTYPE,
        tarfile.GNUTYPE_SPARSE,
        b"V",
    ],
)
async def test_special_file_types_are_refused(tmp_path, kind):
    service, _ = preflight(tmp_path, archive_bytes(member("repository/special", kind=kind)))
    with pytest.raises(ArchiveError, match="unsupported_archive_member"):
        await details(service)
    empty_scratch(service.staging_root)


@pytest.mark.parametrize(
    "extras",
    [
        (member("repository/../escape", b"x"),),
        (member("/repository/escape", b"x"),),
        (member("repository/bad\\file", b"x"),),
        (member("repository/double//file", b"x"),),
        (member("repository/" + "a" * 235, b"x"),),
        (member("repository/DEVICE.so", b"x"),),
        (member("repository/__pycache__/file.txt", b"x"),),
        (member("repository/LICENSE/child", b"x"),),
        (member("repository/README.md", b"x"),),
        (member("repository/foo/file", b"x"), member("repository/FOO/another", b"x")),
        (member("repository/café/one", b"x"), member("repository/cafe\u0301/two", b"x")),
        (member("another/root", b"x"),),
    ],
)
async def test_unsafe_paths_and_effective_collisions_leave_no_tree(tmp_path, extras):
    service, _ = preflight(tmp_path, archive_bytes(*extras, format=tarfile.PAX_FORMAT))
    with pytest.raises(ArchiveError):
        await details(service)
    empty_scratch(service.staging_root)
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("format", [tarfile.PAX_FORMAT, tarfile.GNU_FORMAT])
async def test_extended_names_and_explicit_directory_after_implicit_parent(tmp_path, format):
    directory = "repository/" + "a" * 110
    raw = archive_bytes(
        member(directory + "/data.txt", b"note"),
        member(directory + "/", kind=tarfile.DIRTYPE),
        member("repository/disguised.dat", b"\x7fELF"),
        format=format,
    )
    catalog, release, _ = local_catalog(tmp_path, raw)
    async with verified_archive(catalog, release, "example.daily", tmp_path / "stage") as archive:
        assert (archive.root / directory.split("/")[-1] / "data.txt").read_bytes() == b"note"
        assert (archive.root / "disguised.dat").read_bytes() == b"\x7fELF"


@pytest.mark.parametrize(
    "pax",
    [
        {"path": "/repository/escape"},
        {"path": "repository/../escape"},
        {"path": "repository/README.md"},
        {"SCHILY.realsize": "1"},
        {"SCHILY.filetype": "sparse"},
    ],
)
async def test_effective_pax_values_are_checked(tmp_path, pax):
    raw = archive_bytes(
        member("repository/apparently-safe", b"x", pax=pax), format=tarfile.PAX_FORMAT
    )
    service, _ = preflight(tmp_path, raw)
    with pytest.raises(ArchiveError):
        await details(service)
    empty_scratch(service.staging_root)


@pytest.mark.parametrize(
    "damage", ["crc", "truncated_gzip", "truncated_tar", "tar_tail", "gzip_tail"]
)
async def test_corrupt_or_unaccounted_streams_are_rejected(tmp_path, damage):
    raw = archive_bytes()
    tar = gzip.decompress(raw)
    raw = {
        "crc": raw[:-8] + bytes([raw[-8] ^ 1]) + raw[-7:],
        "truncated_gzip": raw[:-1],
        "truncated_tar": gzip.compress(tar[:1000]),
        "tar_tail": gzip.compress(tar[:-1] + b"x"),
        "gzip_tail": raw + b"x",
    }[damage]
    service, _ = preflight(tmp_path, raw)
    with pytest.raises(ArchiveError):
        await details(service)
    empty_scratch(service.staging_root)


def test_expansion_uses_consumed_input_and_whole_stream():
    random_tail = random.Random(11).randbytes(80_000)
    raw = gzip.compress(bytes(2 * 1024**2) + random_tail)
    with pytest.raises(ArchiveError, match="archive_ratio_limit"):
        inflate(io.BytesIO(raw), io.BytesIO(), DEFAULT_BUDGETS)
    budgets = replace(DEFAULT_BUDGETS, code_uncompressed_bytes=10_239)
    with pytest.raises(ArchiveError, match="archive_expanded_limit"):
        inflate(io.BytesIO(archive_bytes()), io.BytesIO(), budgets)


def extract_in_fresh_process(tmp_path, raw, changes):
    spool = tmp_path / "spool"
    spool.write_bytes(gzip.decompress(raw))
    script = """
import json, sys
from dataclasses import replace
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.core.plugin_types import DEFAULT_BUDGETS
from app.services.operations.plugin_install import ArchiveError, extract_tar
try:
    budgets = replace(DEFAULT_BUDGETS, **json.loads(sys.argv[4]))
    extract_tar(Path(sys.argv[2]), Path(sys.argv[3]), budgets)
except ArchiveError as error:
    print(error)
"""
    return subprocess.check_output(
        [
            sys.executable,
            "-I",
            "-c",
            script,
            str(Path(__file__).resolve().parents[1]),
            str(spool),
            str(tmp_path / "tree"),
            json.dumps(changes),
        ],
        text=True,
        timeout=10,
    ).strip()


@pytest.mark.parametrize(
    "changes, code",
    [
        ({"code_entries": 8}, "archive_entry_limit"),
        ({"code_file_bytes": 16}, "archive_member_size"),
        ({"code_uncompressed_bytes": 16}, "archive_copy_limit"),
    ],
)
def test_extraction_bounds_include_implicit_directories_and_actual_bytes(tmp_path, changes, code):
    raw = archive_bytes(member("repository/sub/folder/file", b"x"))
    assert extract_in_fresh_process(tmp_path, raw, changes) == code


@pytest.mark.parametrize("name", ["driver.PYD", "lib.so.1", "lib.So.1.2", "lib.jnilib", "lib.node"])
def test_nonexecutable_native_sidecars_are_rejected_by_effective_name(tmp_path, name):
    raw = archive_bytes(
        member("repository/data.txt", b"x", mode=0o644, pax={"path": f"repository/{name}"}),
        format=tarfile.PAX_FORMAT,
    )
    assert extract_in_fresh_process(tmp_path, raw, {}) == "executable_sidecar"
    assert not (tmp_path / "tree" / "repository" / name).exists()


def test_sidecar_version_pattern_allows_ordinary_text_suffix(tmp_path):
    raw = archive_bytes(member("repository/lib.so.1.txt", b"Release notes"))
    assert extract_in_fresh_process(tmp_path, raw, {}) == ""
    assert (tmp_path / "tree" / "repository" / "lib.so.1.txt").read_bytes() == b"Release notes"


async def test_overlarge_extended_metadata_fails_before_tarfile_can_allocate_it(tmp_path):
    body = random.Random(9).randbytes(900_000).hex()
    raw = archive_bytes(
        member("repository/long", b"x", pax={"comment": body}), format=tarfile.PAX_FORMAT
    )
    service, _ = preflight(tmp_path, raw)
    with pytest.raises(ArchiveError, match="^archive_metadata_limit$"):
        await details(service)
    empty_scratch(service.staging_root)


@pytest.mark.parametrize(
    "change",
    [
        {"id": (b"example.daily", b"example.other")},
        {"version": (b"0.1.0", b"0.1.1")},
        {"repository": (b"example/healthos-daily", b"example/new-name")},
        {"compatibility": (b"0.4.0", b"0.5.0")},
        {"entrypoint": (b"daily_plugin:setup", b"absent:setup")},
    ],
)
async def test_manifest_controls_are_checked_in_the_worker(tmp_path, change, caplog):
    old, new = next(iter(change.values()))
    service, _ = preflight(tmp_path, archive_bytes(manifest=MANIFEST.replace(old, new)))
    with pytest.raises(ArchiveError, match="^invalid_archive_manifest$"):
        await details(service)
    assert new.decode() not in caplog.text
    empty_scratch(service.staging_root)


async def test_worker_checks_migration_file_inventory_without_resolving_graph(tmp_path):
    manifest = MANIFEST + b'\n[migrations]\ndirectory = "migrations"\nhead = "declared"\n'
    path = "migrations/versions/first.py"
    body = b"raise RuntimeError('must not execute')\nrevision = calculate()"
    raw = archive_bytes(member("repository/" + path, body), manifest=manifest)
    catalog, release, _ = local_catalog(tmp_path, raw)
    root = tmp_path / "stage"
    with pytest.raises(ArchiveError, match="invalid_archive_manifest"):
        async with verified_archive(catalog, release, "example.daily", root):
            pytest.fail("missing pin reached helper")
    release["migrations"] = [{"path": path, "sha256": digest_bytes(body)}]
    async with verified_archive(catalog, release, "example.daily", root) as archive:
        assert (archive.root / path).read_bytes() == body
    release["migrations"][0]["sha256"] = "d" * 64
    with pytest.raises(ArchiveError, match="invalid_archive_manifest"):
        async with verified_archive(catalog, release, "example.daily", root):
            pytest.fail("wrong pin reached helper")


@pytest.mark.parametrize(
    "change", ["generation", "revoked", "withdrawn", "stale", "expired", "origin"]
)
async def test_click_refreshes_and_refuses_changed_or_ineligible_consent(tmp_path, change):
    now = NOW + timedelta(hours=23, minutes=55) if change == "stale" else NOW
    service, source = preflight(tmp_path, clock=lambda: now)
    handle = (await details(service)).candidate.handle
    catalog = service.catalog
    assert catalog.local_root is not None
    path = catalog.local_root / "index.json"
    document = json.loads(path.read_bytes())
    document["generation"] += 1
    if change in {"revoked", "withdrawn"}:
        entry = document["plugins"][0]
        entry["security_status"] = [
            {
                "version": "0.1.0",
                "sha256": digest_bytes(source.read_bytes()),
                "state": change,
                "changed_at": document["generated_at"],
                "reason": {"tr": "Duyuru", "en": "Notice"},
            }
        ]
        peer = PluginCatalog(catalog.local_root, catalog.store, clock=lambda: now)
        path.write_bytes(encoded(document))
        await peer.refresh()
    elif change == "expired":
        now += timedelta(minutes=10)
    elif change == "stale":
        now += timedelta(minutes=5)
    elif change == "origin":
        service.catalog = PluginCatalog("https://registry.example.org/index.json", catalog.store)
    path.write_bytes(encoded(document))
    with pytest.raises(
        (ArchiveError, CatalogError),
        match={
            "generation": "changed_refresh_consent",
            "revoked": "release_revoked",
            "withdrawn": "release_withdrawn",
            "stale": "stale_catalog",
            "expired": "expired_or_unbound",
            "origin": "origin_changed",
        }[change],
    ):
        await click(service, handle, AsyncMock(side_effect=AssertionError("claim reached")))


async def test_cached_consent_cannot_authorize_when_fresh_index_is_unavailable(tmp_path):
    service, _ = preflight(tmp_path)
    handle = (await details(service)).candidate.handle
    assert service.catalog.local_root is not None
    (service.catalog.local_root / "index.json").unlink()
    claim = AsyncMock()
    with pytest.raises(CatalogError, match="local_file_unavailable"):
        await click(service, handle, claim)
    claim.assert_not_called()


async def test_restart_actor_session_and_explicit_cancel_require_reopening(tmp_path):
    service, _ = preflight(tmp_path)
    handle = (await details(service)).candidate.handle
    claim = AsyncMock()
    for mismatch in ({"actor": "other"}, {"session_hash": "other"}):
        with pytest.raises(ArchiveError, match="expired_or_unbound"):
            await click(service, handle, claim, **mismatch)
    restarted = PluginPreflight(service.catalog, PreviewStore(lambda: NOW), service.staging_root)
    with pytest.raises(ArchiveError, match="expired_or_unbound"):
        await click(restarted, handle, claim)
    service.cancel(handle, actor="operator", session_hash="session")
    with pytest.raises(ArchiveError, match="expired_or_unbound"):
        await click(service, handle, claim)
    fresh = (await details(restarted)).candidate.handle
    assert fresh != handle
    claim.assert_not_called()


async def test_receiver_configuration_is_disclosed_and_rechecked_at_click(tmp_path):
    manifest = (
        RECEIVER_MANIFEST.replace(
            b"required_for_activation = false", b"required_for_activation = true"
        )
        + b"""
[settings_schema]
type = "object"
required = ["limit"]
additionalProperties = false
[settings_schema.properties.limit]
type = "integer"
minimum = 1
maximum = 8
x-labels = {tr = "Sinir", en = "Limit"}
"""
    )
    service, _ = preflight(tmp_path, archive_bytes(manifest=manifest))
    preview = await details(service)
    handle = preview.candidate.handle
    assert preview.requirements.missing_settings == ("limit",)
    assert preview.requirements.missing_secrets == ("receiver_token",)
    assert preview.requested_receivers[0]["max_body_bytes"] == 33_554_432
    assert preview.manifest["secrets"][0]["required_for_activation"]
    claim = AsyncMock()
    with pytest.raises(ArchiveError, match="candidate_configuration_required"):
        await click(service, handle, claim, settings={"limit": 3})
    preview.manifest["settings_schema"]["properties"]["limit"]["maximum"] = 10
    with pytest.raises(PluginValidationError):
        await click(
            service, handle, claim, settings={"limit": 9}, present_secrets=["receiver_token"]
        )
    configured = {"settings": {"limit": 3}, "present_secrets": ["receiver_token"]}
    with pytest.raises(PluginValidationError):
        await click(
            service,
            handle,
            claim,
            **configured,
            receiver_owners={"/webhooks/example-daily": "other.owner"},
        )
    claim.assert_not_called()
    await click(service, handle, claim, **configured)
    claim.assert_awaited_once_with(preview.candidate.identity, "request-key")


async def test_volatile_handle_caps_expire_lazily(tmp_path):
    now = NOW
    service, _ = preflight(tmp_path, clock=lambda: now)
    first = (await details(service)).candidate
    await details(service)
    with pytest.raises(ArchiveError, match="preview_limit"):
        await details(service)
    for actor in ("second", "third", "fourth"):
        await details(service, actor=actor)
        await details(service, actor=actor)
    peer = PluginPreflight(service.catalog, service.previews, service.staging_root)
    with pytest.raises(ArchiveError, match="preview_limit"):
        await details(peer, actor="fifth")
    now += timedelta(minutes=10)
    assert (await details(service)).candidate.handle != first.handle


async def test_preview_ttl_is_bounded_even_if_wall_clock_moves_backward(tmp_path):
    now, tick = NOW, 1200.0
    service, _ = preflight(tmp_path, clock=lambda: now)
    service.previews = PreviewStore(lambda: now, lambda: tick)
    handle = (await details(service)).candidate.handle
    now -= timedelta(minutes=1)
    tick += 600
    with pytest.raises(ArchiveError, match="expired_or_unbound"):
        await click(service, handle, AsyncMock())


async def test_local_compressed_limit_refuses_before_worker(tmp_path, monkeypatch):
    service, source = preflight(tmp_path)
    with source.open("r+b") as archive:
        archive.truncate(DEFAULT_BUDGETS.code_compressed_bytes + 1)
    worker = Mock()
    monkeypatch.setattr(plugin_install, "run_archive_worker", worker)
    with pytest.raises(CatalogError, match="invalid_local_file"):
        await details(service)
    worker.assert_not_called()
    empty_scratch(service.staging_root)


async def test_two_clicks_pass_at_most_one_new_claim(tmp_path):
    service, _ = preflight(tmp_path)
    handle = (await details(service)).candidate.handle
    claim = AsyncMock(return_value="claimed")
    outcomes = await asyncio.gather(
        click(service, handle, claim), click(service, handle, claim), return_exceptions=True
    )
    assert outcomes.count("claimed") == 1
    assert any(isinstance(result, ArchiveError) for result in outcomes)
    claim.assert_awaited_once()


async def test_failed_atomic_claim_requires_new_consent(tmp_path):
    service, _ = preflight(tmp_path)
    handle = (await details(service)).candidate.handle
    claim = AsyncMock(side_effect=CatalogError("catalog_state_conflict"))
    with pytest.raises(CatalogError, match="state_conflict"):
        await click(service, handle, claim)
    with pytest.raises(ArchiveError, match="expired_or_unbound"):
        await click(service, handle, claim)
    claim.assert_awaited_once()


@pytest.mark.parametrize("phase", ["download", "worker"])
async def test_cancellation_keeps_shared_lock_until_current_phase_stops(
    tmp_path, monkeypatch, phase
):
    from app.services.operations import plugin_catalog

    service, _ = preflight(tmp_path)
    copy_local, inspect = plugin_catalog.copy_local, plugin_install.run_archive_worker
    started, finish = threading.Event(), threading.Event()

    def pause():
        started.set()
        assert finish.wait(10)

    def copy(root, name, limit, output):
        if name.startswith("archives/"):
            pause()
        copy_local(root, name, limit, output)

    def run(*args):
        pause()
        return inspect(*args)

    if phase == "download":
        monkeypatch.setattr(plugin_catalog, "copy_local", copy)
    else:
        monkeypatch.setattr(plugin_install, "run_archive_worker", run)
    pending = asyncio.create_task(details(service))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        pending.cancel()
        with pytest.raises(ArchiveError, match="archive_busy"):
            with staging_lock(service.staging_root):
                pytest.fail("cancellation released the lock early")
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    empty_scratch(service.staging_root)
    # The cancelled request did not consume a handle.
    await details(service)
    await details(service)


async def test_archive_worker_timeout_reaps_and_cleans_before_retry(tmp_path, monkeypatch):
    service, _ = preflight(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(
            plugin_install, "DEFAULT_BUDGETS", replace(DEFAULT_BUDGETS, code_extract_seconds=1)
        )
        patch.setattr(plugin_install, "WORKER_BOOTSTRAP", "import time; time.sleep(30)")
        with pytest.raises(ArchiveError, match="^archive_timeout$"):
            await details(service)
    empty_scratch(service.staging_root)
    assert (await details(service)).candidate


@pytest.mark.parametrize(
    ("probe", "error"),
    [
        pytest.param(
            "memory",
            "archive_memory_limit",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux address-space ceiling"),
        ),
        ("slow", "archive_timeout"),
        ("denied", "archive_memory_limit_unavailable"),
    ],
)
def test_archive_worker_enforces_limits_before_reading_request(tmp_path, monkeypatch, probe, error):
    bootstrap = f"""
import errno, mmap, resource, sys, time
sys.path.insert(0, sys.argv.pop(1))
from app.services.operations import plugin_install as worker
probe = {probe!r}
sys.argv[2] = '1' if probe == 'slow' else '10'
def read_request(path, limit):
    marker = path.with_name('probe-reached')
    if probe == 'denied':
        marker.touch()
        raise RuntimeError('worker read a request after limit setup failed')
    if sys.platform == 'linux':
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if not 0 <= soft <= hard <= worker.WORKER_MEMORY:
            raise RuntimeError('worker started reading without a hard memory limit')
    for kind, ceiling in (
        (resource.RLIMIT_CPU, int(sys.argv[2])),
        (resource.RLIMIT_FSIZE, worker.DEFAULT_BUDGETS.code_uncompressed_bytes),
    ):
        soft, hard = resource.getrlimit(kind)
        if not 0 <= soft <= hard <= ceiling:
            raise RuntimeError('worker started reading without a required resource limit')
    if probe == 'slow':
        marker.touch()
        time.sleep(4)
        raise RuntimeError('worker alarm did not fire')
    try:
        mmap.mmap(-1, worker.WORKER_MEMORY).close()
    except OSError as failure:
        if failure.errno == errno.ENOMEM:
            marker.touch()
            raise MemoryError from None
        raise
    raise RuntimeError('oversize mapping succeeded')
def refuse_memory_limit(limit):
    raise OSError(errno.EPERM, 'resource limit denied')
if probe == 'denied':
    sys.platform = 'linux'
    worker.enforce_worker_memory_limit = refuse_memory_limit
worker.bounded_json = read_request
worker.archive_worker()
"""
    # The supervisor keeps its normal timeout so only the child's alarm can end the slow probe.
    monkeypatch.setattr(plugin_install, "WORKER_BOOTSTRAP", bootstrap)
    with staging_lock(tmp_path / "staging") as (lock, work):
        work.mkdir()
        with pytest.raises(ArchiveError) as failure:
            plugin_install.run_archive_worker(
                work, lock, release_for(archive_bytes()), "example.daily"
            )
        assert str(failure.value) == error
        assert (work / "probe-reached").exists() == (probe != "denied")
        assert not (work / "tree").exists()
        assert not (work / "verified").exists()


def test_valid_archive_is_verified_on_native_platform(tmp_path):
    assert plugin_install.WORKER_MEMORY == 256 * 1024 * 1024
    raw = archive_bytes()
    release = release_for(raw)
    with staging_lock(tmp_path / "staging") as (lock, work):
        work.mkdir()
        (work / "archive.gz").write_bytes(raw)
        verified = plugin_install.run_archive_worker(work, lock, release, "example.daily")
        assert verified.manifest_digest == digest_bytes(MANIFEST)
        assert (verified.root / "healthos-plugin.toml").read_bytes() == MANIFEST


@pytest.mark.parametrize("over_budget", [False, True])
def test_archive_macos_fallback_checks_peak_memory_before_verifying(
    tmp_path, monkeypatch, over_budget
):
    bootstrap = f"""
import errno, mmap, sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv.pop(1))
from app.services.operations import plugin_install as worker
native_macos = sys.platform == 'darwin'
sys.platform = 'darwin'
setrlimit = worker.resource.setrlimit
def probe_memory_limits(kind, limits):
    if kind == worker.resource.RLIMIT_AS:
        raise OSError(errno.EINVAL, 'resource limit unavailable')
    if kind == worker.resource.RLIMIT_DATA:
        (worker.Path(sys.argv[1]) / 'data-limit-attempted').touch()
        raise OSError(errno.EINVAL, 'resource limit unavailable')
    setrlimit(kind, limits)
worker.resource.setrlimit = probe_memory_limits
if native_macos and {over_budget!r}:
    with mmap.mmap(-1, worker.WORKER_MEMORY) as resident:
        for offset in range(0, worker.WORKER_MEMORY, mmap.PAGESIZE):
            resident[offset] = 1
else:
    peak_bytes = worker.WORKER_MEMORY + {int(over_budget)}
    worker.resource.getrusage = lambda who: SimpleNamespace(ru_maxrss=peak_bytes)
worker.archive_worker()
"""
    monkeypatch.setattr(plugin_install, "WORKER_BOOTSTRAP", bootstrap)
    raw = archive_bytes()
    release = release_for(raw)
    with staging_lock(tmp_path / "staging") as (lock, work):
        work.mkdir()
        (work / "archive.gz").write_bytes(raw)
        if over_budget:
            with pytest.raises(ArchiveError, match="^archive_memory_limit$"):
                plugin_install.run_archive_worker(work, lock, release, "example.daily")
            assert not (work / "verified").exists()
        else:
            verified = plugin_install.run_archive_worker(work, lock, release, "example.daily")
            assert verified.manifest_digest == digest_bytes(MANIFEST)
            assert (verified.root / "healthos-plugin.toml").read_bytes() == MANIFEST
        assert (work / "data-limit-attempted").exists()


def test_archive_supervisor_rejects_symlink_worker_result(tmp_path, monkeypatch):
    bootstrap = """
import sys
from pathlib import Path
work = Path(sys.argv[2])
(work.parent / 'alternate-result').write_text('{"error":"archive_timeout"}')
(work / 'result').symlink_to('../alternate-result')
"""
    monkeypatch.setattr(plugin_install, "WORKER_BOOTSTRAP", bootstrap)
    with staging_lock(tmp_path / "staging") as (lock, work):
        work.mkdir()
        with pytest.raises(ArchiveError, match="^archive_worker_failed$"):
            plugin_install.run_archive_worker(
                work, lock, release_for(archive_bytes()), "example.daily"
            )


async def test_archive_supervisor_timeout_discards_scratch(tmp_path, monkeypatch):
    catalog, release, _ = local_catalog(tmp_path)
    staging = tmp_path / "staging"
    monkeypatch.setattr(
        plugin_install, "DEFAULT_BUDGETS", replace(DEFAULT_BUDGETS, code_extract_seconds=1)
    )
    monkeypatch.setattr(plugin_install, "WORKER_BOOTSTRAP", "import time; time.sleep(30)")
    with pytest.raises(ArchiveError, match="^archive_timeout$"):
        async with verified_archive(catalog, release, "example.daily", staging):
            pytest.fail("timed-out worker returned a tree")
    empty_scratch(staging)


async def test_orphan_worker_blocks_other_process_then_interrupted_scratch_is_removed(tmp_path):
    service, _ = preflight(tmp_path)
    root = service.staging_root
    ready, release_worker = tmp_path / "ready", tmp_path / "release"
    slow_worker = """
import sys, time
from pathlib import Path
ready, release = map(Path, sys.argv[-2:])
ready.touch()
deadline = time.monotonic() + 15
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
"""
    crashed_parent = """
import subprocess, sys
from pathlib import Path
from app.services.operations.plugin_install import staging_lock
with staging_lock(Path(sys.argv[1])) as (lock, scratch):
    scratch.mkdir()
    (scratch / 'interrupted').touch()
    subprocess.run([sys.executable, '-I', '-c', sys.argv[2], *sys.argv[3:]],
                   pass_fds=(lock,), check=True)
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        crashed_parent,
        str(root),
        slow_worker,
        str(ready),
        str(release_worker),
    )
    try:
        async with asyncio.timeout(10):
            for _ in range(500):
                if ready.exists():
                    break
                await asyncio.sleep(0.02)
            assert ready.exists()
        process.kill()
        await process.wait()
        with pytest.raises(ArchiveError, match="archive_busy"):
            await details(service)
        assert (root / "inspection" / "interrupted").exists()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        release_worker.touch()
    async with asyncio.timeout(10):
        while True:
            try:
                await details(service)
                break
            except ArchiveError as error:
                if str(error) != "archive_busy":
                    raise
                await asyncio.sleep(0.02)
    empty_scratch(root)


async def test_cleanup_failure_returns_no_details_and_blocks_until_scratch_can_be_cleared(
    tmp_path, monkeypatch
):
    service, _ = preflight(tmp_path)
    clear = plugin_install.shutil.rmtree

    def fail_on_tree(path, *, dir_fd):
        assert dir_fd is not None
        try:
            os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return clear(path, dir_fd=dir_fd)
        raise PermissionError("synthetic denied")

    with monkeypatch.context() as patch:
        patch.setattr(plugin_install.shutil, "rmtree", fail_on_tree)
        for _ in range(2):
            with pytest.raises(ArchiveError, match="^staging_cleanup_failed$"):
                await details(service)
        assert (service.staging_root / "inspection").exists()
    assert (await details(service)).candidate
    empty_scratch(service.staging_root)


@pytest.mark.parametrize("code", ["archive_hash_mismatch", "unlisted", None, ["invalid_archive"]])
def test_only_recognized_worker_error_codes_reach_callers(tmp_path, code):
    expected = (
        "archive_hash_mismatch" if code == "archive_hash_mismatch" else "archive_worker_failed"
    )
    with pytest.raises(ArchiveError) as error:
        plugin_install.archive_result({"error": code}, tmp_path)
    assert str(error.value) == expected


def test_staging_cleanup_keeps_original_directory_after_rename(tmp_path):
    root = tmp_path / "staging"
    with plugin_install.locked_staging_directory(root) as (directory, _, work):
        work.mkdir()
        (work / "fixture").write_bytes(b"test")
        with plugin_install.pinned_directory(Path(work.name), dir_fd=directory) as scratch:
            root.rename(tmp_path / "moved")
            plugin_install.remove_current_scratch(directory, scratch)
    assert not (tmp_path / "moved" / "inspection").exists()


def test_supervisor_reads_result_from_original_work_directory(tmp_path, monkeypatch):
    root = tmp_path / "staging"
    with staging_lock(root) as (lock, work):
        work.mkdir()

        def finish(command, **kwargs):
            (work / "result").write_bytes(b'{"error":"archive_hash_mismatch"}')
            work.rename(root / "completed")
            return plugin_install.subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(plugin_install.subprocess, "run", finish)
        with pytest.raises(ArchiveError, match="^archive_hash_mismatch$"):
            plugin_install.run_archive_worker(
                work, lock, release_for(archive_bytes()), "example.daily"
            )


def test_unreadable_worker_json_has_a_value_free_error(tmp_path):
    result = tmp_path / "result"
    result.write_bytes(b"\xff")
    with pytest.raises(ArchiveError, match="^archive_worker_failed$") as error:
        plugin_install.bounded_json(result, 128)
    assert error.value.__suppress_context__
