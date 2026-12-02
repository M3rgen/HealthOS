"""The plugin bridge probe's own decisions, without the real Codex CLI.

The full measurement starts the installed CLI app-server (tests/e2e/plugin_bridge_probe.py);
these tests cover what the probe decides around it: synthetic arguments, stale and extra
thread refusals, the held tool call, cancellation evidence and the error mapping.
"""

import json
import threading
from copy import deepcopy

import pytest

from app.services.umay import plugin_bridge_probe as probe
from app.services.umay.codex_chat_thread import chat_thread_params
from app.services.umay.codex_runtime_rpc import ProbeError


def schema(**fields):
    return {"type": "object", "required": list(fields), "properties": fields}


def test_frame_carries_an_identity_only_for_requests():
    assert json.loads(probe.frame("initialized", {})) == {"method": "initialized", "params": {}}
    assert json.loads(probe.frame("thread/start", {"a": 1}, 7)) == {
        "method": "thread/start",
        "params": {"a": 1},
        "id": 7,
    }


def test_sample_arguments_choose_the_smallest_valid_value_per_field():
    arguments = probe.sample_arguments(
        schema(
            given={"type": "string", "default": "kept"},
            choice={"type": "string", "enum": ["first", "second"]},
            count={"type": "integer", "minimum": 2.5, "maximum": 9.5},
            ratio={"type": "number", "minimum": -4.0, "maximum": 3.0},
            negative={"type": "integer", "maximum": -3},
            free={"type": "number"},
            label={"type": "string", "minLength": 3},
            flag={"type": "boolean"},
        )
    )
    assert json.loads(arguments) == {
        "given": "kept",
        "choice": "first",
        "count": 3,
        "ratio": 0,
        "negative": -3,
        "free": 0,
        "label": "xxx",
        "flag": False,
    }
    # Optional fields are left out.
    optional = {"type": "object", "properties": {"note": {"type": "string"}}}
    assert probe.sample_arguments(optional) == "{}"


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ({"type": "integer", "minimum": 1.2, "maximum": 1.8}, "no synthetic sample"),
        ({"type": "number", "minimum": 5, "maximum": 4}, "no synthetic sample"),
        ({"type": "string", "minLength": 1024 * 1024 + 1}, "exceeds tool budget"),
        ({"type": "array"}, "unsupported plugin synthetic argument"),
    ],
)
def test_sample_arguments_refuse_schemas_without_a_synthetic_value(field, message):
    with pytest.raises(ProbeError, match=message):
        probe.sample_arguments(schema(value=field))


def test_the_front_refuses_stale_and_extra_plugin_threads():
    probe.front_refusals(chat_thread_params(probe.SYNTHETIC))


def test_a_front_that_accepts_a_changed_thread_fails_the_probe(monkeypatch):
    class Accepting:
        def __init__(self, params):
            pass

        def from_client(self, frame):
            return None

    monkeypatch.setattr(probe, "ChatSession", Accepting)
    with pytest.raises(ProbeError, match="extra or stale plugin thread was accepted"):
        probe.front_refusals(chat_thread_params(probe.SYNTHETIC))


class Server(probe.PluginServer):
    """The probe's app-server client with its transport replaced by a record of messages."""

    def __init__(self, interrupted=True):
        super().__init__(["codex"], None, {}, None, {})
        self.sent, self.calls, self.interrupted = [], [], interrupted

    async def send(self, message):
        self.sent.append(message)

    async def thread(self, cwd):
        self.threads.add("t1")
        return {"thread": {"id": "t1"}}

    async def call(self, method, params):
        self.calls.append(method)
        if method == "turn/start":
            # The model's scripted call reaches the plugin tool, which the probe holds.
            await self.on_request({"id": 9}, "item/tool/call", {"tool": "tool", "threadId": "t1"})
            return {"turn": {"id": "u1"}}
        status = "interrupted" if self.interrupted else "completed"
        self.events.append({"method": "turn/completed", "params": {"turn": {"status": status}}})
        self.completed["t1"].set()
        return {}


async def test_plugin_tool_calls_are_answered_only_for_own_threads_and_tools():
    server = Server()
    server.controls({"plg_example__daily_status"})
    server.threads.add("own")
    await server.on_request({"id": 1}, "item/tool/call", {"tool": "other", "threadId": "own"})
    await server.on_request(
        {"id": 2}, "item/tool/call", {"tool": "plg_example__daily_status", "threadId": "x"}
    )
    await server.on_request({"id": 3}, "other/method", {})
    # Everything else goes to the base probe, which rejects it.
    assert [message["id"] for message in server.sent] == [1, 2, 3]
    assert all("error" in message for message in server.sent)
    assert not server.called.is_set() and server.delivered == 0
    await server.on_request(
        {"id": 4}, "item/tool/call", {"tool": "plg_example__daily_status", "threadId": "own"}
    )
    assert server.called.is_set() and server.delivered == 1
    reply = server.sent[-1]
    assert reply["id"] == 4 and reply["result"]["success"] is True
    assert "synthetic_plugin_receipt" in reply["result"]["contentItems"][0]["text"]


class Provider:
    def __init__(self):
        self.lock = threading.Lock()
        self.queue = [["stale"]]


async def test_cancel_holds_the_plugin_result_and_requires_an_interrupted_turn(tmp_path):
    server = Server()
    server.controls({"tool"})
    provider = Provider()
    await probe.cancel_pending(server, provider, tmp_path, "tool", "{}")
    assert server.calls == ["turn/start", "turn/interrupt"]
    assert server.hold and server.delivered == 0 and server.sent == []
    (scripted,) = provider.queue
    assert scripted[0]["call_id"] == "plugin_cancel"
    assert "tools.tool({})" in scripted[0]["input"]

    finished = Server(interrupted=False)
    finished.controls({"tool"})
    with pytest.raises(ProbeError, match="cancellation was not observed"):
        await probe.cancel_pending(finished, Provider(), tmp_path, "tool", "{}")


async def test_an_unsupported_runtime_version_stops_before_any_server(tmp_path, monkeypatch):
    async def runtime(command, env, cwd):
        return "0.0.0-synthetic", {}

    monkeypatch.setattr(probe, "read_runtime", runtime)
    monkeypatch.setattr(probe, "PluginServer", pytest.fail)
    with pytest.raises(ProbeError, match="unsupported plugin probe runtime"):
        await probe.measure(["codex"], deepcopy(probe.SYNTHETIC), tmp_path)
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "codex",
        "home",
        "tmp",
        "workspace",
    ]


async def test_an_invalid_catalog_is_refused_before_anything_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "read_runtime", pytest.fail)
    with pytest.raises(ValueError, match="invalid_plugin_catalog"):
        await probe.measure(["codex"], {"owners": []}, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_attestation_keeps_probe_errors_and_hides_other_failures(monkeypatch):
    seen = []

    async def failing(command, document, base):
        seen.append(base.name.startswith("healthos-plugin-bridge-"))
        raise error

    monkeypatch.setattr(probe, "measure", failing)
    error = ProbeError("plugin receipt not delivered")
    with pytest.raises(ProbeError, match="plugin receipt not delivered"):
        probe.attest_plugins(["codex"], probe.SYNTHETIC)
    error = RuntimeError("synthetic detail")
    with pytest.raises(ProbeError, match="plugin runtime measurement failed") as caught:
        probe.attest_plugins(["codex"], probe.SYNTHETIC)
    assert caught.value.__cause__ is None and seen == [True, True]

    async def passing(command, document, base):
        return {"passed": True}

    monkeypatch.setattr(probe, "measure", passing)
    assert probe.attest_plugins(["codex"], {}) == {"passed": True}
