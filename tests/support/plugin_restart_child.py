"""Synthetic lifecycle around the real login router, middleware, PG repository and supervisor."""

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.login import router
from app.core.auth import SessionStore, UITokenMiddleware, authenticated_session_digest
from app.core.config import Settings
from app.models.plugins import InstalledPlugin, PluginActivationSlot, PluginOperation
from app.services.operations.plugin_restart import ManagedSupervisor, RestartContinuity

supervisor = ManagedSupervisor.from_environment()
sessions = SessionStore()
settings = Settings(_env_file=None, app_env="test", app_public_url="http://healthos.localhost:8000")


@asynccontextmanager
async def lifespan(app):
    engine = create_async_engine(os.environ["DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        boot = await asyncio.to_thread(supervisor.probe)
        async with factory.begin() as db:
            assert await db.scalar(text("SELECT current_user")) == "healthos_app"
            if boot.operation:
                op = await db.get(PluginOperation, str(boot.operation))
                assert op.status == "running" and op.stage == "pending_restart"
                # The fixture stands in for P17's successful lifecycle boot.
                op.status = "succeeded"
        continuity = RestartContinuity(sessions, factory)
        await continuity.restore(boot)
        app.state.plugin_restart_sessions = continuity
        app.state.restart_factory = factory
        yield
    finally:
        await engine.dispose()


app = FastAPI(lifespan=lifespan)
app.state.settings = settings
app.state.ui_sessions = sessions
app.include_router(router)
app.add_middleware(UITokenMiddleware, token=settings.app_ui_token, sessions=sessions)


@app.get("/health/live")
def live():
    return {"status": "ok"}


@app.get("/status")
async def status():
    boot = await asyncio.to_thread(supervisor.probe)
    return {**asdict(boot), "parent": os.getppid()}


@app.post("/restart/{operation}")
async def restart(operation: UUID, request: Request):
    actor = authenticated_session_digest(request.headers, sessions)
    if not actor:
        raise HTTPException(401)
    boot = await asyncio.to_thread(supervisor.probe)
    async with app.state.restart_factory.begin() as db:
        db.add(InstalledPlugin(id="example.daily", registry_identity="off"))
        await db.flush()
        db.add(
            PluginOperation(
                id=str(operation),
                plugin_id="example.daily",
                actor=hashlib.sha256(actor.encode()).hexdigest(),
                action="install",
                idempotency_key="synthetic",
                request_sha256="0" * 64,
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
                operation_id=str(operation),
                boot_generation=boot.generation,
                fencing_token=1,
                candidate={"restart_boot_generation": boot.generation},
            )
        )
    await app.state.plugin_restart_sessions.restart(supervisor, operation, actor)
    return {"requested": True}
