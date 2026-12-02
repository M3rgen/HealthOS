"""The runtime attestation's own guards: version, binary identity, failure mapping, helpers.

The CLI is the scripted peer of tests/test_codex_probe_decisions.py (tests/support/probe_cli.py,
a Python file) for the version and catalog it reports; the full probe is replaced where a
test is about the attestation wrapper, not the measured boundaries.
"""

import json
import shutil
import sys
from pathlib import Path

import pytest

from app.services.umay import codex_bridge_policy as policy
from app.services.umay import codex_runtime_probe as probe
from app.services.umay.codex_runtime_rpc import CHILD_MARKER, ProbeError

CLI = Path(__file__).parent / "support" / "probe_cli.py"


@pytest.fixture
def cli(tmp_path):
    """A private copy of the scripted CLI, so a test may change the measured binary."""
    copy = tmp_path / "probe_cli.py"
    shutil.copyfile(CLI, copy)
    return copy


def attest(cli, mode, work):
    command = [sys.executable, str(cli), mode, str(cli.parent)]
    return probe.attest(command, cli, policy.bridge_config, work)


def test_an_unverified_cli_version_is_refused_and_cleaned_up(cli, tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "probe_runtime", pytest.fail)
    work = tmp_path / "work"
    with pytest.raises(ProbeError, match="Codex CLI 0.0.1 is not a verified bridge runtime"):
        attest(cli, "version", work)
    assert list(work.iterdir()) == []


def test_a_binary_replaced_during_the_probe_is_refused(cli, tmp_path, monkeypatch):
    async def replaced(command, config_text, catalog_text, root):
        assert config_text and json.loads(catalog_text)
        cli.write_text(cli.read_text() + "\n# replaced\n")
        return {"passed": True, "failures": []}

    monkeypatch.setattr(probe, "probe_runtime", replaced)
    with pytest.raises(ProbeError, match="binary changed during verification"):
        attest(cli, "safe", tmp_path / "work")


def test_unexpected_failures_are_refused_by_type_only(cli, tmp_path, monkeypatch):
    async def crashing(command, config_text, catalog_text, root):
        raise KeyError("synthetic detail")

    monkeypatch.setattr(probe, "probe_runtime", crashing)
    with pytest.raises(ProbeError) as refused:
        attest(cli, "safe", tmp_path / "work")
    assert str(refused.value) == "runtime probe failed (KeyError)"
    assert list((tmp_path / "work").iterdir()) == []


def test_a_passing_probe_reports_the_runtime_and_its_catalog(cli, tmp_path, monkeypatch):
    async def passing(command, config_text, catalog_text, root):
        return {"passed": True, "failures": []}

    monkeypatch.setattr(probe, "probe_runtime", passing)
    report = attest(cli, "safe", tmp_path / "work")
    assert report["runtime"]["cli_version"] == "0.161.0"
    assert report["runtime"]["cli_sha256"] == probe.sha256_file(cli)
    assert json.loads(report["catalog_text"])


def test_thread_parameters_take_an_explicit_configuration_as_given():
    default = probe.probe_thread_params()
    assert default["config"] != {"model": "x"}
    # An older launcher's thread settings replace the policy's, unchanged.
    assert probe.probe_thread_params({"model": "x"})["config"] == {"model": "x"}


@pytest.mark.parametrize(
    ("item", "child"),
    [
        ({"type": "agent_message", "content": "encrypted"}, True),
        ({"type": "message", "role": "user", "content": [{"text": CHILD_MARKER}]}, True),
        ({"type": "message", "role": "user", "content": [{"text": "parent"}]}, False),
        ({"type": "message", "role": "assistant", "content": CHILD_MARKER}, False),
        ({"type": "function_call", "arguments": CHILD_MARKER}, False),
        ("not an item", False),
    ],
)
def test_a_child_request_is_recognised_by_its_task_message(item, child):
    assert probe.child_prompt({"input": [item]}) is child
    assert probe.child_prompt({}) is False


def test_the_loopback_control_listens_before_the_sandbox_is_tested(local_sockets):
    # The control connects to its own listener before handing out the port.
    with probe.loopback_control() as port:
        assert 0 < port < 65536
