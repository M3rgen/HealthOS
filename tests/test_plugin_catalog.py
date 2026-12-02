"""Configured trust roots, durable snapshots and consent-independent catalog status."""

import asyncio
import copy
import io
import ipaddress
import json
import os
import socket
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.plugin_http import Address, PluginHttpClient, PluginHttpError, Response
from app.core.plugin_types import CatalogSnapshot, RegistryIdentity
from app.core.plugin_validation import INDEX_BYTES, PluginValidationError
from app.services.operations import plugin_catalog
from app.services.operations.plugin_catalog import CatalogError, PluginCatalog, release_warnings

NOW = datetime(2026, 11, 21, 12, tzinfo=UTC)
ORIGIN = "https://raw.githubusercontent.com/example/registry/main/index.json"
HOST_VERSION = "0.3.1"


def catalog_document():
    path = Path(__file__).resolve().parents[1] / "docs/plugins/examples/registry-index.json"
    result = json.loads(path.read_bytes())
    result["generated_at"] = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = result["plugins"][0]
    entry["security_status"] = []
    for release in entry["releases"]:
        release["migrations"] = []
    return result


def encoded(document):
    return json.dumps(document, separators=(",", ":")).encode()


class MemoryCatalogStore:
    """Synthetic CAS persistence retains bytes across client instances."""

    def __init__(self):
        self.saved = {}

    async def read(self, origin):
        return self.saved.get(origin)

    async def accept(self, snapshot: CatalogSnapshot, raw: bytes, *, previous):
        current = self.saved.get(snapshot.registry)
        if (current[0] if current else None) != previous:
            raise CatalogError("catalog_state_conflict")
        self.saved[snapshot.registry] = (snapshot, raw)


class MetadataHttp(PluginHttpClient):
    def __init__(self, document):
        self.document = document
        self.calls = []
        self.status = 200
        self.failure: Exception | None = None

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.failure:
            raise self.failure
        return Response(self.status, {}, encoded(self.document) if self.status == 200 else b"")


def client(document=None, store=None, http=None, **kwargs):
    document = document or catalog_document()
    return PluginCatalog(
        ORIGIN,
        store or MemoryCatalogStore(),
        http=http or MetadataHttp(document),
        clock=lambda: NOW,
        **kwargs,
    )


async def test_historical_compatible_versions_and_publication_identity_remain_selectable():
    document, store = catalog_document(), MemoryCatalogStore()
    http = MetadataHttp(document)
    catalog = client(store=store, http=http)
    _, entry, release = await catalog.select("example.daily", "0.0.9", host_version=HOST_VERSION)
    assert release["version"] == "0.0.9"
    historical = copy.deepcopy(release["publisher"])
    entry = document["plugins"][0]
    entry["publisher"] = {
        "owner_id": 18,
        "repository_id": 42,
        "repository": "https://github.com/next-owner/healthos-daily",
    }
    entry["repository"] = entry["publisher"]["repository"]
    document["generation"] += 1
    _, entry, release = await catalog.select("example.daily", "0.0.9", host_version=HOST_VERSION)
    assert entry["publisher"]["owner_id"] == 18
    assert release["publisher"] == historical
    restarted = client(store=store, http=http)
    cached = await restarted.cached()
    assert cached is not None and cached.index == document


@pytest.mark.parametrize("mutation", ["lower", "same_bytes_changed", "pin", "lost_release"])
async def test_durable_high_water_and_release_history(mutation):
    document = catalog_document()
    http, store = MetadataHttp(document), MemoryCatalogStore()
    await client(store=store, http=http).refresh()
    if mutation == "lower":
        document["generation"] -= 1
    elif mutation == "same_bytes_changed":
        document["plugins"][0]["name"]["en"] = "Changed"
    elif mutation == "pin":
        document["generation"] += 1
        document["plugins"][0]["releases"][0]["sha256"] = "a" * 64
    else:
        document["generation"] += 1
        document["plugins"][0]["releases"].pop()
    with pytest.raises((CatalogError, PluginValidationError)):
        await client(store=store, http=http).refresh()
    cached = await client(store=store, http=http).cached()
    assert cached is not None and cached.snapshot.generation == 2


async def test_unsolicited_304_and_unreachable_origin_fail_closed_but_keep_cached_status():
    http = MetadataHttp(catalog_document())
    http.status = 304
    catalog = client(http=http)
    with pytest.raises(CatalogError, match="registry_unavailable"):
        await catalog.refresh()
    http.status = 200
    saved = await catalog.refresh()
    http.failure = PluginHttpError("transport_failed")
    with pytest.raises(PluginHttpError):
        await catalog.select("example.daily", "0.1.0", host_version=HOST_VERSION)
    assert await catalog.cached() == saved


async def test_missing_remote_transport_raises_explicit_catalog_error():
    catalog = client()
    catalog.http = None
    with pytest.raises(CatalogError, match="registry_transport_unavailable"):
        await catalog.refresh()
    assert await catalog.cached() is None


@pytest.mark.parametrize("hours", [-1, 24, 25])
async def test_future_and_stale_issue_time(hours):
    document = catalog_document()
    document["generated_at"] = (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    catalog = client(document)
    with pytest.raises(CatalogError, match="future_catalog" if hours < 0 else "stale_catalog"):
        await catalog.select("example.daily", "0.1.0", host_version=HOST_VERSION)
    if hours > 0:
        assert await catalog.cached() is not None


async def test_clock_skew_boundary_and_non_revalidation_origin_change():
    document = catalog_document()
    document["generated_at"] = (NOW + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    catalog = client(document)
    await catalog.select("example.daily", "0.1.0", host_version=HOST_VERSION)
    with pytest.raises(CatalogError, match="reenrollment"):
        await catalog.select(
            "example.daily",
            "0.1.0",
            host_version=HOST_VERSION,
            enrolled_origin="https://registry.example.org/index.json",
        )
    assert isinstance(catalog.http, MetadataHttp) and len(catalog.http.calls) == 1


async def test_local_and_off_never_call_network_and_keep_repair_status(tmp_path):
    root = tmp_path / "registry"
    root.mkdir()
    document = catalog_document()
    (root / "index.json").write_bytes(encoded(document))
    http = MetadataHttp(document)
    http.failure = AssertionError("must not fetch")
    store = MemoryCatalogStore()
    catalog = PluginCatalog(root, store, http=http, clock=lambda: NOW)
    view, _, release = await catalog.select("example.daily", "0.1.0", host_version=HOST_VERSION)
    with pytest.raises(CatalogError, match="unavailable"):
        await catalog.archive(release, io.BytesIO())
    (root / "archives").mkdir()
    (root / "archives" / (release["sha256"] + ".tar.gz")).write_bytes(b"local bytes")
    output = io.BytesIO()
    await catalog.archive(release, output)
    assert output.getvalue() == b"local bytes"
    off = PluginCatalog("off", store, http=http, clock=lambda: NOW)
    assert await off.cached(retained_origin=catalog.origin) == view
    with pytest.raises(CatalogError, match="registry_off"):
        await off.refresh()
    with pytest.raises(CatalogError, match="registry_off"):
        await off.archive(release, io.BytesIO())
    assert not http.calls


@pytest.mark.parametrize("part", ["root", "index", "archive", "archives", "fifo"])
async def test_local_symlinks_never_escape_root(tmp_path, part):
    real = tmp_path / "real"
    real.mkdir()
    (real / "index.json").write_bytes(encoded(catalog_document()))
    (real / "archives").mkdir()
    release = catalog_document()["plugins"][0]["releases"][0]
    archive = real / "archives" / (release["sha256"] + ".tar.gz")
    archive.write_bytes(b"data")
    root = tmp_path / "root"
    if part == "root":
        root.symlink_to(real, target_is_directory=True)
    else:
        root.mkdir()
        (root / "index.json").write_bytes((real / "index.json").read_bytes())
        if part == "index":
            (root / "index.json").unlink()
            (root / "index.json").symlink_to(real / "index.json")
        elif part == "archives":
            (root / "archives").symlink_to(real / "archives", target_is_directory=True)
        else:
            (root / "archives").mkdir()
            target = root / "archives" / archive.name
            if part == "fifo":
                os.mkfifo(target)
            else:
                target.symlink_to(archive)
    catalog = PluginCatalog(root, MemoryCatalogStore(), clock=lambda: NOW)
    with pytest.raises(CatalogError):
        if part in {"root", "index"}:
            await catalog.refresh()
        else:
            await catalog.archive(release, io.BytesIO())


@pytest.mark.parametrize("state", ["withdrawn", "revoked"])
async def test_notices_block_candidates_and_stay_visible_to_installed_users(state):
    document = catalog_document()
    entry = document["plugins"][0]
    entry["security_status"] = [
        {
            "version": "0.1.0",
            "sha256": entry["releases"][0]["sha256"],
            "state": state,
            "changed_at": document["generated_at"],
            "reason": {"tr": "Geri çekildi", "en": "Security notice"},
            "replacement_version": "0.0.9",
        }
    ]
    catalog = client(document)
    with pytest.raises(CatalogError, match="release_" + state):
        await catalog.select("example.daily", "0.1.0", host_version=HOST_VERSION)

    async def installed(version, origin):
        return await catalog.select(
            "example.daily",
            "0.1.0",
            host_version=HOST_VERSION,
            current_version=version,
            enrolled_origin=origin,
        )

    with pytest.raises(CatalogError, match="release_" + state):
        await installed("0.0.9", catalog.origin)
    with pytest.raises(CatalogError, match="release_" + state):
        await installed("0.1.0", None)
    if state == "revoked":
        with pytest.raises(CatalogError, match="release_revoked"):
            await installed("0.1.0", catalog.origin)
    else:
        _, _, release = await installed("0.1.0", catalog.origin)
        assert release["version"] == "0.1.0"
    cached = await catalog.cached()
    assert cached is not None
    pinned = cached.index["plugins"][0]
    warning = release_warnings(pinned, "0.1.0", installed=True, host_version=HOST_VERSION)
    assert warning.installed and getattr(warning, state)
    assert warning.notices[0].get("replacement_version") == "0.0.9"
    assert (
        "replacement_version"
        not in release_warnings(pinned, "0.1.0", host_version="0.4.0").notices[0]
    )
    document["generation"] += 1
    if state == "revoked":
        entry["security_status"][0]["state"] = "withdrawn"
        with pytest.raises(PluginValidationError, match="history"):
            await catalog.refresh()
    entry["security_status"] = []
    with pytest.raises(PluginValidationError, match="history"):
        await catalog.refresh()


async def test_delisting_is_separate_from_revocation_and_downgrade_needs_its_own_operation():
    document = catalog_document()
    catalog = client(document)
    with pytest.raises(CatalogError, match="distinct_downgrade"):
        await catalog.select(
            "example.daily", "0.0.9", host_version=HOST_VERSION, current_version="0.1.0"
        )
    document["plugins"][0]["listed"] = False
    document["generation"] += 1
    with pytest.raises(CatalogError, match="not_available"):
        await catalog.select("example.daily", "0.1.0", host_version=HOST_VERSION)
    warning = release_warnings(document["plugins"][0], "0.1.0", installed=True)
    assert warning.discovery_hidden and not warning.revoked and not warning.withdrawn
    _, _, release = await catalog.select(
        "example.daily",
        "0.1.0",
        host_version=HOST_VERSION,
        current_version="0.0.9",
        enrolled_origin=catalog.origin,
    )
    assert release["version"] == "0.1.0"


@pytest.mark.parametrize(
    "origin",
    [
        "http://registry.example.org/index.json",
        "https://registry.example.org/index.json?other=1",
        "https://registry.example.org/index.json#fragment",
        "https://user:secret" + chr(64) + "registry.example.org/index.json",
    ],
)
def test_invalid_configured_origins(origin):
    with pytest.raises(ValueError):
        PluginCatalog(origin, MemoryCatalogStore())


async def test_catalog_uses_shared_dns_pinning_and_redirect_validation():
    wire = Mock(status_code=302, headers={"location": "https://other.example.org/index.json"})
    transport = Mock()
    transport.open.return_value = wire
    public = Address(socket.AF_INET, str(ipaddress.IPv4Address(134744072)))
    resolver = Mock(return_value=(public,))
    http = PluginHttpClient(["raw.githubusercontent.com"], transport=transport, resolver=resolver)
    with pytest.raises(PluginHttpError, match="redirect_or_not_modified_refused"):
        await client(http=http).refresh()
    assert transport.open.call_count == 1
    assert transport.open.call_args.args[0].address == public
    wire.close.assert_called_once()
    resolver.return_value = (Address(socket.AF_INET, str(ipaddress.IPv4Address(2130706433))),)
    with pytest.raises(PluginHttpError, match="forbidden_address"):
        await client(http=http).refresh()
    assert transport.open.call_count == 1


async def test_corrupt_saved_snapshot_is_rejected_and_cas_conflicts_are_not_overwritten():
    store = MemoryCatalogStore()
    catalog = client(store=store)
    saved = await catalog.refresh()
    store.saved[RegistryIdentity(ORIGIN)] = (saved.snapshot, b"{}")
    with pytest.raises(ValueError):
        await catalog.cached()
    store.saved[RegistryIdentity(ORIGIN)] = (saved.snapshot, saved.raw)
    with pytest.raises(CatalogError, match="state_conflict"):
        await catalog.store.accept(saved.snapshot, saved.raw, previous=None)


async def test_prerelease_opt_in_api_and_host_compatibility():
    document = catalog_document()
    release = document["plugins"][0]["releases"][0]
    release["version"], release["tag"] = "0.1.0-rc.1", "v0.1.0-rc.1"
    catalog = client(document)
    with pytest.raises(CatalogError, match="prerelease_opt_in"):
        await catalog.select("example.daily", "0.1.0-rc.1", host_version=HOST_VERSION)
    await catalog.select("example.daily", "0.1.0-rc.1", host_version=HOST_VERSION, prereleases=True)
    with pytest.raises(CatalogError, match="not_compatible"):
        await catalog.select("example.daily", "0.1.0-rc.1", host_version="0.4.0", prereleases=True)


async def test_local_snapshots_expire_and_archives_never_fallback(tmp_path):
    document = catalog_document()
    (tmp_path / "index.json").write_bytes(encoded(document))
    http = MetadataHttp(document)
    catalog = PluginCatalog(
        tmp_path, MemoryCatalogStore(), http=http, clock=lambda: NOW + timedelta(hours=24)
    )
    with pytest.raises(CatalogError, match="stale_catalog"):
        await catalog.select("example.daily", "0.1.0", host_version=HOST_VERSION)
    assert not http.calls and await catalog.cached() is not None


async def test_archive_download_uses_historical_publisher_and_streams_identity_bytes():
    release = catalog_document()["plugins"][0]["releases"][0]
    wire = Mock(status_code=200, headers={"content-length": "6"})
    wire.read.side_effect = [b"arc", b"hiv", b""]
    transport = Mock()
    transport.open.return_value = wire
    public = Address(socket.AF_INET, str(ipaddress.IPv4Address(134744072)))
    http = PluginHttpClient(
        ["codeload.github.com"], transport=transport, resolver=lambda _: (public,)
    )
    output = io.BytesIO()
    await client().archive(release, output, http)
    request = transport.open.call_args.args[0]
    assert request.host == "codeload.github.com"
    assert request.target == f"/example/healthos-daily/tar.gz/{release['commit']}"
    assert output.getvalue() == b"archiv"
    wire.close.assert_called_once()


@pytest.mark.parametrize("key", ["sha256", "commit"])
async def test_unvalidated_archive_coordinates_never_reach_transport(key):
    release = catalog_document()["plugins"][0]["releases"][0]
    release[key] += "/extra"
    http = MetadataHttp(catalog_document())
    with pytest.raises(CatalogError, match="invalid_archive_coordinates"):
        await client().archive(release, io.BytesIO(), http)
    assert not http.calls


def test_default_transport_is_exact_host_and_origin_default_port_is_canonical():
    catalog = PluginCatalog("https://registry.example.org:443/catalog", MemoryCatalogStore())
    assert catalog.origin == "https://registry.example.org/catalog"
    assert catalog.http is not None
    assert catalog.http.allowed_hosts == frozenset({"registry.example.org"})
    assert catalog.http.response_limit == 4 * 1024 * 1024


async def test_quiet_registry_refreshes_every_twelve_hours_without_extending_issue_time():
    http = MetadataHttp(catalog_document())
    catalog = client(http=http)
    initial = await catalog.refresh_if_due()
    catalog.clock = lambda: NOW + timedelta(hours=11)
    assert await catalog.refresh_if_due() == initial
    assert len(http.calls) == 1
    catalog.clock = lambda: NOW + timedelta(hours=12)
    checked = await catalog.refresh_if_due()
    assert len(http.calls) == 2
    assert checked.snapshot.verified_at == NOW + timedelta(hours=12)
    assert checked.snapshot.generated_at == NOW
    catalog.clock = lambda: NOW + timedelta(hours=23, minutes=56)
    await catalog.refresh_if_due()
    assert len(http.calls) == 3


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("length", [1024, 1025])
def test_canonical_registry_identity_fits_storage(local, length):
    if local:
        prefix = "file:///"
        # URI expansion, not filesystem character count, determines storage size.
        suffix = "%C3%A9"
        count, remainder = divmod(length - len(prefix), len(suffix))
        origin = Path("/" + "é" * count + "a" * remainder)
    else:
        prefix = "https://registry.example.org/"
        origin = prefix + "a" * (length - len(prefix))
    if length > 1024:
        with pytest.raises(CatalogError, match="invalid_registry_origin"):
            PluginCatalog(origin, MemoryCatalogStore())
    else:
        assert len(PluginCatalog(origin, MemoryCatalogStore()).origin) == length


@pytest.mark.parametrize("field", ["sha256", "commit", "path", "owner_id", "generation"])
async def test_invalid_registry_tokens_do_not_become_immutable_history(field, monkeypatch):
    document = catalog_document()
    entry = document["plugins"][0]
    release = entry["releases"][0]
    release["migrations"] = [
        {
            "path": "migrations/versions/p001.py",
            "sha256": "3" * 64,
        }
    ]
    raw = encoded(document)
    if field in {"sha256", "commit", "path"}:
        value = release["migrations"][0]["path"] if field == "path" else release[field]
        bad = raw.replace(encoded(value), encoded(value + "\n"), 1)
    else:
        value = entry["publisher"][field] if field == "owner_id" else document[field]
        token = encoded(field) + b":" + encoded(value)
        bad = raw.replace(token, token + b".00000000000000001", 1)
    assert bad != raw
    http = MetadataHttp(document)
    request = AsyncMock(return_value=Response(200, {}, bad))
    monkeypatch.setattr(http, "request", request)
    store = MemoryCatalogStore()
    catalog = client(store=store, http=http)
    with pytest.raises(PluginValidationError):
        await catalog.refresh()
    assert not store.saved
    request.return_value = Response(200, {}, raw)
    assert (await catalog.refresh()).raw == raw


async def test_catalog_parses_cached_and_incoming_indexes_off_the_event_loop(monkeypatch):
    event_thread = threading.get_ident()
    original = plugin_catalog.read_index
    reads = []

    def read(raw, **kwargs):
        reads.append(threading.get_ident())
        return original(raw, **kwargs)

    monkeypatch.setattr(plugin_catalog, "read_index", read)
    catalog = client()
    await catalog.refresh()
    await catalog.cached()
    await catalog.refresh()
    assert len(reads) >= 3
    assert all(thread != event_thread for thread in reads)


async def test_local_archive_read_runs_off_the_event_loop(tmp_path, monkeypatch):
    catalog = PluginCatalog(tmp_path, MemoryCatalogStore(), clock=lambda: NOW)
    release = catalog_document()["plugins"][0]["releases"][0]
    name = f"archives/{release['sha256']}.tar.gz"
    (tmp_path / name).parent.mkdir()
    (tmp_path / name).write_bytes(b"reviewed archive")
    event_thread = threading.get_ident()
    original = plugin_catalog.copy_local

    def read(root, filename, limit, output):
        assert threading.get_ident() != event_thread
        return original(root, filename, limit, output)

    monkeypatch.setattr(plugin_catalog, "copy_local", read)
    output = io.BytesIO()
    await catalog.archive(release, output)
    assert output.getvalue() == b"reviewed archive"


@pytest.mark.parametrize("phase", ["http", "parse", "cached"])
async def test_cancelled_worker_keeps_catalog_admission(monkeypatch, phase):
    http = PluginHttpClient(["raw.githubusercontent.com"])
    catalog = client(http=http)
    raw = encoded(catalog_document())
    response = Response(200, {}, raw)
    monkeypatch.setattr(http, "perform", lambda *args: response)
    if phase == "cached":
        await catalog.refresh()
    started, finish = threading.Event(), threading.Event()
    calls = []
    original = plugin_catalog.read_catalog

    def pause_first():
        calls.append(True)
        if len(calls) == 1:
            started.set()
            assert finish.wait(5)

    def perform(*args):
        pause_first()
        return response

    def parse(*args):
        pause_first()
        return original(*args)

    if phase == "http":
        monkeypatch.setattr(http, "perform", perform)
    else:
        monkeypatch.setattr(plugin_catalog, "read_catalog", parse)
    read = catalog.cached if phase == "cached" else catalog.refresh
    first = asyncio.create_task(read())
    others = []
    try:
        assert await asyncio.to_thread(started.wait, 5)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        others = [asyncio.create_task(read()), asyncio.create_task(catalog.refresh())]
        done, _ = await asyncio.wait(others, timeout=0.1)
        assert not done and len(calls) == 1
        with pytest.raises(CatalogError, match="catalog_busy"):
            await catalog.refresh()
        if phase != "cached":
            assert await catalog.store.read(catalog.origin) is None
    finally:
        finish.set()
        results = await asyncio.gather(first, *others, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert all(
        result is not None and not isinstance(result, BaseException) for result in results[1:]
    )


async def test_concurrent_refreshes_preserve_the_snapshot_cas():
    store = MemoryCatalogStore()
    catalog = client(store=store)
    first, second = await asyncio.gather(catalog.refresh(), catalog.refresh())
    assert first.snapshot == second.snapshot
    assert await store.read(catalog.origin) == (second.snapshot, second.raw)


@pytest.mark.parametrize("status", [301, 304])
async def test_unconditional_wire_refresh_refuses_redirect_and_not_modified(status, caplog):
    wire = Mock(status_code=200, headers={"etag": '"synthetic"'})
    wire.read.side_effect = [encoded(catalog_document()), b""]
    denied = Mock(status_code=status, headers={"location": "https://other.example.org/synthetic"})
    transport = Mock()
    transport.open.side_effect = [wire, denied]
    public = Address(socket.AF_INET, str(ipaddress.IPv4Address(134744072)))
    http = PluginHttpClient(
        ["raw.githubusercontent.com"], transport=transport, resolver=lambda _: (public,)
    )
    catalog = client(http=http)
    cached = await catalog.refresh()
    with pytest.raises(PluginHttpError, match="^redirect_or_not_modified_refused$"):
        await catalog.refresh()
    assert await catalog.cached() == cached
    assert [call.args[0].headers for call in transport.open.call_args_list] == [{}, {}]
    denied.read.assert_not_called()
    denied.close.assert_called_once()
    assert "synthetic" not in caplog.text


async def test_bounded_metadata_is_rejected_before_parse_and_cas(monkeypatch):
    store = MemoryCatalogStore()
    http = MetadataHttp(catalog_document())
    monkeypatch.setattr(
        http, "request", AsyncMock(return_value=Response(200, {}, b"x" * (INDEX_BYTES + 1)))
    )
    reader = Mock(side_effect=AssertionError("must not parse"))
    monkeypatch.setattr(plugin_catalog, "read_index", reader)
    with pytest.raises(CatalogError, match="metadata_limit"):
        await client(store=store, http=http).refresh()
    reader.assert_not_called()
    assert not store.saved


@pytest.mark.parametrize("newer_first", [False, True], ids=["older-first", "newer-first"])
async def test_catalog_cas_fences_independent_clients(newer_first):
    older, newer = catalog_document(), catalog_document()
    newer["generation"] += 1
    winning_generation = (newer if newer_first else older)["generation"]

    class RacingStore(MemoryCatalogStore):
        contenders = asyncio.Barrier(2)
        committed = asyncio.Event()

        async def accept(self, snapshot, raw, *, previous):
            if previous is None:
                await self.contenders.wait()
                if snapshot.generation != winning_generation:
                    await self.committed.wait()
            await super().accept(snapshot, raw, previous=previous)
            self.committed.set()

    store = RacingStore()
    older_client, newer_client = client(older, store=store), client(newer, store=store)
    older_result, newer_result = await asyncio.wait_for(
        asyncio.gather(older_client.refresh(), newer_client.refresh(), return_exceptions=True),
        timeout=10,
    )
    winner, loser = (newer_result, older_result) if newer_first else (older_result, newer_result)
    assert isinstance(loser, CatalogError) and str(loser) == "catalog_state_conflict"
    current = await client(store=store).cached()
    assert current is not None and current == winner
    assert current.snapshot.generation == winning_generation

    latest = await newer_client.refresh()
    assert latest.snapshot.generation == newer["generation"]
    with pytest.raises(CatalogError, match="^catalog_rollback$"):
        await older_client.refresh()
    assert await client(store=store).cached() == latest
