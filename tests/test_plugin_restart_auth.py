"""The browser keeps only its original cookie through a fenced, successful restart."""

import asyncio
import hashlib
from datetime import UTC
from uuid import UUID

import pytest
from sqlalchemy import select

from app.core.auth import SessionStore
from app.models.plugins import (
    InstalledPlugin,
    PluginActivationSlot,
    PluginOperation,
    PluginRestartSession,
)
from app.services.operations.plugin_restart import Boot, RestartContinuity, RestartUnavailable

OPERATION = UUID("6712f130-8244-4ab0-b76c-81183975add6")


class Supervisor:
    def probe(self):
        return Boot(5, None, True, 1900000000, 4000)

    def restart(self, operation, generation):
        assert (operation, generation) == (OPERATION, 5)


async def stage(sessions, actor):
    async with sessions.begin() as db:
        db.add(InstalledPlugin(id="example.daily", registry_identity="off"))
        await db.flush()
        db.add(
            PluginOperation(
                id=str(OPERATION),
                plugin_id="example.daily",
                actor=hashlib.sha256(actor.encode()).hexdigest(),
                action="install",
                idempotency_key="key",
                request_sha256="a" * 64,
                candidate={},
                before_generation=0,
                desired_generation=1,
                stage="pending_restart",
                status="running",
            )
        )
        await db.flush()
        db.add(
            PluginActivationSlot(
                id=1,
                operation_id=str(OPERATION),
                boot_generation=5,
                fencing_token=1,
                candidate={"restart_boot_generation": 5},
            )
        )


async def finish(sessions, status="succeeded"):
    async with sessions.begin() as db:
        operation = await db.get(PluginOperation, str(OPERATION))
        operation.status = status


class Host:
    def __init__(self, sessions):
        self.now = 4000.0
        self.utc = 1900000000.0
        self.db = sessions
        self.old = self.start()
        self.cookie = self.old.sessions.issue(70)
        self.other = self.old.sessions.issue(90)
        self.actor = hashlib.sha256(self.cookie.encode()).hexdigest()
        self.boot = Boot(6, OPERATION, True, self.utc, self.now)

    def start(self):
        store = SessionStore(clock=lambda: self.now)
        return RestartContinuity(store, self.db, wall=lambda: self.utc, monotonic=lambda: self.now)

    def advance(self, seconds):
        self.now += seconds
        self.utc += seconds

    async def arm(self):
        await self.old.restart(Supervisor(), OPERATION, self.actor)


@pytest.fixture
async def host(sessions):
    h = Host(sessions)
    await stage(sessions, h.actor)
    return h


async def test_only_initiator_and_its_other_tab_reconnect_with_original_expiry(host):
    host.advance(12)
    await host.arm()
    async with host.db() as db:
        row = (await db.scalars(select(PluginRestartSession))).one()
        assert row.session_hash == host.actor and row.original_expiry.replace(
            tzinfo=UTC
        ).timestamp() == pytest.approx(1900000070, abs=1e-6, rel=0)
    await finish(host.db)
    host.advance(15)
    new = host.start()
    assert await new.restore(host.boot)
    assert new.sessions.valid(host.cookie) and new.sessions.valid(host.cookie)
    assert not new.sessions.valid(host.other)
    assert not await host.start().restore(host.boot)
    host.advance(43)
    assert not new.sessions.valid(host.cookie)


@pytest.mark.parametrize(
    "reason", ["logout", "expired", "ordinary", "failed", "clock", "wrong_generation"]
)
async def test_abandoned_or_uncertain_restart_always_requires_login(host, reason):
    await host.arm()
    await finish(host.db, "failed" if reason == "failed" else "succeeded")
    if reason == "logout":
        await host.old.logout([host.cookie])
    elif reason == "expired":
        host.advance(71)
    elif reason == "ordinary":
        host.boot = Boot(6, None, True)
    elif reason == "clock":
        host.now += 5
    elif reason == "wrong_generation":
        host.boot = Boot(7, OPERATION, True, host.utc, host.now)
    new = host.start()
    assert not await new.restore(host.boot)
    assert not new.sessions.valid(host.cookie)
    assert not await new.restore(Boot(6, OPERATION, True, host.utc, host.now))


async def test_logout_while_snapshot_commit_is_in_flight(host, monkeypatch):
    started, resume = asyncio.Event(), asyncio.Event()
    real_arm = host.old.repository.arm

    async def pause(*args):
        started.set()
        await resume.wait()
        return await real_arm(*args)

    monkeypatch.setattr(host.old.repository, "arm", pause)
    arming = asyncio.create_task(host.arm())
    await started.wait()
    logout = asyncio.create_task(host.old.logout([host.cookie]))
    resume.set()
    await asyncio.gather(arming, logout)
    await finish(host.db)
    assert not await host.start().restore(host.boot)


async def test_logged_out_session_cannot_arm_and_other_live_cookie_cannot_claim_operation(host):
    with pytest.raises(RestartUnavailable, match="restart_not_pending"):
        await host.old.restart(
            Supervisor(), OPERATION, hashlib.sha256(host.other.encode()).hexdigest()
        )
    await host.old.logout([host.cookie])
    with pytest.raises(RestartUnavailable, match="session_expired"):
        await host.arm()


@pytest.mark.parametrize("logged_out", [False, True])
async def test_http_cookie_on_normal_private_api_after_boot(sessions, monkeypatch, logged_out):
    import httpx
    from support.auth import BASE, TOKEN, build

    from app.core.auth import COOKIE_NAME

    host = Host(sessions)

    def app():
        application = build(monkeypatch, app_public_url=BASE)
        continuity = RestartContinuity(
            application.state.ui_sessions,
            host.db,
            wall=lambda: host.utc,
            monotonic=lambda: host.now,
        )
        application.state.plugin_restart_sessions = continuity
        transport = httpx.ASGITransport(app=application)
        return continuity, httpx.AsyncClient(transport=transport, base_url=BASE)

    old, client = app()
    async with client:
        login = await client.post("/login", data={"token": TOKEN, "next": "/"})
        cookie = login.cookies[COOKIE_NAME]
        assert (
            "HttpOnly" in login.headers["set-cookie"]
            and "SameSite=strict" in login.headers["set-cookie"]
        )
        actor = hashlib.sha256(cookie.encode()).hexdigest()
        await stage(sessions, actor)
        await old.restart(Supervisor(), OPERATION, actor)
        if logged_out:
            assert (await client.post("/logout", headers={"origin": BASE})).status_code == 303
    await finish(sessions)
    new, client = app()
    assert await new.restore(host.boot) == (not logged_out)
    async with client:
        response = await client.get("/api/probe", headers={"cookie": f"{COOKIE_NAME}={cookie}"})
        assert response.status_code == (401 if logged_out else 200)
        denied = await client.get("/api/probe", headers={"cookie": f"{COOKIE_NAME}={host.other}"})
        assert denied.status_code == 401


async def test_two_minute_deadline_for_long_lived_cookie(sessions):
    host = Host(sessions)
    host.cookie = host.old.sessions.issue(3600)
    host.actor = hashlib.sha256(host.cookie.encode()).hexdigest()
    await stage(sessions, host.actor)
    await host.arm()
    await finish(sessions)
    host.advance(120)
    assert not await host.start().restore(host.boot)


async def test_login_eviction_during_drain_invalidates_the_snapshot(host, monkeypatch):
    monkeypatch.setattr(host.old.sessions, "MAX_SESSIONS", 2)
    await host.arm()
    new_cookie = await host.old.issue(200)
    assert host.old.sessions.valid(new_cookie)
    assert not host.old.sessions.valid(host.cookie)
    await finish(host.db)
    assert not await host.start().restore(host.boot)
