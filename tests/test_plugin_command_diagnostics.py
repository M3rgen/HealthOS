"""CLI diagnostics map failures to fixed codes and exit statuses without private details."""

import asyncio
import json
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

from app.cli import plugin_commands
from app.cli.plugin_authoring import AuthoringError
from app.cli.plugin_commands import PluginCommands, dependencies, diagnostic, plugin_app
from app.cli.plugin_development import PluginCommandError
from app.cli.plugin_operator import CoreRecovery
from app.core.plugin_operation_errors import IngressError
from app.core.plugin_wire import WorkerCode
from app.services.operations.plugin_operator_actions import OutcomeNotUnknown
from app.services.operations.plugin_operator_reads import (
    InvalidImportReceipt,
    InvalidOutcomeReceipt,
)
from app.services.operations.plugin_process_watch import OutcomeUnknown, WorkerUnavailable
from app.services.operations.plugin_settings import PluginSettingsError


def unavailable(*args, **kwargs):
    raise AssertionError("unrelated host capability requested")


def invoke(*args, **capabilities):
    commands = PluginCommands(
        capabilities.pop("operator", unavailable),
        capabilities.pop("recovery", unavailable),
        capabilities.pop("development", unavailable),
        **capabilities,
    )
    return CliRunner().invoke(plugin_app, [str(value) for value in args], obj=commands)


@pytest.mark.parametrize(
    ("error", "code", "status"),
    [
        (PluginCommandError("custom_code", 3), "custom_code", 3),
        (AuthoringError("tag_version_mismatch"), "tag_version_mismatch", 2),
        (PluginSettingsError("secret_not_set"), "secret_not_set", 2),
        (PluginSettingsError("secret_unavailable"), "secret_unavailable", 1),
        (PluginSettingsError("private /path detail"), "plugin_configuration_unavailable", 1),
        (IngressError(400, "invalid_file"), "invalid_file", 2),
        (IngressError(503, "import_busy"), "import_busy", 1),
        (IngressError(500, "private detail"), "import_failed", 1),
        (InvalidOutcomeReceipt(), "invalid_outcome_receipt", 2),
        (InvalidImportReceipt(), "invalid_import_receipt", 1),
        (OutcomeNotUnknown(), "outcome_not_unknown", 1),
        (KeyboardInterrupt(), "plugin_command_interrupted", 1),
        (asyncio.CancelledError(), "plugin_command_interrupted", 1),
        (RuntimeError("private detail"), "plugin_command_failed", 1),
    ],
)
def test_diagnostic_maps_failures_to_fixed_codes(capsys, error, code, status):
    with pytest.raises(typer.Exit) as exit_info:
        with diagnostic():
            raise error
    assert exit_info.value.exit_code == status
    captured = capsys.readouterr()
    assert captured.err.strip() == code and "private" not in captured.err


def test_diagnostic_passes_success_through(capsys):
    with diagnostic():
        pass
    assert capsys.readouterr().err == ""


def test_commands_require_bound_plugin_runtime():
    ctx = SimpleNamespace(find_object=lambda kind: None)
    with pytest.raises(PluginCommandError, match="^plugin_runtime_unavailable$"):
        dependencies(ctx)


def test_status_uses_retained_reader_without_loading_operator():
    calls = []

    async def reader(owner):
        calls.append(owner)
        return {"installed": True, "active": False}

    result = invoke("status", "example.daily", status_reader=reader)
    assert result.exit_code == 0 and calls == ["example.daily"]
    assert json.loads(result.stdout) == {"active": False, "installed": True}


def test_metric_history_requires_history_capability():
    result = invoke("metric-history", "example.daily", "score")
    assert result.exit_code == 1 and "plugin_runtime_unavailable" in result.stderr


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (OutcomeUnknown(), "outcome_unknown"),
        (WorkerUnavailable(WorkerCode.CRASHED), "replay_unavailable"),
    ],
)
def test_replay_worker_failures_have_operator_codes(failure, code):
    class Operator:
        async def replay(self, owner, day):
            raise failure

    result = invoke("replay", "example.daily", "--since", "2026-11-01", operator=Operator)
    assert result.exit_code == 1 and result.stderr.strip() == code


@pytest.mark.parametrize(("opened", "raises"), [(True, False), (False, False), (False, True)])
def test_share_prefers_browser_on_terminal_and_falls_back_to_link(monkeypatch, opened, raises):
    url = "https://github.com/example/issues/new?template=share.yml"
    monkeypatch.setattr(plugin_commands.plugin_authoring, "share_project", lambda path, tag: url)
    monkeypatch.setattr(plugin_commands.sys.stdout, "isatty", lambda: True, raising=False)

    def open_tab(target):
        assert target == url
        if raises:
            raise OSError("synthetic")
        return opened

    monkeypatch.setattr(plugin_commands.webbrowser, "open_new_tab", open_tab)
    output = []
    monkeypatch.setattr(
        plugin_commands.typer, "echo", lambda message="", err=False: output.append((message, err))
    )
    plugin_commands.share(plugin_commands.Path("project"), tag="v0.1.0")
    if opened:
        assert output == [("Review the public fields and submit the issue in your browser.", True)]
    else:
        assert output[-1] == (url, False)


class Lifecycle:
    def __init__(self, *, safe_mode=True, lease=True, status="disabled"):
        self.safe_mode = safe_mode
        self.boot_generation = 4
        self.result = SimpleNamespace(status=status)
        self.requests = []
        granted = SimpleNamespace(operation_id="op", boot_generation=5) if lease else None

        async def admit(request, *, boot_generation, core_repair):
            self.requests.append((request, boot_generation, core_repair))
            return SimpleNamespace(lease=granted)

        self.state = SimpleNamespace(admit=admit)

    async def stage(self, lease):
        return self.result


async def test_core_recovery_requires_safe_mode():
    with pytest.raises(PluginCommandError, match="^safe_mode_required$"):
        await CoreRecovery(Lifecycle(safe_mode=False)).apply("example.daily", "disable")


async def test_core_recovery_reports_unavailable_activation_and_failed_stage():
    with pytest.raises(PluginCommandError, match="^activation_unavailable$"):
        await CoreRecovery(Lifecycle(lease=False)).apply("example.daily", "disable")
    with pytest.raises(PluginCommandError, match="^recovery_failed$"):
        await CoreRecovery(Lifecycle(status="failed")).apply("example.daily", "remove")


async def test_core_recovery_stages_repair_under_new_boot_generation():
    lifecycle = Lifecycle()
    result = await CoreRecovery(lifecycle).apply("example.daily", "remove")
    assert result == {"operation_id": "op", "status": "disabled"}
    [(request, boot, repair)] = lifecycle.requests
    assert (request.plugin_id, request.action, boot, repair) == ("example.daily", "remove", 4, True)
    assert lifecycle.boot_generation == 5
