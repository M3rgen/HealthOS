"""Lazy CLI composition. Repair and secret administration never discover plugin code."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import typer

from app.core.plugin_types import PluginStateError
from app.db.session import database_lifespan
from app.runtime import plugin_host
from app.services.operations.metric_history_store import MetricHistoryStore
from app.services.operations.plugin_catalog import await_worker

from ._context import context
from .plugin_commands import PluginCommands
from .plugin_development import DevelopmentHost, PluginCommandError
from .plugin_operator import CoreRecovery, PluginOperator
from .plugin_supervisor import launch, mark_safe_boot


def safe_marker(root: Path) -> bool:
    try:
        (root / "safe-mode").lstat()
    except FileNotFoundError:
        return False
    return True


async def retained_status(owner: str) -> Mapping[str, object]:
    settings = context.settings()
    async with database_lifespan(settings, context.session_factory()) as sessions:
        host = plugin_host(
            settings, sessions, safe_mode=safe_marker(settings.healthos_plugin_state_dir)
        )
        return await host.status(owner, retained_only=True)


@asynccontextmanager
async def operator(owner: str | None = None) -> AsyncIterator[PluginOperator]:
    settings = context.settings()
    async with database_lifespan(settings, context.session_factory()) as sessions:
        safe = settings.healthos_plugins_safe_mode or safe_marker(
            settings.healthos_plugin_state_dir
        )
        if owner is not None and safe:
            raise PluginCommandError("safe_mode_active", 1)
        host = plugin_host(settings, sessions, safe_mode=safe)
        try:
            if owner is not None:
                try:
                    await host.load_operator(owner)
                except PluginStateError as error:
                    if str(error) != "worker_in_use":
                        raise
                    raise PluginCommandError("worker_in_use", 1) from None
            yield host.operator
        finally:
            await await_worker(host.shutdown())


async def umay_catalog() -> tuple[bytes, str]:
    """Build the same catalog the app builds, from every active release, then stop the workers."""
    settings = context.settings()
    async with database_lifespan(settings, context.session_factory()) as sessions:
        if settings.healthos_plugins_safe_mode or safe_marker(settings.healthos_plugin_state_dir):
            raise PluginCommandError("safe_mode_active", 1)
        host = plugin_host(settings, sessions, safe_mode=False)
        try:
            try:
                await host.load_operator()
            except PluginStateError as error:
                if str(error) != "worker_in_use":
                    raise
                raise PluginCommandError("worker_in_use", 1) from None
            try:
                catalog = host.tools.snapshot()
            except ValueError:
                raise PluginCommandError("tool_catalog_invalid", 1) from None
            return catalog.encoded, catalog.digest
        finally:
            await await_worker(host.shutdown())


@asynccontextmanager
async def recovery() -> AsyncIterator[CoreRecovery]:
    settings = context.settings()
    async with database_lifespan(settings, context.session_factory()) as sessions:
        host = plugin_host(settings, sessions, safe_mode=True)
        try:
            yield CoreRecovery(host.lifecycle)
        finally:
            await await_worker(host.shutdown())


@asynccontextmanager
async def metric_history() -> AsyncIterator[MetricHistoryStore]:
    settings = context.settings()
    async with database_lifespan(settings, context.session_factory()) as sessions:
        yield MetricHistoryStore(sessions)


def development() -> DevelopmentHost:
    settings = context.settings()
    return DevelopmentHost(
        settings.production,
        settings.healthos_plugins_safe_mode or safe_marker(settings.healthos_plugin_state_dir),
        partial(launch, state_root=settings.healthos_plugin_state_dir),
        partial(mark_safe_boot, root=settings.healthos_plugin_state_dir),
    )


def bind_commands(ctx: typer.Context) -> None:
    if ctx.find_object(PluginCommands) is None:
        ctx.obj = PluginCommands(
            operator,
            recovery,
            development,
            active_operator=operator,
            history=metric_history,
            status_reader=retained_status,
            umay_catalog=umay_catalog,
        )
