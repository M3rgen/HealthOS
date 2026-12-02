"""Real socket admission, independent archive fetch, fenced PostgreSQL DDL and publication."""

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from support.plugin_migration_bundle import SCHEMA, TABLE
from test_pg_plugin_ddl_role import roles as ddl_roles  # noqa: F401
from test_plugin_archives import click, details
from test_plugin_migration_worker import connected_request, prepare
from test_plugin_models import OWNER

from app.models.plugins import InstalledPlugin
from app.services.operations.plugin_catalog import PluginCatalog
from app.services.operations.plugin_install import PluginPreflight, PreviewStore
from app.services.operations.plugin_state import (
    ActivationPointers,
    ActivationRequest,
    DatabaseCatalogStore,
    PluginStateStore,
)
from scripts import plugin_migration_worker as worker
from scripts.plugin_migration_protocol import HelperError

pytestmark = pytest.mark.integration


async def consent(pg_sessions, config, row, request, *, mark_migrating=True):
    catalog = PluginCatalog(config.registry, DatabaseCatalogStore(pg_sessions))
    service = PluginPreflight(catalog, PreviewStore(), config.code_root.parent / "preview")
    preview = await details(service)
    state = PluginStateStore(pg_sessions, ActivationPointers(config.code_root.parent / "pointers"))

    async def admit(identity, key):
        activation = ActivationRequest(
            OWNER, "install", "operator", "operator", key, "c" * 64, identity, reenroll=True
        )
        return await state.admit(activation, boot_generation=request.boot_generation)

    approved = await click(service, preview.candidate.handle, admit)
    lease = approved.lease
    assert lease is not None
    _, _, release = await catalog.select(OWNER, row["candidate"]["version"], host_version="0.3.1")
    await state.record_release(lease, release, row["manifest_bytes"], checker_version="fixture")
    if mark_migrating:
        await state.mark_migrating(lease)
    return (
        replace(
            request,
            operation_id=lease.operation_id,
            generation=lease.generation,
            fencing_token=lease.fencing_token,
        ),
        state,
        lease,
    )


async def test_socket_fresh_archive_ddl_recovery_and_publication(request, tmp_path, pg_sessions):
    admin, helper, app, runtime, _ = request.getfixturevalue("ddl_roles")
    config, request, row = prepare(tmp_path, with_migration=True)
    config = replace(config, runtime_role=runtime)
    config.credential_file.touch(mode=0o600)
    config.credential_file.write_text(helper.url.render_as_string(hide_password=False))
    request, state, lease = await consent(pg_sessions, config, row, request)
    root = config.code_root / request.archive_hash
    try:
        with pytest.raises(HelperError, match="^stale_operation$"):
            connected_request(config, replace(request, fencing_token=request.fencing_token + 1))
        assert not root.exists()
        graph = connected_request(config, request)
        assert [r["revision"] for r in graph] == ["p1"]
        inode = root.stat().st_ino
        assert (root / "versions/daily.py").stat().st_mode & 0o777 == 0o444
        assert connected_request(config, request) == graph
        assert root.stat().st_ino == inode
        with app.begin() as conn:
            conn.exec_driver_sql(f"INSERT INTO {SCHEMA}.{TABLE}(id) VALUES (17)")
            assert conn.exec_driver_sql(f"SELECT id FROM {SCHEMA}.{TABLE}").scalar_one() == 17
        with admin.connect() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT count(*) FROM public.plugin_applied_revisions"
                ).scalar_one()
                == 1
            )
            assert (
                conn.scalar(
                    select(InstalledPlugin.current_version).where(InstalledPlugin.id == OWNER)
                )
                is None
            )
        (Path(config.registry) / "archives" / (request.archive_hash + ".tar.gz")).unlink()
        with pytest.raises(HelperError, match="^archive_unavailable$"):
            connected_request(config, request)
        assert root.stat().st_ino == inode
        await state.mark_pending_restart(lease, resolved_graph=graph)
        assert state.pointers.read(OWNER) is None
    finally:
        worker.unseal_directories(root)
