"""Separate interpreters for the installed-plugin CLI and supervisor regressions."""

import asyncio
import os
import sys
from pathlib import Path

import typer
import uvicorn
from pytest import MonkeyPatch
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.cli import main as cli
from app.cli.plugin_supervisor import supervise
from app.services.operations.plugin_restart import ManagedSupervisor
from support.sqlite_database import install


def database(root):
    engine = create_async_engine(f"sqlite+aiosqlite:///{root / 'state.db'}", poolclass=NullPool)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def serve(root):
    from test_plugin_composition import UI_TOKEN, application

    engine, sessions = database(root)
    try:
        with MonkeyPatch.context() as patch:
            app = application(
                patch,
                sessions,
                root,
                ui=UI_TOKEN,
                safe=os.environ.get("HEALTHOS_PLUGINS_SAFE_MODE") == "1",
            )
            host = app.state.runtime.plugins
            host.supervisor = ManagedSupervisor.from_environment()
            server = uvicorn.Server(
                uvicorn.Config(app, host="localhost", port=0, log_level="critical")
            )

            async def announce():
                async with asyncio.timeout(12):
                    while not server.started:  # noqa: ASYNC110 - Uvicorn has no readiness event.
                        await asyncio.sleep(0.02)
                assert host.lifecycle.safe_mode and not host.registry.snapshot()
                (root / "serving").touch()

            async with asyncio.TaskGroup() as group:
                group.create_task(announce())
                group.create_task(server.serve())
    finally:
        await engine.dispose()


def main(root, mode, *args):
    from test_plugin_composition import UI_TOKEN, application

    if mode == "supervise":
        return supervise(
            [sys.executable, __file__, str(root), "serve"],
            root / "state",
            compose=False,
            healthy=lambda: True,
        )
    if mode == "serve":
        asyncio.run(serve(root))
        return 0
    engine, sessions = database(root)
    try:
        with MonkeyPatch.context() as patch:
            app = application(patch, sessions, root, ui=UI_TOKEN)
            patch.setattr(cli, "get_settings", lambda: app.state.settings)
            patch.setattr(cli, "SessionLocal", sessions)
            result = cli.app(["plugin", *args], standalone_mode=False)
            return result if isinstance(result, int) else 0
    except typer.Exit as error:
        return error.exit_code
    finally:
        asyncio.run(engine.dispose())


if __name__ == "__main__":
    install()
    raise SystemExit(main(Path(sys.argv[1]), *sys.argv[2:]))
