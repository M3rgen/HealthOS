"""Private operator reviews, lifecycle invalidation, and value-free administration."""

from secrets import token_urlsafe

import httpx
import pytest
from sqlalchemy import event, select
from support.plugin_read_source import (
    BASE,
    ID,
    OTHER,
    RELEASE,
    TOKEN,
    Network,
    bound,
    prepare,
    revision,
    seed,
)

import app.main as main
from app.api.plugin_api import PluginAPI
from app.core.auth import COOKIE_NAME
from app.core.config import Settings
from app.core.plugin_http_types import PluginHttpError
from app.db.base import Base as ModelBase
from app.models.plugins import InstalledPlugin, PluginAudit, PluginReadSourceGrant, PluginVersion
from app.services.operations.plugin_configuration_files import SecretWrite
from app.services.operations.plugin_read_sources import (
    PluginReadSources,
    ReadSourceError,
    check_read_source_reservation,
    invalidate_read_source,
)
from tests.test_plugin_api import MANIFEST as RECEIVER_MANIFEST
from tests.test_plugin_api import install, management_site
from tests.test_plugin_release_changes_api import publish, review
from tests.test_plugin_state import storage as storage

SOURCE = f"/api/plugins/{ID}/settings/read-source"
SECRET = f"/api/plugins/{ID}/secrets/source_token"
ORIGIN = "http://localhost:8000"
WRITE = {"origin": ORIGIN, "x-healthos-request": "1"}


@pytest.fixture
async def operator(storage, tmp_path, monkeypatch):
    async with management_site(*storage, tmp_path) as site:
        sessions, _ = storage
        await seed(sessions)
        network = Network()
        site.host.read_sources.deployment = network.deployment()
        token = token_urlsafe(32)
        settings = Settings(_env_file=None, app_ui_token=token)
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        app = main.create_app(plugins=PluginAPI(management=site.host))
        browser = app.state.ui_sessions.issue()
        other = app.state.ui_sessions.issue()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 2345)),
            base_url=ORIGIN,
        ) as api:
            yield (
                api,
                {"cookie": f"{COOKIE_NAME}={browser}"},
                {"cookie": f"{COOKIE_NAME}={other}"},
                token,
                network,
            )


def generation(state):
    return {key: state[key] for key in ("generation", "release_sha256")}


async def set_secret(api, headers, state, value=TOKEN):
    return await api.put(
        SECRET,
        headers={**headers, "if-match": '"' + state["confirmation"] + '"'},
        json={"value": value},
    )


async def test_session_csrf_and_stale_generation(operator):
    api, first, _, token, net = operator
    draft = {"endpoint": BASE, "generation": 0, "release_sha256": RELEASE}
    for headers in [
        {**WRITE, "authorization": "Bearer " + token},
        first,
        first | WRITE | {"origin": ORIGIN + "9"},
        first | WRITE | {"host": "foreign.example"},
        first | WRITE | {"x-healthos-candidate": "a" * 43},
    ]:
        assert (await api.put(SOURCE, headers=headers, json=draft)).status_code in {400, 403}
    assert (await api.get(SOURCE, headers={"authorization": "Bearer " + token})).status_code == 403
    response = await api.put(SOURCE, headers=first | WRITE, json=draft)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    state = response.json()
    assert state["generation"] == 1 and not state["approved"] and not net.resolves
    assert (await api.put(SOURCE, headers=first | WRITE, json=draft)).status_code == 409
    assert (await api.post(SECRET + "/generate", headers=first | WRITE, json={})).status_code == 400
    assert (await api.put(SECRET, headers=first | WRITE, json={"value": TOKEN})).status_code == 409
    response = await set_secret(api, first | WRITE, state)
    assert response.status_code == 200 and TOKEN not in response.text
    state = (await api.get(SOURCE, headers=first)).json()
    grant = generation(state) | {"endpoint": BASE, "confirmation": state["confirmation"]}
    assert (await api.post(SOURCE + "/grant", headers=first | WRITE, json=grant)).json()["approved"]
    assert len(net.resolves) == 1 and not net.requests
    assert (await api.post(SOURCE + "/grant", headers=first | WRITE, json=grant)).status_code == 409


async def test_two_sessions_cannot_approve_stale_address(operator):
    api, first, second, _, net = operator
    draft = {"endpoint": BASE, "generation": 0, "release_sha256": RELEASE}
    first, second = first | WRITE, second | WRITE
    initial = (await api.put(SOURCE, headers=first, json=draft)).json()
    assert (await set_secret(api, first, initial)).is_success
    old = (await api.get(SOURCE, headers=first)).json()
    request = generation(old) | {"endpoint": BASE, "confirmation": old["confirmation"]}
    assert (await api.post(SOURCE + "/grant", headers=second, json=request)).status_code == 409
    moved = (
        await api.put(SOURCE, headers=second, json=generation(old) | {"endpoint": OTHER})
    ).json()
    assert not moved["secret_present"] and not moved["approved"]
    assert (await api.post(SOURCE + "/grant", headers=first, json=request)).status_code == 409
    assert (await set_secret(api, first, old)).status_code == 409
    saved = (
        await api.put(SOURCE, headers=first, json=generation(moved) | {"endpoint": BASE})
    ).json()
    assert saved["endpoint"] == BASE and not saved["secret_present"]
    assert not net.resolves and not net.requests


async def test_edit_revoke_replace_downgrade_and_reinstall(sessions, tmp_path):
    service, network = await prepare(sessions, tmp_path)
    stale = await bound(service)
    restarted = PluginReadSources(sessions, tmp_path)
    restarted.deployment = network.deployment()
    assert await bound(restarted) is not None
    state, _ = await service.view(ID)
    await service.revoke(ID, revision(state))
    with pytest.raises(PluginHttpError, match="network_disabled"):
        await stale.request("GET", BASE)
    state, _ = await service.view(ID)
    await service.approve(ID, revision(state), lambda binding: None)
    await service.credential(
        ID, "source_token", SecretWrite(TOKEN + "-rotated", True), lambda binding: None
    )
    state, _ = await service.view(ID)
    assert not state["approved"] and state["secret_present"]
    await service.approve(ID, revision(state), lambda binding: None)
    for state_name in ("staged", "active", "removed", "active"):
        async with sessions.begin() as session:
            await invalidate_read_source(session, ID, actor="operator")
            owner = await session.get(InstalledPlugin, ID)
            owner.state = state_name
            owner.generation += 1
        assert await bound(service) is None
    state, _ = await service.view(ID)
    assert state["endpoint"] == BASE and not state["secret_present"]
    async with sessions() as session:
        record = await session.get(PluginVersion, (ID, "0.1.0"))
        ordinary = {key: value for key, value in record.manifest.items() if key != "read_source"}
        with pytest.raises(ReadSourceError, match="read_source_secret_reserved"):
            await check_read_source_reservation(session, ID, ordinary)


async def test_install_and_update_with_same_declaration_require_fresh_approval(
    storage, tmp_path, monkeypatch
):
    manifest = (
        RECEIVER_MANIFEST.replace(
            b'extensions = ["webhooks"]', b'extensions = ["webhooks", "routes"]'
        )
        + b"""
[read_source]
name = "intervals"
purpose = {tr = "Araliklari oku", en = "Read intervals"}
secret = "source_token"

[[secrets]]
name = "source_token"
title = {tr = "Anahtar", en = "Token"}
min_length = 24
"""
    )
    async with management_site(*storage, tmp_path, manifest=manifest) as site:
        start = site.harness.start

        async def route(call):
            return {}

        async def start_with_get(record, builder, registry, *, approved):
            builder.context.routes.add("GET", "/intervals", route)
            return await start(record, builder, registry, approved=approved)

        monkeypatch.setattr(site.harness, "start", start_with_get)
        await install(site)
        sources = site.host.read_sources
        fresh, _ = await sources.view(ID)
        assert not fresh["approved"] and fresh["endpoint"] is None
        await sources.save(ID, revision(fresh, endpoint=BASE))
        await sources.credential(
            ID, "source_token", SecretWrite(TOKEN, False), lambda binding: None
        )
        network = Network()
        sources.deployment = network.deployment()
        previous, _ = await sources.view(ID)
        await sources.approve(ID, revision(previous), lambda binding: None)
        assert (await sources.view(ID))[0]["approved"]
        publish(site, "0.2.0", manifest.replace(b'version = "0.1.0"', b'version = "0.2.0"'))
        candidate = await review(site, "0.2.0")
        assert (
            candidate.status_code == 200
            and not candidate.json()["changes"]["read_source"]["changed"]
        )
        updated = await site.host.activate(
            ID, "update", "session-A", "fixture-update", candidate.json()["handle"]
        )
        assert updated["stage"] == "pending_restart"
        assert not (await sources.view(ID))[0]["approved"]
        boot = site.harness.service(3)
        boot.configuration = site.host.config
        site.host.lifecycle = boot
        assert (await boot.boot())[0].status == "active"
        current, _ = await sources.view(ID)
        assert (
            current["endpoint"] == BASE
            and not current["approved"]
            and not current["secret_present"]
        )
        assert current["release_sha256"] != previous["release_sha256"] and not network.requests


async def all_rows(sessions):
    async with sessions() as session:
        return {
            table.name: (await session.execute(select(table))).all()
            for table in ModelBase.metadata.sorted_tables
        }


async def test_only_admin_events_persist(sessions, tmp_path, caplog):
    service, network = await prepare(sessions, tmp_path)
    approved = await bound(service)
    value = b"synthetic-result"
    marker = "fixture-query-marker"
    archive = await all_rows(sessions)
    async with sessions() as session:
        before = (await session.scalars(select(PluginAudit))).all()
        assert [(row.action, row.read_source_host) for row in before] == [
            ("read_source_approve", "source.example")
        ]
    queries = []
    engine = sessions.kw["bind"].sync_engine

    def collect(conn, cursor, statement, params, context, many):
        queries.append(statement.lower())

    event.listen(engine, "before_cursor_execute", collect)
    try:
        assert (await approved.request("GET", BASE + "?day=" + marker)).body == value
        with pytest.raises(PluginHttpError, match="forbidden_url"):
            await approved.request("GET", OTHER + "?day=" + marker)
    finally:
        event.remove(engine, "before_cursor_execute", collect)
    assert any("plugin_read_source_grants" in query for query in queries)
    assert all("raw_health_data" not in query for query in queries)
    assert await all_rows(sessions) == archive
    async with sessions() as session:
        after = (await session.scalars(select(PluginAudit))).all()
        assert [row.id for row in after] == [row.id for row in before]
        grant = await session.get(PluginReadSourceGrant, ID)
        assert grant.approved_addresses == [network.answers[0].value]
        assert grant.endpoint == BASE
        for row in after:
            assert BASE not in str(vars(row)) and TOKEN not in str(vars(row))
    disk = b"".join(path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())
    assert TOKEN.encode() in disk
    assert marker.encode() not in disk and value not in disk
    assert (
        marker not in caplog.text and TOKEN not in caplog.text and value.decode() not in caplog.text
    )
