"""Run P15's browser leaf against the authenticated P13 app and a fresh local catalog.

From the repo root: uv run --frozen --extra dev python tests/e2e/plugin_management.py
Needs the frontend dependencies and Playwright Chromium. All application state is disposable.
"""

import asyncio
import os
import secrets
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.responses import HTMLResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "frontend/src"
DRIVER = Path(__file__).with_suffix(".cjs")
PORTABLE_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="/leaf/styles/base.css">
<link rel="stylesheet" href="/leaf/plugins/styles.css"></head>
<body style="margin:0;display:grid;height:100dvh;grid-template-rows:minmax(0,1fr)">
<main id="fixture" style="min-height:0;min-width:0"></main>
<script type="module" src="/fixture-entry.js"></script></body></html>"""
ENTRY = """import {mountPluginManager} from '/leaf/plugins/registry.js';
import {createPluginAPI} from '/leaf/plugins/api.js';
mountPluginManager(document.querySelector('#fixture'), {api:createPluginAPI(), locale:'en',
  shareDetails:new Map([['example.daily',{repository:'https://github.com/example/healthos-daily',
    version:'0.1.0',tag:'v0.1.0'}]])});"""


async def page(request):
    return HTMLResponse(PORTABLE_PAGE)


async def entry(request):
    return Response(ENTRY, media_type="text/javascript")


@asynccontextmanager
async def serving(app):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(
            uvicorn.Config(app, lifespan="off", log_level="warning", access_log=False)
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(20):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Fixture server exited early")
                    await asyncio.sleep(0.02)
            yield f"http://healthos.localhost:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


async def browser(base, site):
    process = await asyncio.create_subprocess_exec(
        "node",
        str(DRIVER),
        env={**os.environ, "HEALTHOS_P15_URL": base},
        stdout=asyncio.subprocess.PIPE,
    )
    assert process.stdout
    restarted = False
    try:
        async with asyncio.timeout(120):
            async for line in process.stdout:
                if line.strip() == b"P15_RESTART":
                    assert not restarted
                    boot = site.harness.service(2)
                    boot.configuration = site.host.config
                    site.host.lifecycle = boot
                    results = await boot.boot()
                    assert [item.status for item in results] == ["active"]
                    restarted = True
                else:
                    print(line.decode().rstrip(), flush=True)
            assert await process.wait() == 0 and restarted
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def exercise(work):
    from app.api.plugin_api import PluginAPI
    from app.db.base import Base
    from app.main import create_app
    from app.models.plugins import InstalledPlugin, PluginSettings
    from app.services.operations.plugin_state_storage import ActivationPointers
    from tests.support.sqlite_database import install
    from tests.test_plugin_api import ID, management_site

    install()
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with management_site(sessions, ActivationPointers(work / "pointers"), work) as site:
            app = create_app(plugins=PluginAPI(management=site.host))
            app.router.routes[:0] = [
                Route("/plugin-fixture", page),
                Route("/fixture-entry.js", entry),
                Mount("/leaf", app=StaticFiles(directory=SOURCE)),
            ]
            async with serving(app) as url:
                await browser(url, site)
            async with sessions() as db:
                plugin = await db.get(InstalledPlugin, ID)
                settings = await db.get(PluginSettings, ID)
                assert plugin.state == "active" and settings.generation > 0
                facts = await site.host.settings(await site.host.target(ID, "fixture", None))
                assert facts["values"] == {"limit": 3}
                assert facts["secrets_present"]["receiver_token"]
                receiver = await site.host.receiver(ID, "daily", "fixture")
                assert receiver["handler_enabled"] and not receiver["granted"]
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
    with TemporaryDirectory(prefix="healthos-p15-browser-") as folder:
        work = Path(folder)
        os.chdir(work)  # Settings sees no operator .env, credentials or configured sources.
        os.environ.update(
            APP_ENV="test",
            APP_UI_TOKEN=secrets.token_urlsafe(32),
            DATABASE_URL=f"sqlite+aiosqlite:///{work / 'synthetic.db'}",
            APP_PUBLIC_URL="",
            HEALTHOS_SOURCES="none",
        )
        try:
            asyncio.run(exercise(work))
        finally:
            os.chdir(ROOT)
    print("P15 durable version, settings and revoked grant verified on synthetic SQLite.")
