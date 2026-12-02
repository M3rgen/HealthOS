"""Ephemeral operator confirmation is bound to the exact plugin effect at dispatch."""

import asyncio
from dataclasses import replace

import pytest
from test_plugin_umay import LABEL, dispatch, tool_host

from app.services.umay.plugin_transfer import Binding, ToolGrants, ToolRefused


async def test_only_live_operator_confirmation_runs_one_effect():
    effects = []

    async def write(ctx, args):
        effects.append((ctx, args))
        return {"accepted": True}

    host = tool_host(write, effect="write")
    grants, shown = ToolGrants(), asyncio.Queue()
    pending = asyncio.create_task(
        dispatch(host, host.snapshot(), {"n": 4}, grants=grants, notify=shown.put)
    )
    proposal = await asyncio.wait_for(shown.get(), 2)
    assert proposal["arguments"] == {"n": 4} and proposal["destination"] == "local:settings"
    assert not effects and not grants.confirm(proposal["operation_id"], "other-session")
    assert grants.confirm(proposal["operation_id"], "session-a")
    assert not grants.confirm(proposal["operation_id"], "session-a")
    assert await pending == ({"accepted": True}, True)
    assert effects == [("local:settings", {"n": 4})]


@pytest.mark.parametrize(
    "change", ["session", "thread", "catalog", "tool", "arguments_sha256", "destination"]
)
async def test_changed_binding_and_replay_are_denied(change):
    grants = ToolGrants()
    binding = Binding.for_call("s", "thread", "digest", "tool", {"arg": 3}, "local:settings")
    op, _ = grants.propose(binding)
    assert grants.confirm(op, "s")
    with pytest.raises(ToolRefused):
        grants.consume(op, replace(binding, **{change: "different"}), lambda: True)
    with pytest.raises(ToolRefused):
        grants.consume(op, binding, lambda: True)


@pytest.mark.parametrize("reason", ["cancel", "logout", "catalog", "destination", "expiry"])
async def test_pending_confirmation_is_revoked_before_effect(reason):
    effects = []

    async def write(ctx, args):
        effects.append(args)
        return {}

    target = ["local:settings"]
    host = tool_host(write, effect="write", destination=lambda *a: target[0])
    now = [0]
    valid = [True]
    grants, shown = ToolGrants(lambda: now[0]), asyncio.Queue()
    task = asyncio.create_task(
        dispatch(
            host,
            host.snapshot(),
            {"n": 3},
            grants=grants,
            notify=shown.put,
            authorized=lambda: valid[0],
        )
    )
    op = (await asyncio.wait_for(shown.get(), 2))["operation_id"]
    if reason == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not grants.confirm(op, "session-a")
    else:
        assert grants.confirm(op, "session-a")
        if reason == "logout":
            valid[0] = False
        if reason == "catalog":
            host.registry.clear()
        if reason == "destination":
            target[0] = "local:different"
        if reason == "expiry":
            now[0] = 120
        assert not (await task)[1]
    assert not effects


async def test_withdrawal_closes_waiting_grant_and_drains_before_callback():
    async def write(ctx, args):
        pytest.fail("withdrawn callback ran")

    host = tool_host(write, effect="write")
    grants, shown = ToolGrants(), asyncio.Queue()
    task = asyncio.create_task(
        dispatch(host, host.snapshot(), {"n": 1}, grants=grants, notify=shown.put)
    )
    operation = (await asyncio.wait_for(shown.get(), 2))["operation_id"]
    assert host.runtime.in_use == 1
    host.registry.withdraw("example.daily")
    assert not grants.confirm(operation, "session-a")
    await asyncio.wait_for(host.runtime.drain("example.daily"), 2)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not grants.confirm(operation, "session-a") and host.runtime.in_use == 0


async def test_model_selected_destination_must_match_operator_configuration():
    schema = {
        "type": "object",
        "properties": {"destination": {"type": "string", "x-labels": LABEL}},
        "required": ["destination"],
        "additionalProperties": False,
    }

    async def write(ctx, args):
        return {"ok": True}

    host = tool_host(
        write,
        effect="write",
        schema=schema,
        destination=lambda owner, descriptor: ["local:approved"],
    )
    grants, shown = ToolGrants(), asyncio.Queue()
    outcome = await dispatch(
        host, host.snapshot(), {"destination": "local:other"}, grants=grants, notify=shown.put
    )
    assert not outcome[1] and shown.empty()


async def test_site_socket_tool_write_is_confirmed_by_its_own_browser_and_receipted(monkeypatch):
    import json
    from types import SimpleNamespace

    import httpx
    import test_codex_chat as harness

    from app.api import codex, umay_confirmation
    from app.core.auth import COOKIE_NAME, SessionStore, UITokenMiddleware
    from app.core.config import Settings
    from app.core.request_limits import RequestBudget
    from app.services.umay.codex_bridge_policy import catalog_file_name, policy_fingerprint

    effects = []

    async def write(ctx, arguments):
        effects.append((ctx, arguments))
        return {"written": arguments["n"]}

    host = tool_host(write, effect="write")
    definition = host.snapshot().document()
    bridge_config = harness.verified_bridge_config()
    bridge_config["config"]["model_catalog_json"] = catalog_file_name(
        policy_fingerprint(definition)
    )
    monkeypatch.setattr(harness, "verified_bridge_config", lambda: bridge_config)
    site, bridge = harness.SiteSocket(), harness.SyntheticBridge()
    monkeypatch.setattr(codex, "connect", lambda *args, **kwargs: bridge)
    sessions = SessionStore()
    cookie = f"{COOKIE_NAME}={sessions.issue()}"
    site.scope["headers"].append((b"cookie", cookie.encode()))
    site.app.state.settings = Settings(
        app_env="test",
        app_ui_token="synthetic" * 5,
        codex_bridge_token="synthetic" * 6,
        codex_bridge_url="ws://bridge.invalid:8766",
    )
    site.app.state.runtime = SimpleNamespace(umay_plugins=host, umay_plugin_grants=ToolGrants())
    site.app.state.ui_sessions = sessions
    site.app.state.write_limits = SimpleNamespace(manual=RequestBudget(20))
    site.app.include_router(umay_confirmation.router)
    site.app.add_middleware(
        UITokenMiddleware, token=site.app.state.settings.app_ui_token, sessions=sessions
    )
    assert (await site.start())["type"] == "websocket.accept"
    try:
        ready = await site.message()
        assert ready["type"] == "ready" and "OpenAI" in ready["plugin_transfer_disclosure"]
        handshake = next(r for r in bridge.requests if r.get("method") == "thread/start")
        tool = definition["tools"][0]["name"]
        assert handshake["params"]["dynamicTools"][-1]["name"] == tool
        bridge.stall = True
        await site.incoming.put(
            {"type": "websocket.receive", "text": json.dumps({"text": "Synthetic local write"})}
        )
        while (await site.message())["type"] != "working":
            pass
        turn_request = next(r for r in bridge.requests if r.get("method") == "turn/start")
        await bridge.responses.put(
            json.dumps({"id": turn_request["id"], "result": {"turn": {"id": "test-turn"}}})
        )
        await bridge.responses.put(
            json.dumps(
                {
                    "id": "tool-call",
                    "method": "item/tool/call",
                    "params": {
                        "threadId": "synthetic-thread",
                        "turnId": "test-turn",
                        "tool": tool,
                        "arguments": {"n": 7},
                    },
                }
            )
        )
        proposal = await site.message()
        assert proposal["type"] == "plugin_confirmation" and proposal["arguments"] == {"n": 7}
        assert (proposal["tool"], proposal["destination"]) == (
            tool,
            "local:settings",
        ) and not effects
        op = {"operation_id": proposal["operation_id"]}
        headers = {"Origin": "http://localhost:8000", "X-HealthOS-Request": "1", "Cookie": cookie}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(site.app), base_url="http://localhost:8000"
        ) as client:
            path = "/api/umay/plugin-confirmations"
            other = headers | {"Cookie": f"{COOKIE_NAME}={sessions.issue()}"}
            assert (await client.post(path, json=op, headers=other)).status_code == 409
            assert not effects
            assert (await client.post(path, json=op, headers=headers)).json() == {"confirmed": True}
            receipt = await site.message()
            assert (await client.post(path, json=op, headers=headers)).status_code == 409
        assert effects == [("local:settings", {"n": 7})]
        sent = [r for r in bridge.requests if r.get("id") == "tool-call"]
        assert len(sent) == 1
        encoded = sent[0]["result"]["contentItems"][0]["text"]
        assert sent[0]["result"]["success"] and json.loads(encoded) == {"written": 7}
        assert proposal["operation_id"] not in json.dumps(bridge.requests)
        assert receipt["type"] == "health_transfer"
        row = receipt["calls"][0]
        assert (row["tool"], row["destination"], row["response_bytes"]) == (
            tool,
            "OpenAI",
            len(encoded.encode()),
        )
    finally:
        await site.leave()
