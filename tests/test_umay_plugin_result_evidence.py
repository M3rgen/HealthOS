"""Round 3, B1: a read plugin's result must not carry the plain evidence the host issued to that
call back to Umay (invented values only).

The plugin SDK and API v1 are frozen: a read tool still receives plain evidence ids, set digests
and sleep session ids from ``call.health``. What changes is the Umay boundary. A result that holds
any of the values issued to the call, also inside a longer string or in another letter case, is
refused with one fixed, value-free reply. A plugin's own transformations of what it reads
(hashing, re-encoding, truncating) are trusted and not detected: the last test pins that limit
so no document can claim otherwise."""

import asyncio
import hashlib
import json
import logging
from datetime import timedelta

import pytest
from derived_records import DAY
from support.chat import RPC, Browser, tool_request
from support.selection_recipient import keyed_settings
from test_plugin_read_tool_health import WireDispatch, publish
from test_plugin_umay import NAME
from test_umay_selection_witness import INVENTED_PK, seed_garmin, stored_members

from app.core.plugin_evidence_codec import wire_data
from app.core.plugin_health_contract import CivilWindow
from app.core.plugin_result_evidence import PLUGIN_RESULT_EVIDENCE_REFUSAL
from app.plugin_runtime import build_plugin_host
from app.services.operations.plugin_restart import ManagedSupervisor
from app.services.umay.chat_relay import ChatRelay
from app.services.umay.health_transfer import HealthTransfer
from app.services.umay.plugin_tools import PluginThread
from app.services.umay.plugin_transfer import ToolGrants, wire

WINDOW = CivilWindow(str(DAY - timedelta(days=1)), str(DAY + timedelta(days=1)), "UTC")


def host_for(sessions, tmp_path):
    settings = keyed_settings(
        healthos_plugin_registry="off",
        healthos_plugin_state_dir=tmp_path / "state",
        healthos_plugin_code_dir=tmp_path / "code",
        healthos_plugin_secrets_dir=tmp_path / "unused",
    )
    supervisor = ManagedSupervisor(None)
    return build_plugin_host(settings, sessions, safe_mode=False, supervisor=supervisor)


async def relayed(host, tool) -> tuple[dict, dict]:
    """The tool through the real SDK broker and wire codecs, then the chat relay: what the
    bridge receives (``result``) and the browser's receipt for the call."""
    snapshot = publish(host, tool, dispatcher=WireDispatch())
    thread = PluginThread(host.tools, snapshot, ToolGrants(), "session", lambda: True)
    bridge, browser = RPC(), Browser()
    relay = ChatRelay(browser, bridge, "site-thread", plugins=thread)
    relay.active, relay.turn_id, relay.transfer = True, "turn-1", HealthTransfer()
    message = tool_request()
    message["params"].update(tool=NAME, arguments={"n": 1})
    await relay.on_codex(message)
    task = next(iter(relay.tools.tasks))
    await asyncio.wait_for(task, 20)
    assert await relay.on_tool_result(task)
    result = bridge.outgoing.get_nowait()["result"]
    [receipt] = browser.outgoing.get_nowait()["calls"]
    return result, receipt


async def read(call, method):
    if method == "daily":
        page = await call.health.daily("resting_bpm", window=WINDOW)
        return page, page.rows[-1].evidence
    if method == "sleep":
        page = await call.health.sleep_sessions(window=WINDOW)
        return page, page.rows[-1].evidence
    coverage = await call.health.coverage("resting_bpm", window=WINDOW)
    return coverage, coverage.evidence


def echoes(page, evidence, how: str) -> object:
    member = evidence.ids[0]
    return {
        "member in a sentence": {"note": f"read {member} today"},
        "member upper case": {"id": member.upper()},
        "stored body digest": {"tag": "sha=" + member.rsplit(".", 1)[1] + ";"},
        "set digest": {"digests": [evidence.digest]},
        "set digest inside hex": {"blob": "00" + evidence.digest + "ff"},
        "whole page": wire_data(page),
    }[how]


ECHOES = (
    "member in a sentence",
    "member upper case",
    "stored body digest",
    "set digest",
    "set digest inside hex",
    "whole page",
)


def issued_values(page) -> set[str]:
    """Every member, digest and session id the host handed to the plugin in ``page``."""
    rows = getattr(page, "rows", ())
    evidences = [row.evidence for row in rows] or [page.evidence]
    found = {value for evidence in evidences for value in (*evidence.ids, evidence.digest)}
    return found | {row.session_id for row in rows if hasattr(row, "session_id")}


def assert_refused(result, receipt, issued):
    text = result["contentItems"][0]["text"]
    assert result["success"] is False, text[:80]
    refusal = PLUGIN_RESULT_EVIDENCE_REFUSAL
    assert json.loads(text) == refusal
    assert refusal["code"] == refusal["reason_codes"][0] == "plugin_result_evidence_refused"
    assert receipt["outcome"] == "refused" and receipt["tool"] == NAME
    for value in issued:
        for part in (value, value[-64:]):
            assert not any(part[i : i + 8].lower() in text.lower() for i in range(len(part) - 7))
            assert part not in json.dumps(receipt)


@pytest.mark.parametrize("method", ["daily", "sleep", "coverage"])
@pytest.mark.parametrize("how", ECHOES)
async def test_issued_evidence_in_a_plugin_result_is_refused(sessions, tmp_path, method, how):
    await seed_garmin(sessions, 2)
    host = host_for(sessions, tmp_path)
    seen = {}

    async def tool(call, arguments):
        page, evidence = await read(call, method)
        seen["issued"] = issued_values(page)
        seen["member"] = evidence.ids[0]
        return echoes(page, evidence, how)

    result, receipt = await relayed(host, tool)
    # The plugin did receive the plain stored member (API v1 is unchanged).
    assert seen["member"] in await stored_members(sessions)
    assert_refused(result, receipt, seen["issued"])


async def test_issued_sleep_session_id_is_refused(sessions, tmp_path):
    await seed_garmin(sessions, 2)
    host = host_for(sessions, tmp_path)
    seen = {}

    async def tool(call, arguments):
        page, _ = await read(call, "sleep")
        seen["issued"] = issued_values(page)
        session = page.rows[-1].session_id
        assert session.startswith("s.")
        return {"night": f"session {session.removeprefix('s.')} was long"}

    result, receipt = await relayed(host, tool)
    assert_refused(result, receipt, seen["issued"])


async def test_refusal_is_logged_without_any_value(sessions, tmp_path, caplog):
    await seed_garmin(sessions, 1)
    host = host_for(sessions, tmp_path)
    seen = {}

    async def tool(call, arguments):
        page, evidence = await read(call, "daily")
        seen["issued"] = issued_values(page)
        return {"id": evidence.ids[0]}

    with caplog.at_level(logging.INFO):
        result, receipt = await relayed(host, tool)
    assert_refused(result, receipt, seen["issued"])
    [line] = [r.getMessage() for r in caplog.records if "evidence issued" in r.getMessage()]
    assert line == (
        f"Umay plugin tool result refused: it held archive evidence issued to the call ({NAME})"
    )
    for value in seen["issued"]:
        assert value[-64:][:8] not in caplog.text
    assert str(INVENTED_PK) not in caplog.text


@pytest.mark.parametrize("method", ["daily", "sleep", "coverage"])
async def test_a_result_without_issued_evidence_still_goes_out(sessions, tmp_path, method):
    await seed_garmin(sessions, 2)
    host = host_for(sessions, tmp_path)

    async def tool(call, arguments):
        page, evidence = await read(call, method)
        rows = getattr(page, "rows", ())
        # Values, dates, counts and the per-call ref tokens are not evidence of a stored record.
        return {
            "values": [row.value for row in rows],
            "count": evidence.count,
            "ref": page.ref,
            "other hex": "ab" * 32,
        }

    result, receipt = await relayed(host, tool)
    assert result["success"] is True and receipt["outcome"] == "sent"
    assert json.loads(result["contentItems"][0]["text"])["other hex"] == "ab" * 32


async def test_a_plugin_transformation_of_what_it_read_is_trusted_not_detected(sessions, tmp_path):
    """The limit the documents state: the scan matches values as issued (any case, inside any
    string). A plugin that hashes, re-encodes or truncates them is trusted, so a stronger
    guarantee needs reviewed output schemas. This test pins the limit; it is not a promise."""
    await seed_garmin(sessions, 1)
    host = host_for(sessions, tmp_path)
    seen = {}

    async def tool(call, arguments):
        page, evidence = await read(call, "daily")
        seen["member"] = evidence.ids[0]
        return {"hashed": hashlib.sha256(evidence.ids[0].encode()).hexdigest()}

    result, _ = await relayed(host, tool)
    assert result["success"] is True
    sent = json.loads(result["contentItems"][0]["text"])
    assert sent == {"hashed": hashlib.sha256(seen["member"].encode()).hexdigest()}
    assert wire(sent).decode() == result["contentItems"][0]["text"]
