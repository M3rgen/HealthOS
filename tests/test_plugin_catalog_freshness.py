"""Catalog freshness, cached state integrity and local file reads refuse unsafe states."""

import asyncio
import io
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_plugin_archives import local_catalog
from test_plugin_catalog import NOW, MemoryCatalogStore

from app.services.operations import plugin_catalog
from app.services.operations.plugin_catalog import (
    CatalogError,
    PluginCatalog,
    await_worker,
    copy_local,
    read_local,
)


def test_default_clock_is_timezone_aware():
    now = plugin_catalog.utc_now()
    assert now.tzinfo is UTC and abs((datetime.now(UTC) - now).total_seconds()) < 5


@pytest.mark.parametrize("name", ["../index.json", "/absolute.json", "./index.json"])
def test_local_reads_refuse_relative_components(tmp_path, name):
    with pytest.raises(CatalogError, match="^invalid_local_path$"):
        read_local(tmp_path, name, 1024)


def test_local_reads_refuse_large_special_or_missing_files(tmp_path):
    (tmp_path / "big").write_bytes(b"x" * 32)
    with pytest.raises(CatalogError, match="^invalid_local_file$"):
        read_local(tmp_path, "big", 16)
    (tmp_path / "folder").mkdir()
    with pytest.raises(CatalogError, match="^invalid_local_file$"):
        read_local(tmp_path, "folder", 16)
    with pytest.raises(CatalogError, match="^local_file_unavailable$"):
        read_local(tmp_path, "absent", 16)
    (tmp_path / "link").symlink_to(tmp_path / "big")
    with pytest.raises(CatalogError, match="^local_file_unavailable$"):
        read_local(tmp_path, "link", 64)


def test_local_file_growing_past_limit_while_read_is_refused(tmp_path, monkeypatch):
    (tmp_path / "file").write_bytes(b"x" * 8)
    real_fstat = plugin_catalog.os.fstat

    def understated(fd):
        info = real_fstat(fd)
        return type("Info", (), {"st_mode": info.st_mode, "st_size": 0})()

    monkeypatch.setattr(plugin_catalog.os, "fstat", understated)
    output = io.BytesIO()
    with pytest.raises(CatalogError, match="^local_file_limit$"):
        copy_local(tmp_path, "file", 4, output)


async def test_cancelled_waiter_keeps_worker_until_it_finishes():
    release = asyncio.Event()
    finished = []

    async def work():
        await release.wait()
        finished.append(True)
        raise RuntimeError("synthetic worker failure")

    waiter = asyncio.create_task(await_worker(work()))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.sleep(0)
    assert not waiter.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert finished == [True]


async def accepted_view(tmp_path):
    catalog, _, _ = local_catalog(tmp_path, clock=lambda: NOW)
    return catalog, await catalog.refresh()


async def test_freshness_requires_enabled_matching_current_registry(tmp_path):
    catalog, view = await accepted_view(tmp_path)
    catalog.require_fresh(view)
    off = PluginCatalog("off", MemoryCatalogStore(), clock=lambda: NOW)
    with pytest.raises(CatalogError, match="^registry_off$"):
        off.require_fresh(view)
    other = replace(view, snapshot=replace(view.snapshot, registry="https://other.example/i.json"))
    with pytest.raises(CatalogError, match="^origin_reenrollment_required$"):
        catalog.require_fresh(other)
    future = replace(view, snapshot=replace(view.snapshot, generated_at=NOW + timedelta(hours=1)))
    with pytest.raises(CatalogError, match="^future_catalog$"):
        catalog.require_fresh(future)
    stale = replace(view, snapshot=replace(view.snapshot, generated_at=NOW - timedelta(days=2)))
    with pytest.raises(CatalogError, match="^stale_catalog$"):
        catalog.require_fresh(stale)


async def test_enabled_catalog_refuses_other_retained_origin(tmp_path):
    catalog, _ = await accepted_view(tmp_path)
    with pytest.raises(CatalogError, match="^origin_reenrollment_required$"):
        await catalog.cached(retained_origin="https://other.example/index.json")
    assert (await catalog.cached()).snapshot.registry == catalog.origin


async def test_off_mode_reads_retained_origin_snapshot(tmp_path):
    catalog, view = await accepted_view(tmp_path)
    off = PluginCatalog("off", catalog.store, clock=lambda: NOW)
    assert (await off.cached(retained_origin=catalog.origin)).snapshot == view.snapshot
    assert await off.cached() is None
    with pytest.raises(CatalogError, match="^registry_off$"):
        await off.refresh()


@pytest.mark.parametrize("change", ["digest", "generation", "generated_at", "registry"])
async def test_cached_snapshot_must_match_its_bytes(tmp_path, change):
    catalog, view = await accepted_view(tmp_path)
    snapshot, raw = catalog.store.saved[catalog.origin]
    if change == "digest":
        snapshot = replace(snapshot, digest="0" * 64)
    elif change == "generation":
        snapshot = replace(snapshot, generation=snapshot.generation + 1)
    elif change == "generated_at":
        snapshot = replace(snapshot, generated_at=snapshot.generated_at - timedelta(seconds=1))
    else:
        snapshot = replace(snapshot, registry="https://other.example/index.json")
    catalog.store.saved[catalog.origin] = (snapshot, raw)
    with pytest.raises(CatalogError, match="^corrupt_catalog_state$"):
        await catalog.cached()
