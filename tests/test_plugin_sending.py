"""Only an explicitly enabled reviewed destination can receive one bounded synthetic POST."""

import asyncio
import json
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_plugin_http import Transport, Wire, addresses
from test_plugin_registry import builder
from test_plugin_state import storage as storage

from app.core.plugin_sdk import Download
from app.models.plugins import InstalledPlugin, PluginSendDelivery, PluginSettings, PluginVersion
from app.services.operations.plugin_configuration_files import PROFILE_KEY, release_key
from app.services.operations.plugin_export import ExportError, ExportLimits, PluginExport
from app.services.operations.plugin_registry import PluginRegistry
from app.services.operations.plugin_sending import (
    ApprovedService,
    PluginSending,
    SenderNetwork,
    SendError,
    SendRequest,
    ToolTransfer,
)
from app.services.synchronization.plugin_jobs import PluginJobs
from app.services.synchronization.plugin_runtime import PluginRuntime

PLUGIN = "example.sender"
URL = "https://api.example.org/health"
SELECTION = {
    "start_date": "2026-11-01",
    "end_date": "2026-11-03",
    "timezone": "UTC",
    "metrics": ["steps"],
}


POLICY = ApprovedService(URL, "test-review")


async def seed(sessions):
    async with sessions.begin() as session:
        session.add(
            InstalledPlugin(
                id=PLUGIN,
                registry_identity="synthetic",
                current_version="0.1.0",
                enabled=True,
                state="active",
                generation=2,
            )
        )
        await session.flush()
        session.add(
            PluginVersion(
                plugin_id=PLUGIN,
                version="0.1.0",
                repository="sample/repo",
                tag="v0.1.0",
                commit="1" * 40,
                archive_sha256="a" * 64,
                manifest_sha256="b" * 64,
                manifest={"id": PLUGIN, "version": "0.1.0"},
                migrations=[],
                publisher={},
                directory_generation=2,
                checker_version="1.0",
            )
        )
        session.add(
            PluginSettings(
                plugin_id=PLUGIN, schema_version=1, generation=1, values={"send_destination": URL}
            )
        )


def registry(send, *, job=None, export=None):
    kinds = ["senders"]
    if job is not None:
        kinds.append("jobs")
    if export is not None:
        kinds.append("exporters")
    setup = builder(kinds, plugin_id=PLUGIN)
    setup.context.senders.add("summary", send, hosts=["api.example.org"])
    if job is not None:
        setup.context.jobs.add("weekly", job, interval_seconds=60)
    if export is not None:
        setup.context.exporters.add("summary", export)
    result = PluginRegistry()
    result.publish(setup.seal())
    return result


async def base_send(call, selection):
    await call.http.post(URL, json={"synthetic": selection["metrics"][0]})


def context(plugin, http):
    return SimpleNamespace(plugin_id=plugin, http=http, download=Download)


def service(
    sessions,
    reg,
    transport,
    policy=POLICY,
    *,
    resolver=lambda host: addresses(),
):
    return PluginSending(
        sessions,
        PluginRuntime(reg.snapshot),
        context,
        {(PLUGIN, "summary"): policy},
        network=SenderNetwork(transport, resolver),
    )


@pytest.mark.parametrize(
    "case",
    ["no_grant", "no_service", "other_service", "old_settings", "revoked", "wrong_target", "model"],
)
async def test_authorization_precedes_synthetic_egress(storage, case):
    sessions, _ = storage
    await seed(sessions)

    async def sender(ctx, selected):
        await ctx.http.post(
            "https://api.example.org/other" if case == "wrong_target" else URL,
            json={"synthetic": "sample"},
        )

    reg, transport = registry(sender), Transport()
    host = service(sessions, reg, transport)
    if case == "no_service":
        host = PluginSending(sessions, host.runtime, context)
    if case == "other_service":
        host = service(
            sessions, reg, transport, ApprovedService("https://other.example.org/path", "decision")
        )
    if case not in {"no_grant", "no_service", "other_service"}:
        await host.enable(PLUGIN, "summary", endpoint=URL)
    if case == "revoked":
        await host.revoke(PLUGIN, "summary")
    if case == "old_settings":
        async with sessions.begin() as session:
            row = await session.get(PluginSettings, PLUGIN)
            row.generation += 1
    with pytest.raises(SendError):
        await host.send(
            PLUGIN,
            "summary",
            SELECTION,
            request=SendRequest("key", "model" if case == "model" else "manual"),
        )
    assert not transport.requests


@pytest.mark.parametrize("active_approved", [True, False])
async def test_sender_uses_destination_from_the_active_release_profile(storage, active_approved):
    sessions, _ = storage
    await seed(sessions)
    other = "https://api.example.org/retained"
    async with sessions.begin() as session:
        release = await session.get(PluginVersion, (PLUGIN, "0.1.0"))
        settings = await session.get(PluginSettings, PLUGIN)
        settings.values = {
            "send_destination": other if active_approved else URL,
            PROFILE_KEY: {
                release_key(release.manifest): {
                    "values": {"send_destination": URL if active_approved else other},
                    "capsule": None,
                }
            },
        }
    transport = Transport(Wire(body=b""))
    host = service(sessions, registry(base_send), transport)
    if active_approved:
        await host.enable(PLUGIN, "summary", endpoint=URL)
        receipt = await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("release"))
        assert receipt.status == "delivered" and len(transport.requests) == 1
    else:
        with pytest.raises(SendError, match="destination_unavailable"):
            await host.enable(PLUGIN, "summary", endpoint=URL)
        assert not transport.requests


async def test_durable_response_survives_restart_and_has_value_free_counts(storage):
    sessions, _ = storage
    await seed(sessions)
    reg, transport = registry(base_send), Transport(Wire(body=b"private response"))
    host = service(sessions, reg, transport)
    await host.enable(PLUGIN, "summary", endpoint=URL)
    request = SendRequest("private-operation")
    first = await host.send(PLUGIN, "summary", SELECTION, request=request)
    replay = await service(sessions, reg, transport).send(
        PLUGIN, "summary", SELECTION, request=request
    )
    assert replay == first and first.status == "delivered" and first.attempts == 1
    assert (
        len(transport.requests) == 1
        and transport.requests[0].headers["Idempotency-Key"] == first.id
    )
    assert first.destination == "api.example.org" and first.request_bytes == len(
        transport.requests[0].body
    )
    with pytest.raises(SendError, match="delivery_conflict"):
        await host.send(PLUGIN, "summary", SELECTION | {"metrics": ["other"]}, request=request)
    async with sessions() as session:
        row = (await session.scalars(select(PluginSendDelivery))).one()
        stored = json.dumps({c.key: str(getattr(row, c.key)) for c in row.__table__.columns})
        assert all(
            x not in stored + str(asdict(first))
            for x in ("steps", "private-operation", "private response", URL)
        )


@pytest.mark.parametrize(
    "failure",
    [
        Wire(302, {"location": "https://api.example.org/next"}),
        OSError("sensitive transport error"),
        Wire(503),
    ],
)
async def test_ambiguous_delivery_requires_receiver_support_before_retry(storage, failure):
    sessions, _ = storage
    await seed(sessions)
    transport = Transport(failure, Wire(200))
    host = service(sessions, registry(base_send), transport)
    await host.enable(PLUGIN, "summary", endpoint=URL)
    first = await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("delivery-a"))
    assert first.status == "ambiguous" and len(transport.requests) == 1
    with pytest.raises(SendError, match="retry_not_authorized"):
        await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("delivery-a", retry=True))
    assert len(transport.requests) == 1


async def test_receiver_supported_retry_reuses_exact_request_and_key(storage):
    sessions, _ = storage
    await seed(sessions)
    mutable = ["sample-a"]

    async def sender(ctx, selection):
        await ctx.http.post(URL, json={"value": mutable[0]})

    reg, transport = registry(sender), Transport(OSError(), Wire())
    policy = ApprovedService(URL, "review", receiver_idempotent=True)
    host = service(sessions, reg, transport, policy)
    await host.enable(PLUGIN, "summary", endpoint=URL)
    request = SendRequest("delivery-b")
    initial = await host.send(PLUGIN, "summary", SELECTION, request=request)
    host = service(sessions, reg, transport, policy)
    mutable[0] = "sample-b"
    with pytest.raises(SendError, match="delivery_conflict"):
        await host.send(PLUGIN, "summary", SELECTION, request=replace(request, retry=True))
    mutable[0] = "sample-a"
    final = await host.send(PLUGIN, "summary", SELECTION, request=replace(request, retry=True))
    assert (final.status, final.id, final.attempts) == ("delivered", initial.id, 2)
    assert [r.headers["Idempotency-Key"] for r in transport.requests] == [initial.id, initial.id]
    assert transport.requests[0].body == transport.requests[1].body


async def test_explicit_local_target_is_distinct_from_public_approval(storage):
    sessions, _ = storage
    await seed(sessions)
    reg, transport = registry(base_send), Transport()
    host = service(
        sessions,
        reg,
        transport,
        ApprovedService(URL, "local-test", local=True),
        resolver=lambda h: addresses("127.0.0.1"),
    )
    with pytest.raises(SendError, match="destination_refused"):
        await host.enable(PLUGIN, "summary", endpoint=URL)
    await host.enable(PLUGIN, "summary", endpoint=URL, local=True)
    assert (
        await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("approved-local"))
    ).status == "delivered"
    assert transport.requests[0].address.value == "127.0.0.1"


async def test_job_origin_uses_real_durable_run_without_inheriting_manual_consent(storage):
    sessions, _ = storage
    await seed(sessions)
    outcomes = []

    async def job(ctx):
        with pytest.raises(SendError, match="sender_origin_unavailable"):
            await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("manual-override"))
        outcomes.append(await host.from_job(PLUGIN, "summary", SELECTION))

    reg, transport = registry(base_send, job=job), Transport()
    host = service(sessions, reg, transport)
    jobs = PluginJobs(sessions, host.runtime, lambda plugin: plugin)
    await host.enable(PLUGIN, "summary", endpoint=URL)
    with pytest.raises(SendError, match="destination_not_enabled"):
        await jobs.run(PLUGIN, "weekly")
    await host.enable(PLUGIN, "summary", endpoint=URL, triggers=("job:weekly",))
    key = await jobs.enqueue(PLUGIN, "weekly", dedupe_key="test-week")
    assert await jobs.dispatch_one(PLUGIN, "weekly") == "complete"
    await jobs.run(PLUGIN, "weekly", operation_id=key)
    assert outcomes[0] == outcomes[1] and len(transport.requests) == 1
    with pytest.raises(SendError, match="sender_origin_unavailable"):
        await host.from_job(PLUGIN, "summary", SELECTION)


async def test_bounded_export_closes_on_consumer_exit_and_preserves_cancel():
    closed = asyncio.Event()

    async def chunks():
        try:
            yield b"abcdefgh"
            await asyncio.Future()
        finally:
            closed.set()

    async def export(ctx, selection):
        assert selection["metrics"] == ("steps",)
        return ctx.download(chunks(), media_type="text/csv", filename="summary.csv")

    reg = registry(base_send, export=export)
    runtime = PluginRuntime(reg.snapshot)
    exports = PluginExport(runtime, context, limits=ExportLimits(16, 3))
    async with exports.open(PLUGIN, "summary", SELECTION) as attachment:
        assert attachment.headers["Cache-Control"] == "no-store"
        assert attachment.headers["Content-Disposition"] == 'attachment; filename="summary.csv"'
        assert await anext(attachment.body) == b"abc"
        assert runtime.in_use == 1
    assert closed.is_set() and runtime.in_use == 0


@pytest.mark.parametrize("case", ["range", "timezone", "field", "size", "name", "media"])
async def test_invalid_selection_and_download_return_fixed_errors(case):
    async def export(ctx, selected):
        return Download(
            b"12345",
            "invalid\n" if case == "media" else "text/plain",
            "../other" if case == "name" else "ok.txt",
        )

    reg = registry(base_send, export=export)
    host = PluginExport(PluginRuntime(reg.snapshot), context, limits=ExportLimits(4, 2))
    updated = {
        "range": {"end_date": "2020-11-01"},
        "timezone": {"timezone": "demo/absent"},
        "field": {"note": "secret"},
    }.get(case, {})
    with pytest.raises(ExportError, match="^(invalid_selection|invalid_download|export_limit)$"):
        async with host.open(PLUGIN, "summary", SELECTION | updated) as attachment:
            [chunk async for chunk in attachment.body]


async def test_closed_job_origin_cannot_issue_delayed_delivery(storage):
    sessions, _ = storage
    await seed(sessions)
    entered, release = asyncio.Event(), asyncio.Event()
    children = []

    async def sender(ctx, data):
        entered.set()
        await release.wait()
        await ctx.http.post(URL, json={"x": 1})

    async def job(ctx):
        children.append(asyncio.create_task(host.from_job(PLUGIN, "summary", SELECTION)))
        await entered.wait()

    reg, transport = registry(sender, job=job), Transport()
    host = service(sessions, reg, transport)
    jobs = PluginJobs(sessions, host.runtime, lambda owner: owner)
    await host.enable(PLUGIN, "summary", endpoint=URL, triggers=("job:weekly",))
    await jobs.run(PLUGIN, "weekly")
    release.set()
    with pytest.raises(SendError, match="sender_origin_unavailable"):
        await children[0]
    assert not transport.requests


async def test_cancelled_send_keeps_receipt_and_joins_the_wire_before_drain(storage):
    from threading import Event

    from app.core.plugin_http import EXCHANGE_TIMEOUT_SECONDS

    started, finish = Event(), Event()

    class HeldTransport(Transport):
        def open(self, request):
            started.set()
            assert finish.wait(5)
            return super().open(request)

    sessions, _ = storage
    await seed(sessions)
    transport = HeldTransport()
    reg = registry(base_send)
    host = service(sessions, reg, transport)
    await host.enable(PLUGIN, "summary", endpoint=URL)
    task = asyncio.create_task(host.send(PLUGIN, "summary", SELECTION, request=SendRequest("stop")))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        async with sessions() as session:
            row = (await session.scalars(select(PluginSendDelivery))).one()
            assert row.status == "issuing"
            assert (
                row.lease_expires_at - row.created_at
            ).total_seconds() > EXCHANGE_TIMEOUT_SECONDS
        reg.withdraw(PLUGIN)
        drain = asyncio.create_task(host.runtime.drain(PLUGIN))
        await asyncio.sleep(0)
        assert not task.done() and not drain.done()
    finally:
        finish.set()
    await drain
    with pytest.raises(asyncio.CancelledError):
        await task
    async with sessions() as session:
        row = (await session.scalars(select(PluginSendDelivery))).one()
        assert (row.status, row.error_code, row.attempts) == (
            "ambiguous",
            "delivery_interrupted",
            1,
        )
    assert len(transport.requests) == 1 and host.runtime.in_use == 0


async def test_cancelled_export_owner_joins_other_consumer_and_closes_once():
    started, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    closed = []

    class Body:
        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            await asyncio.Future()

        async def aclose(self):
            closing.set()
            await release.wait()
            closed.append(True)

    async def export(ctx, data):
        return Download(Body(), "text/plain", "test.txt")

    reg = registry(base_send, export=export)
    runtime = PluginRuntime(reg.snapshot)
    host = PluginExport(runtime, context)
    consumers = []

    async def consume():
        async with host.open(PLUGIN, "summary", SELECTION) as item:
            consumers.append(asyncio.create_task(anext(item.body)))
            await asyncio.Future()

    owner = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), 2)
    reg.withdraw(PLUGIN)
    drain = asyncio.create_task(runtime.drain(PLUGIN))
    await asyncio.wait_for(closing.wait(), 2)
    owner.cancel()
    await asyncio.sleep(0)
    assert not drain.done() and not closed
    release.set()
    await drain
    with pytest.raises(asyncio.CancelledError):
        await owner
    with pytest.raises(asyncio.CancelledError):
        await consumers[0]
    assert closed == [True] and runtime.in_use == 0


@pytest.mark.parametrize("value", ["false", 1, None])
def test_service_policy_requires_explicit_boolean_approval(value):
    with pytest.raises(SendError, match="service_unapproved"):
        ApprovedService(URL, "decision", receiver_idempotent=value)
    with pytest.raises(SendError, match="service_unapproved"):
        ApprovedService(URL, "decision", local=value)


async def test_untrusted_callback_cannot_report_private_values_as_host_diagnostics(storage):
    sessions, _ = storage
    await seed(sessions)

    async def failing_sender(ctx, selected):
        raise SendError("synthetic confidential detail")

    async def failing_export(ctx, selected):
        async def body():
            yield b"ok"
            raise ExportError("synthetic confidential detail")

        return Download(body(), "text/plain", "export.txt")

    reg = registry(failing_sender, export=failing_export)
    host = service(sessions, reg, Transport())
    await host.enable(PLUGIN, "summary", endpoint=URL)
    with pytest.raises(SendError, match="^sender_failed$"):
        await host.send(PLUGIN, "summary", SELECTION, request=SendRequest("confidential-error"))
    async with PluginExport(host.runtime, context).open(PLUGIN, "summary", SELECTION) as result:
        assert await anext(result.body) == b"ok"
        with pytest.raises(ExportError, match="^export_failed$"):
            await anext(result.body)


async def test_second_cancel_joins_the_generator_finalizer_in_an_active_read():
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finished = []

    async def data():
        try:
            entered.set()
            await asyncio.Future()
            yield b"example"
        finally:
            cleaning.set()
            await release.wait()
            finished.append(True)

    async def export(ctx, selected):
        return Download(data(), "text/plain", "test.txt")

    reg = registry(base_send, export=export)
    runtime = PluginRuntime(reg.snapshot)
    host = PluginExport(runtime, context)

    async def consume():
        async with host.open(PLUGIN, "summary", SELECTION) as attachment:
            await anext(attachment.body)

    owner = asyncio.create_task(consume())
    await asyncio.wait_for(entered.wait(), 2)
    owner.cancel()
    await asyncio.wait_for(cleaning.wait(), 2)
    owner.cancel()
    await asyncio.sleep(0)
    assert runtime.in_use and not finished
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert finished == [True] and runtime.in_use == 0


@pytest.mark.parametrize("authorized_when_sending", [False, True])
async def test_tool_transfer_rechecks_live_turn_and_existing_manual_sender_grant(
    storage, authorized_when_sending
):
    sessions, _ = storage
    await seed(sessions)
    transport = Transport(Wire(body=b""))
    host = service(sessions, registry(base_send), transport)
    confirmed = True
    scope = dict(transfer=ToolTransfer(URL, "transfer", "b" * 64), authorized=lambda: confirmed)
    with pytest.raises(SendError, match="destination_not_enabled"):
        async with host.tool_http(PLUGIN, "summary", **scope):
            pytest.fail("no operator approval exists")
    await host.enable(PLUGIN, "summary", endpoint=URL)
    if authorized_when_sending:
        async with host.tool_http(PLUGIN, "summary", **scope) as http:
            await http.post(URL, json={"synthetic": True})
        assert len(transport.requests) == 1
    else:
        with pytest.raises(SendError, match="sender_origin_unavailable"):
            async with host.tool_http(PLUGIN, "summary", **scope) as http:
                confirmed = False
                await http.post(URL, json={"synthetic": True})
        assert not transport.requests
