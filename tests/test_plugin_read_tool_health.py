"""Read-effect Umay dispatch, approved-source access and bridge disclosure."""

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
import time_machine
from derived_records import sleep, store
from support.chat import RPC, Browser, tool_request
from support.metric_runtime import REFERENCE, WINDOW, at, make_host, record_measurement
from support.plugin_inprocess_worker_peer import FakeHost
from support.plugin_read_source import (
    BASE,
    ID,
    MANIFEST,
    OLD_MANIFEST,
    RELEASE,
    TOKEN,
    Wire,
    prepare,
    revision,
)
from test_plugin_health_composition import http
from test_plugin_health_wire import page
from test_plugin_umay import LABEL, NAME, SCHEMA, dispatch

from app.cli.plugin_authoring import new_project
from app.core import plugin_sdk as sdk
from app.core.plugin_dispatch_port import InProcessDispatch
from app.core.plugin_evidence_codec import wire_data
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_manifest import read_manifest
from app.core.plugin_result_evidence import PLUGIN_RESULT_EVIDENCE_REFUSAL
from app.core.plugin_wire import Kind
from app.plugin_sdk_broker import SdkBroker
from app.plugin_sdk_remote import remote_call
from app.services.operations.plugin_loader import RecordedPlugin
from app.services.umay.chat_relay import ChatRelay
from app.services.umay.codex_chat_thread import chat_thread_params
from app.services.umay.health_transfer import HealthTransfer
from app.services.umay.plugin_tools import PluginThread
from app.services.umay.plugin_transfer import ToolGrants, wire
from plugin_testkit.healthos_plugin_testkit.host import PluginHost as FixtureHost


class WireDispatch(InProcessDispatch):
    """Run the worker SDK, codecs and host broker in the admitted test task."""

    async def umay(self, proxy, call, arguments, *, deadline):
        broker = SdkBroker(call, deadline=deadline)
        peer = FakeHost()
        document = broker.context()
        assert TOKEN not in repr(document)
        scope = peer.call_scope("umay", "run", arguments, document)

        async def request(kind, payload, *, deadline, handler=None):
            nested = peer.scope(kind, payload)
            nested.frame = replace(nested.frame, parent=scope.frame.id)
            assert kind is Kind.SDK
            reply = await broker._handle_sdk(nested)
            assert TOKEN not in repr(reply.payload)
            return peer.frame(reply.kind, reply.payload, scope.frame.id)

        scope.request = request
        async with broker.scope():
            result = await proxy(remote_call(scope, document), arguments)
        assert not broker.may_have_committed
        return result


def publish(
    host, callback, *, route=None, manifest_bytes=OLD_MANIFEST, dispatcher=None, effect="read"
):
    manifest = read_manifest(manifest_bytes)
    manifest["extensions"] = ["umay_tools"] if route is None else ["umay_tools", "routes"]
    record = RecordedPlugin(ID, manifest["version"], RELEASE, "b" * 64, manifest, 0)
    builder = host.contexts.builder(record, {})
    builder.context.umay.add(
        "status", callback, description=LABEL, input_schema=SCHEMA, effect=effect
    )
    if route is not None:
        builder.context.routes.add("GET", "/sample", route)
    host.registry.publish(
        replace(builder.seal(), archive_sha256=RELEASE, dispatch=dispatcher or InProcessDispatch())
    )
    host.runtime.ready = None
    return host.tools.snapshot()


def without_evidence(documents: list[dict]) -> list[dict]:
    """The pages less every evidence object and sleep session id."""
    hidden = {"evidence", "session_id"}
    return [
        {key: value for key, value in document.items() if key not in hidden}
        | (
            {"rows": [{k: v for k, v in row.items() if k not in hidden} for row in rows]}
            if (rows := document.get("rows")) is not None
            else {}
        )
        for document in documents
    ]


@pytest.mark.parametrize("dispatcher", [InProcessDispatch, WireDispatch])
@time_machine.travel("2004-03-20T12:00:00Z", tick=False)
async def test_read_tool_matches_route_for_all_three_reads(sessions, tmp_path, dispatcher):
    await record_measurement(sessions)
    await store(sessions, "sleep", sleep("fixture-night", at(1), at(8)))
    host = make_host(sessions, tmp_path)
    window = replace(WINDOW, first="2004-02-18")

    async def observe(call):
        pages = (
            await call.health.daily("resting_bpm", window=window),
            await call.health.sleep_sessions(window=window, include_roles=True),
            await call.health.coverage("sleep_sessions", window=window),
        )
        result = [wire_data(page) for page in pages]
        for document in result:
            del document["ref"]
            for row in document.get("rows", ()):
                del row["ref"]
        return result

    seen = []

    async def tool(call, arguments):
        result = await observe(call)
        seen.append(result)
        with pytest.raises(sdk.HealthReadError, match="^invalid_window$"):
            await call.health.coverage("steps", window=replace(window, first="2004-02-17"))
        for _ in range(29):
            await call.health.coverage("steps", window=WINDOW)
        with pytest.raises(sdk.HealthReadError, match="^metric_input_budget$"):
            await call.health.coverage("steps", window=WINDOW)
        return result if arguments["n"] == 1 else without_evidence(result)

    # The in-process variant of the route runs the same observer on the same fixtures.
    publish(host, tool, route=observe)
    async with http(host) as api:
        route = await api.get(f"/api/plugins/{ID}/sample")
    assert route.status_code == 200
    snapshot = publish(host, tool, route=observe, dispatcher=dispatcher())
    # Round 3, B1: the route still gets the pages whole; a Umay tool result that echoes the
    # evidence issued to its call is refused, and the same pages without it go out unchanged.
    refused, ok = await dispatch(host.tools, snapshot, {"n": 1})
    assert not ok and refused == PLUGIN_RESULT_EVIDENCE_REFUSAL
    result, ok = await dispatch(host.tools, snapshot, {"n": 2})
    assert ok and result == without_evidence(route.json())
    # Round 4: inside the call the tool reads exactly what the route reads, evidence and sleep
    # session ids included (the plugin API is unchanged); only what may leave is narrowed.
    assert seen == [route.json(), route.json()]
    result = seen[-1]
    daily, sleep_page, coverage = result
    assert daily["rows"][-1]["value"] == REFERENCE
    assert sleep_page["rows"][0]["role"] == "main"
    assert coverage["selections"]


@pytest.mark.parametrize("dispatcher", [InProcessDispatch, WireDispatch])
async def test_read_tool_has_y1_but_no_write_or_general_secrets(sessions, tmp_path, dispatcher):
    service, network = await prepare(sessions, tmp_path / "source", approve=False)
    host = make_host(sessions, tmp_path)
    host.management.read_sources = service

    async def tool(call, args):
        assert not vars(call).keys() & {"jobs", "metrics", "secrets", "operation"}
        assert set(vars(call.archive)) == {"daily", "query"}
        assert await call.work.run(abs, -4) == 4
        async with call.db.transaction() as tx:
            assert (await tx.execute("SELECT 1 AS fixture", {})).rows == ((1,),)
        with pytest.raises(sdk.SqlError, match="^transaction_readonly$"):
            async with call.db.transaction() as tx:
                await tx.execute("DELETE FROM raw_health_data WHERE 1 = 0", {})
        if not hasattr(call, "read_source_url"):
            assert not hasattr(call, "http")
            return {"offline": True}
        assert call.read_source_url == BASE
        assert not hasattr(call.http, "post")
        with pytest.raises(PluginHttpError, match="^invalid_http_method$"):
            await call.http.request("POST", BASE)
        result = await call.http.request("GET", BASE + "?fixture=visible")
        return {"source": result.body.decode()}

    snap = publish(host, tool, manifest_bytes=MANIFEST, dispatcher=dispatcher())
    assert await dispatch(host.tools, snap, {"n": 1}) == ({"offline": True}, True)
    assert not network.requests and not network.resolves
    view, _ = await service.view(ID)
    await service.approve(ID, revision(view), lambda binding: None)
    assert await dispatch(host.tools, snap, {"n": 1}) == ({"source": "synthetic-result"}, True)
    assert [request.target for request in network.requests] == ["/intervals?fixture=visible"]
    view, _ = await service.view(ID)
    await service.revoke(ID, revision(view))
    assert await dispatch(host.tools, snap, {"n": 1}) == ({"offline": True}, True)
    assert len(network.requests) == 1


@pytest.mark.parametrize("dispatcher", [InProcessDispatch, WireDispatch])
@pytest.mark.parametrize("scenario", ["page", "retry", "concurrent"])
async def test_read_tool_allows_one_source_get(sessions, tmp_path, dispatcher, scenario):
    service, network = await prepare(sessions, tmp_path / "source")
    host = make_host(sessions, tmp_path)
    host.management.read_sources = service
    first, second = BASE + "?page=1", BASE + "?page=2"
    if scenario == "retry":
        network.respond = lambda: Wire(status=503)

    async def tool(call, args):
        if scenario == "concurrent":
            outcomes = await asyncio.gather(
                call.http.request("GET", first),
                call.http.request("GET", second),
                return_exceptions=True,
            )
            assert outcomes[0].body == b"synthetic-result"
            assert isinstance(outcomes[1], PluginHttpError)
            assert str(outcomes[1]) == "network_disabled"
        else:
            if scenario == "retry":
                with pytest.raises(PluginHttpError, match="^transport_failed$"):
                    await call.http.request("GET", first)
            else:
                assert (await call.http.request("GET", first)).body == b"synthetic-result"
            with pytest.raises(PluginHttpError, match="^network_disabled$"):
                await call.http.request("GET", first if scenario == "retry" else second)
        return {"handled": True}

    snap = publish(host, tool, manifest_bytes=MANIFEST, dispatcher=dispatcher())
    for invocations in (1, 2):
        assert await dispatch(host.tools, snap, {"n": 1}) == ({"handled": True}, True)
        assert [r.target for r in network.requests] == ["/intervals?page=1"] * invocations
        assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in network.requests)


@pytest.mark.parametrize("when", ["during_callback", "queued", "reapproved", "unused", "current"])
async def test_source_approval_is_rechecked_before_bridge_handoff(sessions, tmp_path, when):
    service, network = await prepare(sessions, tmp_path / "source")
    host = make_host(sessions, tmp_path)
    host.management.read_sources = service
    received, finish = asyncio.Event(), asyncio.Event()
    marker = "synthetic-result"

    async def tool(call, args):
        if when == "unused":
            assert call.read_source_url == BASE
            return {"local": True}
        response = await call.http.request("GET", BASE)
        received.set()
        if when == "during_callback":
            await finish.wait()
        return {"source": response.body.decode()}

    snap = publish(host, tool, manifest_bytes=MANIFEST, dispatcher=WireDispatch())
    bridge, browser = RPC(), Browser()
    thread = PluginThread(host.tools, snap, ToolGrants(), "session", lambda: True)
    relay = ChatRelay(browser, bridge, "site-thread", plugins=thread)
    relay.active, relay.turn_id, relay.transfer = True, "turn-1", HealthTransfer()
    message = tool_request()
    message["params"].update(tool=NAME, arguments={"n": 1})
    await relay.on_codex(message)
    task = next(iter(relay.tools.tasks))
    if when == "during_callback":
        await asyncio.wait_for(received.wait(), 2)
    else:
        await asyncio.wait_for(task, 2)
    if when != "current":
        view, _ = await service.view(ID)
        await service.revoke(ID, revision(view))
        if when == "reapproved":
            view, _ = await service.view(ID)
            await service.approve(ID, revision(view), lambda binding: None)
    finish.set()
    await asyncio.wait_for(task, 2)
    assert len(network.requests) == (0 if when == "unused" else 1)
    assert await relay.on_tool_result(task)
    success = when in {"unused", "current"}
    expected = {"local": True} if when == "unused" else {"source": marker}
    if not success:
        expected = {"error": "plugin_tool_refused"}
    result = bridge.outgoing.get_nowait()["result"]
    assert result["success"] is success
    assert result["contentItems"] == [{"type": "inputText", "text": wire(expected).decode()}]
    [receipt] = browser.outgoing.get_nowait()["calls"]
    assert receipt["outcome"] == ("sent" if success else "refused")
    assert receipt["response_bytes"] == len(wire(expected))
    assert not any(receipt["counts"].values()) and marker not in repr(receipt)


@pytest.mark.parametrize("withdraw", [False, True])
async def test_revoked_tool_and_none_health_refused(sessions, tmp_path, withdraw):
    host = make_host(sessions, tmp_path)
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def tool(call, args):
        calls.append(call)
        for method, params in (
            (call.health.daily, ("resting_bpm",)),
            (call.health.sleep_sessions, ()),
            (call.health.coverage, ("sleep_sessions",)),
        ):
            with pytest.raises(sdk.HealthReadError, match="^health_declaration_required$"):
                await method(*params, window=WINDOW)
        entered.set()
        await finish.wait()
        with pytest.raises(sdk.HealthReadError, match="^read_context_unavailable$"):
            await call.health.daily("resting_bpm", window=WINDOW)
        return {"label": "unhanded-fixture"}

    snap = publish(
        host,
        tool,
        manifest_bytes=OLD_MANIFEST.replace(b'health_data = "read"', b'health_data = "none"'),
    )
    authorized = True
    thread = PluginThread(host.tools, snap, ToolGrants(), "session", lambda: authorized)
    bridge = RPC()
    relay = ChatRelay(Browser(), bridge, "site-thread", plugins=thread)
    relay.active, relay.turn_id, relay.transfer = True, "turn-1", HealthTransfer()
    message = tool_request()
    message["params"].update(tool=NAME, arguments={"n": 1})
    await relay.on_codex(message)
    task = next(iter(relay.tools.tasks))
    await asyncio.wait_for(entered.wait(), 2)
    if withdraw:
        host.registry.withdraw(ID)
    else:
        authorized = False
    finish.set()
    await asyncio.wait_for(task, 2)
    assert not await relay.on_tool_result(task)
    assert bridge.outgoing.empty() and not relay.transfer.calls
    assert calls[0].health.ledger.closed
    assert await dispatch(host.tools, snap, {"n": 1}, authorized=lambda: authorized) == (
        {"error": "plugin_tool_refused"},
        False,
    )
    assert len(calls) == 1


async def test_no_plugin_catalog_and_write_confirmation_unchanged(sessions, tmp_path):
    host = make_host(sessions, tmp_path)
    assert wire(chat_thread_params(host.tools.snapshot().document())) == wire(chat_thread_params())
    calls = []

    async def write(call, args):
        assert not call.db.readonly
        assert hasattr(call, "jobs") and hasattr(call, "secrets")
        assert not hasattr(call, "health") and not hasattr(call, "read_source_url")
        calls.append(args)
        return {"saved": True}

    snapshot = publish(host, write, effect="write")
    grants = ToolGrants()
    proposals = asyncio.Queue()
    pending = asyncio.create_task(
        dispatch(host.tools, snapshot, {"n": 1}, notify=proposals.put, grants=grants)
    )
    proposal = await asyncio.wait_for(proposals.get(), 2)
    assert proposal["type"] == "plugin_confirmation" and proposal["destination"] == "local"
    assert not calls and not pending.done()
    assert not grants.confirm(proposal["operation_id"], "other-session")
    assert grants.confirm(proposal["operation_id"], "session-a")
    assert await pending == ({"saved": True}, True)
    assert calls == [{"n": 1}]
    assert not grants.confirm(proposal["operation_id"], "session-a")


@pytest.mark.parametrize("over", [0, 1])
async def test_result_budget_and_numeric_log(sessions, tmp_path, caplog, over):
    host = make_host(sessions, tmp_path)
    marker = "synthetic-interval-label"
    value = {"intervals": ["é" * 1000] * 10 + [marker]}
    value["intervals"][-1] += "x" * (64 * 1024 + over - len(wire(value)))

    async def tool(call, args):
        return value

    snapshot = publish(host, tool)
    thread = PluginThread(host.tools, snapshot, ToolGrants(), "session", lambda: True)
    bridge, browser = RPC(), Browser()
    relay = ChatRelay(browser, bridge, "site-thread", plugins=thread)
    relay.active, relay.turn_id, relay.transfer = True, "turn-1", HealthTransfer()
    message = tool_request()
    message["params"].update(tool=NAME, arguments={"n": 1})
    await relay.on_codex(message)
    task = next(iter(relay.tools.tasks))
    await asyncio.wait_for(task, 2)
    with caplog.at_level(logging.INFO):
        assert await relay.on_tool_result(task)
    result = bridge.outgoing.get_nowait()["result"]
    payload = result["contentItems"][0]["text"].encode()
    assert result["success"] is (not over)
    assert payload == wire({"error": "plugin_tool_refused"} if over else value)
    if not over:
        assert len(payload) == 64 * 1024
    [receipt] = browser.outgoing.get_nowait()["calls"]
    assert receipt["outcome"] == ("refused" if over else "sent")
    assert (receipt["tool"], receipt["destination"], receipt["response_bytes"]) == (
        NAME,
        "OpenAI",
        len(payload),
    )
    [message] = [r.getMessage() for r in caplog.records if r.name.endswith("health_transfer")]
    logged = json.loads(message.removeprefix("Umay health transfer "))
    assert logged == {"counts": receipt["counts"], "tool_calls": 1, "failed_sends": 0}
    assert all(type(count) is int for count in logged["counts"].values())
    assert all(text not in caplog.text and text not in repr(receipt) for text in (marker, "é"))
    assert not any(marker.encode() in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())


@pytest.mark.parametrize(
    ("path", "phrases"),
    [
        (
            "PRIVACY.md",
            (
                "descriptions enter the thread catalogue sent to OpenAI",
                "results go to OpenAI",
                "exact intervals or labels",
                "64 KiB per call",
                "bounded HTTPS GET",
                "Approved plugin read source",
                "query values supplied by the plugin (for example, a date range)",
                "even if the tool result is later refused",
                "Imported FIT files",
                "garmin-fit-heart-rate",
                "no access limit on your archive",
                "optional bridge",
                "terms govern its retention",
                "only numeric totals",
            ),
        ),
        (
            "PRIVACY.tr.md",
            (
                "## Etkin eklenti araçları",
                "Açıklamaları OpenAI'ye iletilen sohbet aracı listesine girer",
                "ayrı onay almadan",
                "Sonuçları, çağrı başına en fazla 64 KiB olmak üzere, OpenAI'ye gider",
                "etiketleri olduğu gibi",
                "64 KiB",
                "HTTPS GET",
                "eklentinin sorguya eklediği değerleri (örneğin tarih aralığını)",
                "Araç sonucu daha sonra reddedilse bile",
                "Elle içe aktardığın FIT dosyaları",
                "Umay'ın arşive erişiminde sınır yoktur",
                "İsteğe bağlı Umay köprüsü",
                "saklama süresi kendi koşullarına",
                "yalnız sayısal",
            ),
        ),
        (
            "UMAY_TRANSFER.md",
            (
                "results successfully handed to the local bridge",
                "result goes to OpenAI",
                "Enabled plugin tool descriptions enter the thread catalogue sent to OpenAI",
                "query values supplied by the plugin (for example, a date range)",
                "[Turkish](PRIVACY.tr.md#etkin-eklenti-araçları)",
                "64 KiB per call",
                "credential to that GET",
                "serialized response byte count",
                "numeric totals",
                "not confirmation of receipt by OpenAI",
            ),
        ),
    ],
)
def test_privacy_discloses_plugin_transfer_in_both_languages(path, phrases):
    document = " ".join((Path("docs") / path).read_text().split())
    assert all(phrase in document for phrase in phrases)


async def test_testkit_checks_read_tool_input_output_and_closes_observer(tmp_path):
    root = new_project("example.daily", tmp_path / "project")
    manifest = root / "healthos-plugin.toml"
    manifest.write_text(
        manifest.read_text()
        .replace(
            '["routes", "frontend"]',
            '["routes", "frontend", "umay_tools"]',
        )
        .replace("secrets = false", "secrets = true")
        + MANIFEST[MANIFEST.index(b"[read_source]") :].decode()
    )
    entry = root / "plugin_example__daily" / "__init__.py"
    fixture = page()
    window = (fixture.window.first, fixture.window.until, fixture.window.timezone)
    entry.write_text(f"""
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_sdk import CivilWindow

def setup(ctx):
    async def route(call):
        return {{}}

    async def read(call, args):
        assert set(vars(call.archive)) == {{"query", "daily"}}
        assert not vars(call).keys() & {{"secrets", "jobs", "metrics"}}
        await call.health.daily("hrv_ms", window=CivilWindow(*{window!r}))
        read.ledger = call.health.ledger
        if args["n"] == 2:
            return ["x" * 8192] * 8
        if hasattr(call, "read_source_url"):
            first = call.read_source_url + ("?failed=1" if args["n"] == 3 else "")
            try:
                result = await call.http.request("GET", first)
            except PluginHttpError as exc:
                assert args["n"] == 3 and str(exc) == "transport_failed"
                value = {{"failed": True}}
            else:
                value = {{"body": result.body.decode()}}
            try:
                await call.http.request("GET", call.read_source_url)
            except PluginHttpError as exc:
                assert str(exc) == "network_disabled"
            else:
                raise AssertionError("second request reached the source")
            return value
        return {{"offline": True}}

    ctx.routes.add("GET", "/status", route)
    ctx.umay.add("status", read, description={LABEL!r}, input_schema={SCHEMA!r})
    ctx.umay.add("save", read, description={LABEL!r}, input_schema={SCHEMA!r}, effect="write")
""")
    host = FixtureHost(tmp_path / "runtime")
    with time_machine.travel(datetime(2042, 1, 10, tzinfo=UTC), tick=False):
        await host.load(root)
        try:
            host.health.add(fixture)
            host.http.respond("GET", BASE, body=b"synthetic-result")
            assert await host.read_tool("status", {"n": 1}) == {"offline": True}
            _, item = host.runtime.descriptor(ID, "umay", "status")
            assert item.registration.callback.ledger.closed
            host.approve_read_source(BASE)
            assert await host.read_tool("status", {"n": 1}) == {"body": "synthetic-result"}
            host.http.respond("GET", BASE + "?failed=1", status=503)
            assert await host.read_tool("status", {"n": 3}) == {"failed": True}
            assert await host.read_tool("status", {"n": 1}) == {"body": "synthetic-result"}
            with pytest.raises(ValueError):
                await host.read_tool("status", {"n": True})
            with pytest.raises(ValueError, match="^tool_output_limit$"):
                await host.read_tool("status", {"n": 2})
            assert item.registration.callback.ledger.closed
            with pytest.raises(ValueError, match="^read_tool_required$"):
                await host.read_tool("save", {"n": 1})
        finally:
            await host.stop()
