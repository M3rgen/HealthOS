"""Management API service refusals that need no plugin process or registry download."""

from types import SimpleNamespace

import pytest
from test_plugin_state import OTHER, PLUGIN, activate_release, seed_catalog
from test_plugin_state import storage as storage

from app.models.plugins import InstalledPlugin
from app.services.operations.plugin_management import (
    ManagementError,
    ManagementPolicy,
    PluginManagement,
)
from app.services.operations.plugin_settings import ReceiverGrants
from app.services.operations.plugin_state import PluginStateStore


class State:
    def __init__(self, sessions, replayed=None):
        self.sessions = sessions
        self.replayed = replayed
        self.admitted = []

    async def replay(self, request):
        return self.replayed

    async def admit(self, request, *, boot_generation):
        self.admitted.append(request)
        return SimpleNamespace(lease=None, operation={"id": "op"})

    async def status(self, operation_id, *, actor):
        return {"id": operation_id, "stage": "done", "status": "succeeded"}


def management(sessions, *, safe_mode=False, grants=None, state=None):
    lifecycle = SimpleNamespace(
        state=state or State(sessions),
        configuration=SimpleNamespace(),
        safe_mode=safe_mode,
        boot_generation=1,
    )
    return PluginManagement(SimpleNamespace(), lifecycle, ManagementPolicy("0.3.0"), grants=grants)


async def test_source_status_decorates_only_active_plugins_and_tolerates_failures(storage):
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    request, release, manifest = await seed_catalog(sessions)
    await activate_release(store, request, release, manifest, boot=1)
    service = management(sessions)
    calls = []

    async def source_status(owner):
        calls.append(owner)
        return "ok"

    service.source_status = source_status
    rows = {row["id"]: row for row in await service.installed()}
    assert rows[PLUGIN]["source_status"] == "ok" and "source_status" not in rows[OTHER]
    assert calls == [PLUGIN]

    async def failing(owner):
        raise RuntimeError("synthetic")

    service.source_status = failing
    assert "source_status" not in {row["id"]: row for row in await service.installed()}[PLUGIN]

    async def unknown(owner):
        return None

    service.source_status = unknown
    assert "source_status" not in {row["id"]: row for row in await service.installed()}[PLUGIN]


async def test_unknown_release_and_uninstalled_target_are_refused(storage):
    sessions, _ = storage
    service = management(sessions)
    with pytest.raises(ManagementError, match="^release_not_found$"):
        await service.release(PLUGIN, "0.1.0")
    with pytest.raises(ManagementError, match="^release_not_found$"):
        await service.release(OTHER, "0.1.0")
    with pytest.raises(ManagementError, match="^plugin_not_installed$"):
        await service.target(OTHER, "session", None)
    assert await service.enrollment("example.absent") == (None, None)


def test_preview_without_material_is_unavailable():
    preview = SimpleNamespace(material=None)
    with pytest.raises(ManagementError, match="^candidate_unavailable$"):
        PluginManagement.setup_material(preview)


async def test_activation_requires_supported_runtime(storage):
    sessions, _ = storage
    service = management(sessions)

    async def unsupported(session):
        return False

    service.supported = unsupported
    with pytest.raises(ManagementError, match="^unsupported_runtime$"):
        await service.activate(OTHER, "disable", "session", "key", None)


async def test_replayed_pending_activation_requests_restart(storage):
    sessions, _ = storage
    replayed = {"id": "op", "stage": "pending_restart", "status": "running"}
    service = management(sessions, state=State(sessions, replayed))
    restarts = []

    async def restart(operation_id, actor):
        restarts.append((operation_id, actor))

    service.request_restart = restart
    assert await service.activate(OTHER, "enable", "session", "key", "handle") == replayed
    assert restarts == [("op", "session")]


@pytest.mark.parametrize(
    ("action", "handle", "safe", "code"),
    [
        ("disable", "handle", False, "unexpected_candidate"),
        ("enable", None, False, "candidate_required"),
        ("install", "handle", True, "safe_mode"),
    ],
)
async def test_activation_shape_is_checked_before_admission(storage, action, handle, safe, code):
    sessions, _ = storage
    state = State(sessions)
    service = management(sessions, safe_mode=safe, state=state)
    with pytest.raises(ManagementError, match=f"^{code}$"):
        await service.activate(OTHER, action, "session", "key", handle)
    assert state.admitted == []


async def test_maintenance_activation_without_lease_reports_operation(storage):
    sessions, _ = storage
    state = State(sessions)
    service = management(sessions, state=state)
    result = await service.activate(OTHER, "disable", "session", "key", None)
    assert result == {"id": "op", "stage": "done", "status": "succeeded"}
    assert [request.action for request in state.admitted] == ["disable"]


def test_confirmation_tokens_are_bound_and_short_lived(storage):
    sessions, _ = storage
    service = management(sessions)
    token = service.confirmation("session", "receiver", ["evidence"])
    assert service.confirmation("session", "receiver", ["evidence"], token) == token
    for session, evidence, candidate in (
        ("other", ["evidence"], token),
        ("session", ["changed"], token),
        ("session", ["evidence"], "not-a-deadline.x"),
        ("session", ["evidence"], "1." + token.partition(".")[2]),
    ):
        with pytest.raises(ManagementError, match="^confirmation_unavailable$"):
            service.confirmation(session, "receiver", evidence, candidate)


async def test_receiver_management_requires_grants_and_known_receiver(storage, tmp_path):
    sessions, _ = storage
    with pytest.raises(ManagementError, match="^management_unavailable$"):
        await management(sessions).receiver(OTHER, "daily", "session")
    service = management(sessions, grants=ReceiverGrants(sessions, tmp_path / "grants"))
    with pytest.raises(ManagementError, match="^receiver_not_found$"):
        await service.receiver(OTHER, "daily", "session")


async def test_receiver_confirmation_without_grantable_target_is_refused(storage, tmp_path):
    sessions, pointers = storage
    store = PluginStateStore(sessions, pointers)
    request, release, manifest = await seed_catalog(sessions)
    await activate_release(store, request, release, manifest, boot=1)
    secrets = SimpleNamespace(read=lambda name: _none())
    service = management(sessions, grants=ReceiverGrants(sessions, tmp_path / "grants"))
    service.config = SimpleNamespace(secrets=lambda plugin_id, manifest: secrets)
    status = await service.receiver(PLUGIN, "daily", "session")
    assert status["granted"] is False and status["endpoint"] is None
    with pytest.raises(ManagementError, match="^confirmation_unavailable$"):
        await service.receiver(PLUGIN, "daily", "session", confirm="1.x")
    async with sessions() as session:
        assert (await session.get(InstalledPlugin, PLUGIN)).state == "active"


async def _none():
    return None
