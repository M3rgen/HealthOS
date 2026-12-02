"""An approved event crosses the real P09/P10 boundary once across worker restarts."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_pg_app_role import provisioned as provisioned
from test_pg_plugin_events import summary
from test_plugin_http import Transport, Wire, addresses
from test_plugin_registry import EXAMPLES

from app.models.plugins import (
    InstalledPlugin,
    PluginEventDelivery,
    PluginSendDelivery,
    PluginVersion,
)
from app.services.operations.plugin_registry import PluginRegistry, RegistrationBuilder
from app.services.operations.plugin_sending import (
    ApprovedService,
    PluginSending,
    SenderNetwork,
    SendError,
    SendRequest,
)
from app.services.operations.plugin_settings import PluginConfiguration
from app.services.synchronization.plugin_events import SUBSCRIBER, PluginEvents
from app.services.synchronization.plugin_runtime import PluginRuntime

pytestmark = pytest.mark.integration
PLUGIN = "example.outbound"
ENDPOINT = "https://api.example.org/summary"
SELECTED = {"start_date": "2026-01-01", "end_date": "2026-01-02", "timezone": "UTC"}


async def test_approved_event_post_survives_callback_retry_and_configuration_change(
    provisioned, tmp_path
):
    _, engine = provisioned
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    manifest = json.loads((EXAMPLES / "manifest.json").read_text())
    manifest.pop("frontend")
    manifest.update(id=PLUGIN, extensions=["jobs", "senders"])
    manifest["permissions"]["outbound_hosts"] = ["api.example.org"]
    manifest["settings_schema"] = {
        "type": "object",
        "properties": {"send_destination": {"type": "string", "maxLength": 256}},
        "additionalProperties": False,
    }
    version = manifest["version"]
    async with sessions.begin() as session:
        session.add(
            InstalledPlugin(
                id=PLUGIN,
                state="active",
                enabled=True,
                current_version=version,
                registry_identity="synthetic",
            )
        )
        await session.flush()
        session.add(
            PluginVersion(
                plugin_id=PLUGIN,
                version=version,
                repository=manifest["repository"],
                tag="v" + version,
                commit="1" * 40,
                archive_sha256="2" * 64,
                manifest_sha256="3" * 64,
                manifest=manifest,
                migrations=[],
                publisher={},
                directory_generation=1,
                checker_version="1",
            )
        )
    configuration = PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache")

    async def configure(endpoint):
        await configuration.write(
            PLUGIN, manifest, {"send_destination": endpoint}, actor_category="operator"
        )

    await configure(ENDPOINT)
    callbacks = []
    attempts = []

    async def sender(call, selected):
        callbacks.append(selected["start_date"])
        await call.http.post(ENDPOINT, json={"count": 2})

    async def subscriber(call, event):
        receipt = await sending.after_sync(PLUGIN, "summary", event, SELECTED)
        attempts.append(receipt)
        if len(attempts) == 1:
            raise RuntimeError("synthetic failure after delivery")

    setup = RegistrationBuilder(manifest, settings={}, resources=object(), work=object())
    setup.context.events.subscribe("sync.completed", subscriber)
    setup.context.senders.add("summary", sender, hosts=["api.example.org"])
    registry = PluginRegistry()
    registry.publish(setup.seal())
    transport = Transport(Wire(), Wire())

    def services():
        runtime = PluginRuntime(registry.snapshot)
        sending = PluginSending(
            sessions,
            runtime,
            lambda owner, http: SimpleNamespace(plugin_id=owner, http=http),
            {(PLUGIN, "summary"): ApprovedService(ENDPOINT, "synthetic approved service")},
            network=SenderNetwork(transport=transport, resolver=lambda host: addresses()),
        )
        return sending, PluginEvents(sessions, runtime, lambda owner: owner)

    sending, events = services()
    await events.subscribe(PLUGIN)
    request = SendRequest("operator-request")

    async def manual():
        return await sending.send(PLUGIN, "summary", SELECTED, request=request)

    with pytest.raises(SendError, match="destination_not_enabled"):
        await manual()
    assert not transport.requests
    await sending.enable(
        PLUGIN, "summary", endpoint=ENDPOINT, triggers=("manual", "event:sync.completed")
    )
    event = summary()
    async with sessions.begin() as session:
        assert await events.record(session, event) == "accepted"
    assert await events.dispatch_one(PLUGIN) == "callback_failed"
    assert len(transport.requests) == 1
    async with sessions.begin() as session:
        delivery = await session.get(PluginEventDelivery, (event.id, PLUGIN, SUBSCRIBER))
        delivery.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    sending, events = services()
    assert await events.dispatch_one(PLUGIN) == "delivered"
    assert attempts[0] == attempts[1] and attempts[0].status == "delivered"
    assert len(callbacks) == len(transport.requests) == 1
    results = await asyncio.gather(manual(), manual(), return_exceptions=True)
    assert any(getattr(result, "status", None) == "delivered" for result in results)
    durable = await manual()
    for result in results:
        assert result == durable or isinstance(result, SendError) and str(result) == "send_busy"
    assert len(transport.requests) == 2
    await configure("https://api.example.org/elsewhere")
    with pytest.raises(SendError, match="destination_unavailable"):
        await manual()
    await configure(ENDPOINT)
    with pytest.raises(SendError, match="destination_not_enabled"):
        await manual()
    async with sessions() as session:
        rows = (await session.scalars(select(PluginSendDelivery))).all()
        assert len(rows) == 2
        assert {(row.status, row.attempts, row.destination) for row in rows} == {
            ("delivered", 1, "api.example.org")
        }
    assert len(transport.requests) == 2
