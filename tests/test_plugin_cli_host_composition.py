"""CLI host composition honours safe mode and always shuts the plugin host down."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.cli import plugin_host
from app.cli.plugin_commands import PluginCommands
from app.cli.plugin_development import PluginCommandError
from app.cli.plugin_operator import CoreRecovery
from app.core.plugin_types import PluginStateError
from app.services.operations.metric_history_store import MetricHistoryStore


class Host:
    def __init__(self, load_error=None):
        self.load_error = load_error
        self.events = []
        self.operator = SimpleNamespace(name="operator")
        self.lifecycle = SimpleNamespace(name="lifecycle")

    async def load_operator(self, owner):
        self.events.append(("load", owner))
        if self.load_error is not None:
            raise self.load_error

    async def status(self, owner, *, retained_only):
        self.events.append(("status", owner, retained_only))
        return {"installed": True}

    async def shutdown(self):
        self.events.append("shutdown")


@pytest.fixture
def composition(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    settings = SimpleNamespace(
        healthos_plugin_state_dir=state, healthos_plugins_safe_mode=False, production=False
    )
    built = []
    host = Host()

    @asynccontextmanager
    async def lifespan(settings_value, factory):
        assert settings_value is settings
        yield "sessions"

    def build(settings_value, sessions, *, safe_mode):
        built.append(safe_mode)
        return host

    monkeypatch.setattr(plugin_host, "database_lifespan", lifespan)
    monkeypatch.setattr(plugin_host, "plugin_host", build)
    monkeypatch.setattr(
        plugin_host,
        "context",
        SimpleNamespace(settings=lambda: settings, session_factory=lambda: None),
    )
    return SimpleNamespace(settings=settings, host=host, built=built, state=state)


def test_safe_marker_reflects_operator_switch(tmp_path):
    assert not plugin_host.safe_marker(tmp_path)
    (tmp_path / "safe-mode").touch()
    assert plugin_host.safe_marker(tmp_path)


async def test_retained_status_reads_without_loading_code(composition):
    assert await plugin_host.retained_status("example.daily") == {"installed": True}
    assert composition.host.events == [("status", "example.daily", True)]
    assert composition.built == [False]


async def test_operator_loads_requested_plugin_and_shuts_down(composition):
    async with plugin_host.operator("example.daily") as operator:
        assert operator is composition.host.operator
    assert composition.host.events == [("load", "example.daily"), "shutdown"]


async def test_operator_without_owner_does_not_load_plugin_code(composition):
    async with plugin_host.operator() as operator:
        assert operator is composition.host.operator
    assert composition.host.events == ["shutdown"]


async def test_operator_for_plugin_is_refused_in_safe_mode(composition):
    (composition.state / "safe-mode").touch()
    with pytest.raises(PluginCommandError, match="^safe_mode_active$"):
        async with plugin_host.operator("example.daily"):
            pytest.fail("safe mode loaded plugin code")
    assert composition.built == []
    async with plugin_host.operator():
        pass
    assert composition.built == [True]


async def test_busy_worker_has_operator_code_and_other_errors_propagate(composition):
    composition.host.load_error = PluginStateError("worker_in_use")
    with pytest.raises(PluginCommandError, match="^worker_in_use$"):
        async with plugin_host.operator("example.daily"):
            pytest.fail("busy worker yielded an operator")
    composition.host.load_error = PluginStateError("candidate_invalidated")
    with pytest.raises(PluginStateError, match="^candidate_invalidated$"):
        async with plugin_host.operator("example.daily"):
            pytest.fail("invalid worker yielded an operator")
    assert composition.host.events.count("shutdown") == 2


async def test_recovery_always_uses_safe_mode(composition):
    async with plugin_host.recovery() as recovery:
        assert isinstance(recovery, CoreRecovery)
        assert recovery.lifecycle is composition.host.lifecycle
    assert composition.built == [True] and composition.host.events == ["shutdown"]


async def test_metric_history_store_is_bound_to_sessions(composition):
    async with plugin_host.metric_history() as store:
        assert isinstance(store, MetricHistoryStore)
        assert store._sessions == "sessions"


def test_development_host_reflects_safe_switch(composition):
    assert plugin_host.development().safe_mode is False
    composition.settings.healthos_plugins_safe_mode = True
    assert plugin_host.development().safe_mode is True


def test_bind_commands_keeps_existing_binding():
    ctx = SimpleNamespace(obj=None, find_object=lambda kind: None)
    plugin_host.bind_commands(ctx)
    assert isinstance(ctx.obj, PluginCommands)
    assert ctx.obj.status_reader is plugin_host.retained_status
    existing = ctx.obj
    ctx = SimpleNamespace(obj="unchanged", find_object=lambda kind: existing)
    plugin_host.bind_commands(ctx)
    assert ctx.obj == "unchanged"
