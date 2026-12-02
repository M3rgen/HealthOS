"""Sender grants are explicit, idempotent and refuse calls outside the approved delivery."""

import pytest
from sqlalchemy import select
from test_plugin_http import Transport, Wire
from test_plugin_sending import PLUGIN, SELECTION, URL, base_send, registry, seed, service
from test_plugin_state import storage as storage

from app.models.plugins import PluginSendDelivery, PluginSendGrant
from app.services.operations.plugin_sending import SendError, SendRequest, ToolTransfer


async def grant(sessions):
    async with sessions() as session:
        return await session.get(PluginSendGrant, (PLUGIN, "summary"))


async def test_ineligible_plugin_cannot_resolve_its_sender(storage):
    sessions, _ = storage
    await seed(sessions)
    host = service(sessions, registry(base_send), Transport())
    host.eligible = lambda plugin_id: plugin_id != PLUGIN
    with pytest.raises(SendError, match="^service_unapproved$"):
        await host.enable(PLUGIN, "summary", endpoint=URL)
    assert await grant(sessions) is None


async def test_repeated_enable_keeps_epoch_and_revocation_is_idempotent(storage):
    sessions, _ = storage
    await seed(sessions)
    host = service(sessions, registry(base_send), Transport())
    await host.revoke(PLUGIN, "summary")
    assert await grant(sessions) is None
    await host.enable(PLUGIN, "summary", endpoint=URL)
    first = await grant(sessions)
    await host.enable(PLUGIN, "summary", endpoint=URL, triggers=["manual", "manual"])
    assert (await grant(sessions)).epoch == first.epoch
    await host.revoke(PLUGIN, "summary")
    revoked = await grant(sessions)
    assert not revoked.enabled and revoked.epoch != first.epoch
    await host.revoke(PLUGIN, "summary")
    assert (await grant(sessions)).epoch == revoked.epoch
    await host.enable(PLUGIN, "summary", endpoint=URL)
    assert (await grant(sessions)).enabled


@pytest.mark.parametrize(
    "options",
    [
        {"endpoint": "https://api.example.org/other"},
        {"endpoint": URL, "triggers": []},
        {"endpoint": URL, "triggers": ["job:unknown"]},
        {"endpoint": URL, "triggers": ["manual"] * 129},
        {"endpoint": URL, "local": 1},
    ],
    ids=["endpoint", "no-trigger", "unknown-job", "too-many", "local-type"],
)
async def test_enable_refuses_unreviewed_destination_or_trigger(storage, options):
    sessions, _ = storage
    await seed(sessions)
    host = service(sessions, registry(base_send), Transport())
    with pytest.raises(SendError, match="^destination_refused$"):
        await host.enable(PLUGIN, "summary", **options)
    assert await grant(sessions) is None


async def test_tool_transfer_must_target_the_approved_endpoint(storage):
    sessions, _ = storage
    await seed(sessions)
    transport = Transport()
    host = service(sessions, registry(base_send), transport)
    await host.enable(PLUGIN, "summary", endpoint=URL)
    transfer = ToolTransfer("https://api.example.org/other", "transfer", "b" * 64)
    with pytest.raises(SendError, match="^destination_refused$"):
        async with host.tool_http(PLUGIN, "summary", transfer=transfer, authorized=lambda: True):
            pytest.fail("unapproved endpoint opened a transfer")
    assert not transport.requests


async def test_tool_transfer_reports_refused_call_even_if_callback_continues(storage):
    sessions, _ = storage
    await seed(sessions)
    transport = Transport()
    host = service(sessions, registry(base_send), transport)
    await host.enable(PLUGIN, "summary", endpoint=URL)
    transfer = ToolTransfer(URL, "transfer", "b" * 64)
    with pytest.raises(SendError, match="^destination_refused$"):
        async with host.tool_http(
            PLUGIN, "summary", transfer=transfer, authorized=lambda: True
        ) as http:
            try:
                await http.request("GET", URL)
            except SendError:
                pass
    assert not transport.requests


async def test_sender_that_never_posts_has_no_delivery(storage):
    sessions, _ = storage
    await seed(sessions)

    async def silent(call, selection):
        return None

    host = service(sessions, registry(silent), Transport())
    await host.enable(PLUGIN, "summary", endpoint=URL)
    with pytest.raises(SendError, match="^no_delivery$"):
        await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("silent"))
    async with sessions() as session:
        assert list(await session.scalars(select(PluginSendDelivery))) == []


async def test_failing_sender_before_posting_reports_fixed_error(storage):
    sessions, _ = storage
    await seed(sessions)

    async def broken(call, selection):
        raise RuntimeError("synthetic private detail")

    host = service(sessions, registry(broken), Transport())
    await host.enable(PLUGIN, "summary", endpoint=URL)
    with pytest.raises(SendError, match="^sender_failed$") as failure:
        await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("broken"))
    assert "synthetic" not in repr(failure.value)


async def test_sender_failure_after_delivery_keeps_the_receipt(storage):
    sessions, _ = storage
    await seed(sessions)

    async def delivered_then_failed(call, selection):
        await call.http.post(URL, json={"synthetic": 1})
        raise RuntimeError("synthetic private detail")

    transport = Transport(Wire(body=b""))
    host = service(sessions, registry(delivered_then_failed), transport)
    await host.enable(PLUGIN, "summary", endpoint=URL)
    result = await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("after"))
    assert result.status == "delivered" and len(transport.requests) == 1


async def test_refused_destination_call_is_reported_as_sender_failure(storage):
    sessions, _ = storage
    await seed(sessions)

    async def wrong_method(call, selection):
        await call.http.request("PUT", URL, json={"synthetic": 1})

    transport = Transport()
    host = service(sessions, registry(wrong_method), transport)
    await host.enable(PLUGIN, "summary", endpoint=URL)
    with pytest.raises(SendError, match="^destination_refused$"):
        await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("put"))
    assert not transport.requests


async def test_job_sender_requires_a_job_origin(storage):
    sessions, _ = storage
    await seed(sessions)
    host = service(sessions, registry(base_send), Transport())
    with pytest.raises(SendError, match="^sender_origin_unavailable$"):
        await host.from_job(PLUGIN, "summary", SELECTION)
