"""Remove through the real local helper, after owner admission and a fresh boot."""

import fcntl
from dataclasses import asdict, replace

import pytest
from sqlalchemy import insert, select
from test_pg_plugin_ddl_role import roles as ddl_roles  # noqa: F401
from test_pg_plugin_migration_worker import consent
from test_plugin_migration_worker import connected_request, prepare

from app.models.plugins import InstalledPlugin, PluginAudit, PluginVersion
from app.services.operations.plugin_state import ActivationRequest
from scripts.plugin_migration_protocol import HelperError, RetirementRequest

pytestmark = pytest.mark.integration


async def test_remove_requires_restarted_owner_and_preserves_shared_or_in_use_trees(
    request, tmp_path, pg_sessions
):
    _, helper, _, runtime, _ = request.getfixturevalue("ddl_roles")
    config, migration, row = prepare(tmp_path, with_migration=True)
    config = replace(config, runtime_role=runtime)
    config.credential_file.touch(mode=0o600)
    config.credential_file.write_text(helper.url.render_as_string(hide_password=False))
    migration, state, lease = await consent(pg_sessions, config, row, migration)
    archive = config.code_root / migration.archive_hash
    proof = config.code_root / (migration.archive_hash + ".tree-sha256")
    graph = connected_request(config, migration)
    await state.mark_pending_restart(lease, resolved_graph=graph)
    await state.publish_pointer(lease)
    lease = await state.recover(boot_generation=lease.boot_generation + 1)
    ready = await state.begin_start(lease)
    await state.finish_ready(lease, ready)
    removal = await state.admit(
        ActivationRequest(
            lease.plugin_id,
            "remove",
            "operator",
            "operator",
            "remove",
            "d" * 64,
        ),
        boot_generation=lease.boot_generation,
    )
    lease = removal.lease
    assert lease is not None
    retired = RetirementRequest(**asdict(lease))
    # Removing works without a catalog or package fetch. The app supplies no hashes or path.
    config = replace(config, registry="off")
    with pytest.raises(HelperError, match="stale_operation"):
        connected_request(config, retired)
    assert archive.is_dir()
    await state.mark_pending_restart(lease)
    await state.publish_pointer(lease)
    resumed = await state.recover(boot_generation=lease.boot_generation + 1)
    ready = await state.begin_start(resumed)
    with pytest.raises(HelperError, match="stale_operation"):
        connected_request(config, retired)
    retired = RetirementRequest(**asdict(resumed))
    with proof.open("rb") as active_process:
        fcntl.flock(active_process, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with pytest.raises(HelperError, match="candidate_in_use"):
            connected_request(config, retired)
    assert archive.is_dir() and proof.is_file()
    other = "other.synthetic"
    async with pg_sessions.begin() as session:
        table = PluginVersion.__table__
        version = (
            (await session.execute(select(table).where(table.c.plugin_id == lease.plugin_id)))
            .mappings()
            .one()
        )
        session.add(
            InstalledPlugin(
                id=other,
                current_version=version["version"],
                state="active",
                enabled=True,
                registry_identity="off",
            )
        )
        await session.flush()
        await session.execute(insert(table).values(**(dict(version) | {"plugin_id": other})))
    assert connected_request(config, retired) == ()
    assert archive.is_dir() and proof.is_file()
    async with pg_sessions.begin() as session:
        installation = await session.get(InstalledPlugin, other)
        installation.desired_version = installation.current_version
        installation.current_version = None
    assert connected_request(config, retired) == ()
    assert archive.is_dir() and proof.is_file()
    await state.finish_ready(resumed, ready)
    with pytest.raises(HelperError, match="stale_operation"):
        connected_request(config, retired)
    # The first removal released the global slot. The remaining owner can now retire this digest.
    removal = await state.admit(
        ActivationRequest(other, "remove", "operator", "operator", "remove", "d" * 64),
        boot_generation=resumed.boot_generation,
    )
    last = removal.lease
    assert last is not None
    await state.mark_pending_restart(last)
    await state.publish_pointer(last)
    last = await state.recover(boot_generation=last.boot_generation + 1)
    last_ready = await state.begin_start(last)
    last_request = RetirementRequest(**asdict(last))
    with proof.open("rb") as active_process:
        fcntl.flock(active_process, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with pytest.raises(HelperError, match="candidate_in_use"):
            connected_request(config, last_request)
    assert archive.is_dir() and proof.is_file()
    assert connected_request(config, last_request) == ()
    assert not archive.exists() and not proof.exists()
    assert connected_request(config, last_request) == ()
    await state.finish_ready(last, last_ready)
    async with pg_sessions() as session:
        assert (await session.get(InstalledPlugin, lease.plugin_id)).state == "removed"
        assert (await session.get(InstalledPlugin, other)).state == "removed"
        assert (
            await session.get(PluginVersion, (other, version["version"]))
        ).archive_sha256 == migration.archive_hash
        assert (
            await session.scalar(
                select(PluginVersion.archive_sha256).where(
                    PluginVersion.plugin_id == lease.plugin_id
                )
            )
            == migration.archive_hash
        )
        assert (
            "remove"
            in (
                await session.scalars(
                    select(PluginAudit.action).where(PluginAudit.plugin_id == lease.plugin_id)
                )
            ).all()
        )
