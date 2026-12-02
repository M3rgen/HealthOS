"""Private management over a real local catalog, P04 state/config and P07 lifecycle."""

import hashlib
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.api.plugins import router
from app.models.plugins import PluginActivationSlot, PluginAudit
from app.services.operations.plugin_install import PluginPreflight, PreviewStore
from app.services.operations.plugin_management import (
    ManagementPolicy,
    PluginManagement,
    ReceiverDeployment,
)
from app.services.operations.plugin_settings import PluginConfiguration, ReceiverGrants
from app.services.operations.plugin_state import DatabaseCatalogStore
from tests.test_plugin_archives import RECEIVER_MANIFEST, archive_bytes, local_catalog
from tests.test_plugin_catalog import HOST_VERSION, encoded
from tests.test_plugin_lifecycle import Harness
from tests.test_plugin_state import storage as storage

ID = "example.daily"
BASE = "/api/plugins"
OWNER = BASE + "/" + ID
MANIFEST = (
    RECEIVER_MANIFEST.replace(b'handler = "inbox"', b'handler = "daily"').replace(
        b"required_for_activation = false", b"required_for_activation = true"
    )
    + b"""
[settings_schema]
type = "object"
required = ["limit"]
additionalProperties = false
[settings_schema.properties.limit]
type = "integer"
minimum = 1
maximum = 8
x-labels = {tr = "Sinir", en = "Limit"}
"""
)
TOKEN = "synthetic-local-mailbox-value-only"


@pytest.fixture
async def site(storage, tmp_path):
    async with management_site(*storage, tmp_path) as current:
        yield current


@asynccontextmanager
async def management_site(sessions, pointers, tmp_path, *, manifest=MANIFEST):
    harness = Harness(sessions, pointers)
    catalog, _, _ = local_catalog(
        tmp_path, archive_bytes(manifest=manifest), clock=lambda: datetime.now(UTC)
    )
    index = tmp_path / "registry/index.json"
    doc = json.loads(index.read_bytes())
    doc["generated_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    index.write_bytes(encoded(doc))
    catalog.store = DatabaseCatalogStore(sessions)
    preflight = PluginPreflight(catalog, PreviewStore(), tmp_path / "staging")
    host = harness.service(1)
    host.configuration = PluginConfiguration(sessions, tmp_path / "secrets", tmp_path / "cache")
    endpoint = {"host": "https://receiver.example/webhooks/example-daily"}
    policy = ManagementPolicy(
        HOST_VERSION,
        receiver_deployment=lambda plugin, handler: ReceiverDeployment(
            endpoint["host"],
            True,
            False,
            effective_max_body_bytes=4096,
            effective_requests_per_minute=4,
        ),
    )
    grants = ReceiverGrants(sessions, tmp_path / "grants")
    api = PluginManagement(preflight, host, policy, grants=grants)
    app = FastAPI()
    app.state.plugin_api = SimpleNamespace(management=api)

    @app.middleware("http")
    async def authenticated_test_session(request, call_next):
        request.state.plugin_session = request.headers.get("x-test-session", "session-A")
        return await call_next(request)

    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield SimpleNamespace(
            client=client,
            host=api,
            harness=harness,
            endpoint=endpoint,
            app=app,
            index=index,
            doc=doc,
        )


async def configure(site):
    response = await site.client.post(OWNER + "/preflight", json={"version": "0.1.0"})
    assert response.status_code == 200, response.text
    details = response.json()
    assert details["registry_identity"] == site.host.preflight.catalog.origin
    assert details["requested_receivers"][0]["handler"] == "daily" and not details["ready"]
    assert details["requirements"] == {
        "missing_settings": ["limit"],
        "missing_secrets": ["receiver_token"],
    }
    headers = {"X-HealthOS-Candidate": details["handle"]}
    click = {"handle": details["handle"], "idempotency_key": "synthetic-install"}
    missing = await site.client.post(OWNER + "/install", json=click)
    assert missing.status_code == 409
    for path, body in [
        ("/settings", {"values": {"limit": 3}}),
        ("/secrets/receiver_token", {"value": TOKEN}),
    ]:
        response = await site.client.put(OWNER + path, headers=headers, json=body)
        assert response.status_code == 200 and TOKEN not in response.text
    assert (await site.client.get(OWNER + "/settings", headers=headers)).json()[
        "secrets_present"
    ] == {"receiver_token": True}
    return click


async def install(site):
    click = await configure(site)
    resp = await site.client.post(OWNER + "/install", json=click)
    assert resp.status_code == 200, resp.text
    operation = resp.json()
    assert operation["stage"] == "pending_restart" and operation["status"] == "running"
    assert (await site.client.post(OWNER + "/install", json=click)).json() == operation
    other = {"x-test-session": "session-B"}
    assert (
        await site.client.post(OWNER + "/install", json=click, headers=other)
    ).status_code == 409
    poll = BASE + "/operations/" + operation["id"]
    assert (await site.client.get(poll, headers=other)).status_code == 404
    boot = site.harness.service(2)
    boot.configuration = site.host.config
    site.host.lifecycle = boot
    await boot.boot()
    assert (await site.client.get(poll)).json()["status"] == "succeeded"
    return operation


async def test_exact_configured_install_restart_and_receiver_consent(site):
    assert (await site.client.get(BASE + "/catalog")).json()["snapshot"] is None
    await install(site)
    client = site.client
    assert (await client.get(OWNER + "/settings")).json()["values"] == {"limit": 3}
    from app.services.operations.plugin_catalog import PluginCatalog

    origin = site.host.preflight.catalog.origin
    site.host.preflight.catalog = PluginCatalog("off", site.host.preflight.catalog.store)
    cached = (await client.get(BASE + "/catalog")).json()
    assert cached["registry_identity"] == origin
    assert cached["mode"] == "off" and cached["snapshot"]["generation"] == site.doc["generation"]
    assert (await client.post(BASE + "/catalog/refresh")).status_code == 503
    release = (await client.get(OWNER + "/releases/0.1.0")).json()
    assert release["version"] == "0.1.0" and release["publisher"]["owner_id"] > 0
    assert len(release["archive_sha256"]) == 64 and release["security_notice"] is None
    assert (await client.get(OWNER + "/releases/0.2.0")).status_code == 404
    receiver = OWNER + "/receivers/daily"
    readiness = (await client.get(receiver)).json()
    assert readiness["effective_max_body_bytes"] == 4096
    assert readiness["effective_requests_per_minute"] == 4
    assert readiness["token_present"] and readiness["handler_enabled"]
    assert not readiness["granted"] and not readiness["ingress_verified"]
    consent = {"confirmation": readiness["confirmation"]}
    assert (
        await client.post(receiver + "/grant", json=consent, headers={"x-test-session": "other"})
    ).status_code == 409
    original = site.endpoint["host"]
    site.endpoint["host"] = original.replace("receiver.example", "next.example")
    assert (await client.post(receiver + "/grant", json=consent)).status_code == 409
    site.endpoint["host"] = original
    assert (await client.post(receiver + "/grant", json=consent)).json()["granted"]
    assert (await client.post(receiver + "/grant", json=consent)).status_code == 409
    assert (await client.post(receiver + "/revoke")).json() == {"granted": False}
    assert (await client.post(receiver + "/grant", json=consent)).status_code == 409
    generated = await client.post(OWNER + "/secrets/receiver_token/generate", json={"rotate": True})
    secret = generated.json()["token"]
    assert generated.headers["cache-control"] == "no-store" and len(secret) >= 32
    assert secret not in (await client.get(OWNER + "/settings")).text
    assert (await client.delete(OWNER + "/secrets/receiver_token")).json() == {"present": False}
    async with site.host.state.sessions() as db:
        audit = list(await db.scalars(select(PluginAudit)))
        assert all(
            secret not in repr(row.__dict__) and TOKEN not in repr(row.__dict__) for row in audit
        )


async def test_stale_handle_cancellation_coordinates_and_reads(site, tmp_path):
    client = site.client
    assert (await client.get(BASE + "/catalog")).json()["plugins"] == []
    assert not (tmp_path / "secrets").exists()
    resp = await client.post(
        OWNER + "/preflight",
        json={"version": "0.1.0", "archive_url": "synthetic-private-coordinate"},
    )
    assert resp.status_code == 422 and "synthetic-private-coordinate" not in resp.text
    assert (await client.get(BASE + "/catalog")).json()["plugins"] == []
    click = await configure(site)
    site.doc["generation"] += 1
    site.index.write_bytes(encoded(site.doc))
    rejected = await client.post(OWNER + "/install", json=click)
    assert rejected.status_code == 409
    async with site.host.state.sessions() as db:
        assert await db.get(PluginActivationSlot, 1) is None
    assert (
        await client.delete(OWNER + "/preflight", headers={"x-healthos-candidate": click["handle"]})
    ).json() == {"cancelled": True}
    assert (await client.post(OWNER + "/install", json=click)).status_code == 409
    assert (
        await client.post(
            OWNER + "/remove", json={"idempotency_key": "key", "handle": click["handle"]}
        )
    ).status_code == 422
    assert (
        await client.get(BASE + "/catalog", params={"origin": "synthetic-private-coordinate"})
    ).status_code == 400


async def test_safe_mode_keeps_authenticated_repair_and_purge(site):
    await install(site)
    host, client = site.host, site.client
    await host.lifecycle.shutdown()
    host.lifecycle = site.harness.service(3, safe=True)
    status = (await client.get(BASE)).json()
    assert status["safe_mode"] and status["plugins"]
    assert (
        await client.post(OWNER + "/enable", json={"idempotency_key": "enable", "handle": "a" * 43})
    ).status_code == 409
    removed = await client.post(OWNER + "/remove", json={"idempotency_key": "remove"})
    assert removed.status_code == 200 and removed.json()["stage"] == "pending_restart"
    boot = site.harness.service(4, safe=True)
    boot.configuration = host.config
    await boot.boot()
    preview = (await client.post(OWNER + "/purge/preview")).json()
    assert preview["setting_keys"] == ["limit"] and preview["secret_keys"] == ["receiver_token"]
    body = {"confirmation": preview["confirmation"]}
    assert (
        await client.request(
            "DELETE", OWNER + "/purge", json=body, headers={"x-test-session": "other"}
        )
    ).status_code == 409
    assert (await client.request("DELETE", OWNER + "/purge", json=body)).json() == {"purged": True}


async def test_unconfigured_management_is_value_free_and_validation_hides_secret(site):
    malformed = await site.client.put(
        OWNER + "/secrets/receiver_token", json={"value": TOKEN, "invalid": TOKEN}
    )
    assert malformed.status_code == 422 and TOKEN not in malformed.text
    site.app.state.plugin_api.management = None
    assert (await site.client.get(BASE)).status_code == 503


async def test_extension_ids_follow_registration_and_handler_grammars(site):
    for invalid in ("x.y", "exam--ple.daily", "example.thing-"):
        response = await site.client.get(BASE + "/" + invalid + "/settings")
        assert response.status_code == 422
    sender = OWNER + "/senders/weekly-summary/revoke"
    assert (await site.client.post(sender)).status_code == 503
    assert (
        await site.client.post(sender.replace("weekly-summary", "weekly_summary"))
    ).status_code == 422
    assert (await site.client.get(OWNER + "/receivers/weekly-summary")).status_code == 422


async def test_admitted_click_finishes_after_browser_cancellation(site, monkeypatch):
    import asyncio

    click = await configure(site)
    entered, resume = asyncio.Event(), asyncio.Event()
    original = site.host.state.record_release

    async def delayed(lease, release, manifest, *, checker_version):
        entered.set()
        await resume.wait()
        await original(lease, release, manifest, checker_version=checker_version)

    monkeypatch.setattr(site.host.state, "record_release", delayed)
    session, key = "session-A", click["idempotency_key"]
    setup = site.host.setup(site.host.preview(ID, session, click["handle"]))
    task = asyncio.create_task(site.host.activate(ID, "install", session, key, click["handle"]))
    try:
        await asyncio.wait_for(entered.wait(), timeout=4)
        cleanup = asyncio.create_task(site.host.config.discard_candidate(setup))
        await asyncio.sleep(0)
        assert not cleanup.done()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await cleanup
    replay = await site.client.post(OWNER + "/install", json=click)
    assert replay.status_code == 200 and replay.json()["stage"] == "pending_restart"


async def test_simultaneous_exact_clicks_share_durable_admission(site, monkeypatch):
    import asyncio

    click = await configure(site)
    entered, resume = asyncio.Event(), asyncio.Event()
    original = site.host.state.admit

    async def delayed(request, *, boot_generation):
        entered.set()
        await resume.wait()
        return await original(request, boot_generation=boot_generation)

    monkeypatch.setattr(site.host.state, "admit", delayed)
    first = asyncio.create_task(site.client.post(OWNER + "/install", json=click))
    try:
        await asyncio.wait_for(entered.wait(), timeout=4)
        second = asyncio.create_task(site.client.post(OWNER + "/install", json=click))
        changed = await site.client.post(OWNER + "/install", json={**click, "handle": "Z" * 43})
        assert changed.status_code == 409 and changed.json()["detail"] == "idempotency_conflict"
    finally:
        resume.set()
    results = await asyncio.gather(first, second)
    assert all(response.status_code == 200 for response in results)
    assert results[0].json()["id"] == results[1].json()["id"]


async def upgrade_candidate(site):
    await install(site)
    client = site.client
    v2 = (
        MANIFEST.replace(b'version = "0.1.0"', b'version = "0.2.0"')
        .replace(b'required = ["limit"]', b'required = ["limit","window"]')
        .replace(b"minimum = 1", b"default = 2\nminimum = 1")
        + b"""
[settings_schema.properties.window]
type = "integer"
minimum = 1
x-labels = {tr = "Sure", en = "Window"}
"""
    )
    archive = archive_bytes(manifest=v2)
    sha = hashlib.sha256(archive).hexdigest()
    (site.index.parent / "archives" / (sha + ".tar.gz")).write_bytes(archive)
    entry = site.doc["plugins"][0]
    release = deepcopy(entry["releases"][0])
    release.update(version="0.2.0", tag="v0.2.0", commit="b" * 40, sha256=sha)
    entry["releases"].insert(0, release)
    site.doc["generation"] += 1
    site.index.write_bytes(encoded(site.doc))

    async def preview():
        response = await client.post(OWNER + "/preflight", json={"version": "0.2.0"})
        assert response.status_code == 200, response.text
        details = response.json()
        assert details["requirements"] == {"missing_settings": ["window"], "missing_secrets": []}
        assert TOKEN not in response.text
        assert details["changes"]["settings"] == {
            "added": ["window"],
            "removed": [],
            "required_changed": {},
        }
        return details["handle"], {"X-HealthOS-Candidate": details["handle"]}

    handle, candidate = await preview()
    assert (await client.get(OWNER + "/settings", headers=candidate)).json()["values"] == {
        "limit": 3
    }
    assert (
        await client.put(OWNER + "/settings", headers=candidate, json={"values": {"window": 4}})
    ).status_code == 200
    assert (
        await client.put(
            OWNER + "/secrets/receiver_token",
            headers=candidate,
            json={"value": "synthetic-cancelled-candidate-secret", "rotate": True},
        )
    ).is_success
    discarded = await client.delete(OWNER + "/secrets/receiver_token", headers=candidate)
    assert discarded.json() == {"present": True}
    assert (
        await client.put(
            OWNER + "/secrets/receiver_token",
            headers=candidate,
            json={"value": "synthetic-cancelled-candidate-secret", "rotate": True},
        )
    ).is_success
    target = site.host.setup(site.host.preview(ID, "session-A", handle))
    draft = (await site.host.config.scope(target, None)).root
    assert draft.is_dir()
    assert (await client.delete(OWNER + "/preflight", headers=candidate)).is_success
    assert not draft.exists()
    active = (await client.get(OWNER + "/settings")).json()
    assert active["values"] == {"limit": 3} and active["secrets_present"] == {
        "receiver_token": True
    }
    v1 = (await client.get(OWNER + "/releases/0.1.0")).json()["manifest"]
    assert await site.host.config.secrets(ID, v1).read("receiver_token") == TOKEN
    handle, candidate = await preview()
    assert (
        await client.put(OWNER + "/settings", headers=candidate, json={"values": {"window": 7}})
    ).is_success
    click = {"handle": handle, "idempotency_key": "upgrade-two"}
    admission = await client.post(OWNER + "/update", json=click)
    assert admission.status_code == 200, admission.text
    assert admission.json()["stage"] == "pending_restart"
    boot = site.harness.service(3)
    boot.configuration = site.host.config
    site.host.lifecycle = boot
    assert (await boot.boot())[0].status == "active"
    assert (await client.get(OWNER + "/settings")).json()["values"] == {"limit": 3, "window": 7}
    poll = await client.get(BASE + "/operations/" + admission.json()["id"])
    assert poll.json()["status"] == "succeeded"


async def test_upgrade_stages_configuration_without_changing_running_release(site):
    await upgrade_candidate(site)


async def test_restart_before_configuration_commit_never_runs_retained_candidate(site):
    await interrupted_configuration(site)


async def interrupted_configuration(site):
    from app.core.plugin_types import PluginStateError
    from app.services.operations.plugin_activation_records import ActivationRequest

    await install(site)
    await site.client.post(OWNER + "/disable", json={"idempotency_key": "pause"})
    boot = site.harness.service(3)
    boot.configuration = site.host.config
    site.host.lifecycle = boot
    await boot.boot()
    response = await site.client.post(OWNER + "/preflight", json={"version": "0.1.0"})
    assert response.status_code == 200
    consent = site.host.preview(ID, "session-A", response.json()["handle"])
    req = ActivationRequest(
        ID,
        "enable",
        "session-A",
        "operator",
        "interrupted",
        "e" * 64,
        consent.candidate.identity,
        prepare_configuration=True,
    )
    admitted = await site.host.state.admit(req, boot_generation=3)
    material = consent.material
    await site.host.state.record_release(
        admitted.lease, material.release, material.manifest_bytes, checker_version="3"
    )
    with pytest.raises(PluginStateError, match="candidate_configuration_pending"):
        await site.host.state.mark_migrating(admitted.lease)
    # A fresh process knows the release and even has valid predecessor settings. Its
    # durable admission still says this candidate's actual configuration was never committed.
    site.harness.events.clear()
    fresh = site.harness.service(4)
    fresh.configuration = site.host.config
    await fresh.boot()
    retained = await site.host.operation(admitted.operation["id"], "session-A")
    assert retained["status"] == "failed" and retained["error_code"] == "configuration_unavailable"
    assert not fresh.registry.snapshot()
    assert not any(
        isinstance(event, tuple) and event[0] == "migrate" for event in site.harness.events
    )


async def test_authenticated_inventory_exposes_intake_high_water(site):
    from app.models.plugins import PluginRuntimeCapacity

    async with site.host.state.sessions.begin() as session:
        session.add(PluginRuntimeCapacity(id=1, status="capacity", used_rows=8, used_bytes=4096))
    response = await site.client.get(BASE)
    assert response.status_code == 200
    assert response.json()["intake"] == {"status": "capacity", "used_rows": 8, "used_bytes": 4096}
