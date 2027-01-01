from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from functools import partial
from os import PathLike, stat_result
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.telemetry import TelemetryConfig
from sqlalchemy import text
from starlette.types import ASGIApp, Scope

from app.api import (
    apple,
    apple_receiver,
    auth,
    backfill,
    codex,
    context_journal,
    dashboard,
    dashboard_explanation,
    demo,
    devices,
    fit_import,
    garmin,
    google_health,
    health,
    login,
    map_tiles,
    plan,
    plugin_api,
    plugin_assets,
    plugin_dispatch,
    plugin_webhooks,
    profile,
    read_limits,
    sync,
    themes,
    umay_confirmation,
    webhooks,
)
from app.api import settings as settings_api
from app.core.auth import SessionStore, UITokenMiddleware
from app.core.canonical_host import CanonicalHostMiddleware, redirect_enabled
from app.core.config import Settings, get_settings
from app.core.host_validation import HostValidationMiddleware, PublicWebhookPolicy
from app.core.logging import configure_logging, event
from app.core.oauth_state import OAuthStateStore
from app.core.request_limits import WriteLimits
from app.core.role_policy import (
    PRIVILEGED_MIGRATION_STEP,
    SuperuserRuntimeRefused,
    superuser_grace,
)
from app.core.security_headers import SecurityHeadersMiddleware
from app.core.sources import garmin_key_mode, permissive_key_mode
from app.core.version import app_version
from app.db.role_check import PRIVILEGED_ROLE, SUPERUSER, database_role_risk
from app.db.session import SessionLocal, database_lifespan
from app.runtime import Runtime, build_runtime, configure_sync_completions
from app.services.dashboard_views.active_readers import ReadSnapshotMiddleware
from app.services.dashboard_views.overview_warmup import OverviewWarmup, overview_warmup
from app.services.operations import profile as profile_service
from app.services.providers import apple_import
from app.services.synchronization.scheduler import (
    SchedulerServices,
    add_overview_warmup,
    bind_plugin_work,
    build_scheduler,
    reconcile_plugin_work,
)
from app.sync.incremental import STALE_RUNNING_AFTER

if TYPE_CHECKING:
    from app.plugin_runtime import PluginHost
    from app.services.synchronization.scheduler_shutdown import AppScheduler

logger = logging.getLogger(__name__)
# atlas-male.a72001cc.glb: a content-hashed name never changes meaning, so it can be cached
# forever; anything else under /models must be revalidated.
HASHED_NAME = re.compile(r"[^/]+[.-][0-9a-f]{8,64}\.[A-Za-z0-9]+")


class ModelFiles(StaticFiles):
    def file_response(
        self,
        full_path: str | PathLike[str],
        stat_result: stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        hashed = HASHED_NAME.fullmatch(Path(full_path).name)
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if hashed else "no-cache"
        )
        return response


async def recover_stale_running(runtime: Runtime, delay: timedelta = timedelta(0)) -> None:
    if delay:
        # A little past the threshold, so a row last touched just before startup is stale.
        await asyncio.sleep(delay.total_seconds() + 60)
    await runtime.incremental.recover_interrupted()
    await runtime.webhook_processor.recover_running()


def gate_database_role(state: Any, settings: Settings, today: date | None = None) -> None:
    """Refuse a privileged login in production unless a dated opt-in still covers today.

    The schema owner without superuser stays a warning: it can still disable the guards of the
    tables it owns, which ``provision-app-role`` takes away once the operator opts in.
    """
    risk = getattr(state, "database_role_risk", None)
    if risk in {SUPERUSER, PRIVILEGED_ROLE}:
        kind = "PRIVILEGED" if risk == PRIVILEGED_ROLE else "SUPERUSER"
        try:
            until = superuser_grace(
                settings.healthos_allow_superuser_until,
                today or datetime.now(UTC).date(),
                privileged=risk == PRIVILEGED_ROLE,
            )
        except SuperuserRuntimeRefused as refused:
            # The message itself: the log filter keeps exception text out of every record.
            logger.error("%s", refused, extra={"event": f"DATABASE_ROLE_{kind}_REFUSED"})
            raise
        state.database_role_grace_until = until
        description = "a privileged role" if risk == PRIVILEGED_ROLE else "a superuser"
        step = (
            PRIVILEGED_MIGRATION_STEP
            if risk == PRIVILEGED_ROLE
            else "Set POSTGRES_APP_USER and POSTGRES_APP_PASSWORD (docs/DEPLOYMENT.md)."
        )
        logger.warning(
            f"The application connects to PostgreSQL as {description} until %s "
            f"(HEALTHOS_ALLOW_SUPERUSER_UNTIL); after that day it refuses to start. {step}",
            until.isoformat(),
            extra={"event": f"DATABASE_ROLE_{kind}_GRACE"},
        )
    elif risk:
        logger.warning(
            "The application connects to PostgreSQL as %s: an SQL bug could reach "
            "what that role can do. Set POSTGRES_APP_USER and POSTGRES_APP_PASSWORD "
            "(docs/RUNBOOK.md).",
            risk,
            extra={"event": "DATABASE_ROLE_UNRESTRICTED"},
        )


def warn_ignored_google_roots(settings: Settings) -> None:
    if settings.google_token_encryption_keys_old:
        logger.warning(
            "GOOGLE_TOKEN_ENCRYPTION_KEYS_OLD is set but no longer read: "
            "retired roots never decrypt stored Google tokens; "
            "a rotated or restored root needs a new Google consent.",
            extra={
                "event": "GOOGLE_TOKEN_KEYS_OLD_IGNORED",
                "count": len(settings.google_token_encryption_keys_old),
            },
        )


def warn_garmin_key_permissions(settings: Settings) -> None:
    if settings.garmin_enabled and permissive_key_mode(
        mode := garmin_key_mode(settings.garmin_api_key_file)
    ):
        mode_text = f"{mode:o}"
        logger.warning(
            "The Garmin API key file is readable by group or others: "
            "expected mode 600 or 400, found %s. A future release will refuse "
            "to start; run chmod 600 on the key file.",
            mode_text,
            extra={"event": "GARMIN_KEY_FILE_PERMISSIVE", "mode": mode_text},
        )


async def _schedule_plugin_work(
    scheduler: AppScheduler, plugins: PluginHost, *, retained_subscribers: bool
) -> None:
    if (
        plugins.lifecycle.needs_reconciliation
        or retained_subscribers
        or plugins.development.loaded is not None
    ):
        changed = bind_plugin_work(
            scheduler, plugins.jobs, plugins.events, plugins.lifecycle.failures.reconcile
        )
        plugins.lifecycle.registrations_changed = changed
        plugins.development.registrations_changed = changed
    await reconcile_plugin_work(scheduler, plugins.jobs, plugins.events)


def _spawn_overview_warmup(runtime: Runtime, warmup: OverviewWarmup | None) -> None:
    if warmup is not None:
        # Not awaited: a reader arriving meanwhile shares the pages it has already read.
        runtime.spawn(warmup.run())


@asynccontextmanager
async def _application_lifespan(app: FastAPI, settings: Settings, runtime: Runtime):
    async with database_lifespan(settings, SessionLocal):
        scheduler = None
        try:
            event(logger, "APPLICATION_STARTING")
            async with SessionLocal() as session:
                await session.execute(text("SELECT 1"))
                if settings.production:
                    app.state.database_role_risk = await database_role_risk(session)
            event(logger, "DATABASE_READY")
            gate_database_role(app.state, settings)
            warn_ignored_google_roots(settings)
            warn_garmin_key_permissions(settings)
            await profile_service.seed_from_deployment(SessionLocal, settings.healthos_profile_sex)
            plugins = getattr(runtime, "plugins", None)
            retained_subscribers = False
            if plugins is not None:
                await plugins.boot()
                retained_subscribers = await configure_sync_completions(runtime)
                if plugins.boot_info is not None and runtime.restart_sessions is not None:
                    await runtime.restart_sessions.restore(plugins.boot_info)
                    app.state.plugin_restart_sessions = runtime.restart_sessions
            warmup = overview_warmup(SessionLocal, settings)
            if settings.apple_enabled:
                await apple_import.recover_interrupted(SessionLocal)
            if settings.google_enabled:
                await runtime.webhook_status.start()
                # Recover Google jobs only while that source is selected; keep archived state
                # untouched in archive-only mode, including interrupted work.
                await recover_stale_running(runtime)
                if settings.app_env != "test":
                    runtime.spawn(recover_stale_running(runtime, delay=STALE_RUNNING_AFTER))
            if runtime.scheduler_needed(settings):
                scheduler = build_scheduler(
                    settings,
                    runtime.reconciliation,
                    services=SchedulerServices(
                        watchdog=runtime.watchdog,
                        pipeline_health=runtime.pipeline_health,
                        identity=runtime.identity,
                        derived=runtime.derived,
                        garmin=runtime.garmin,
                        webhooks=runtime.webhook_processor,
                    ),
                )
                add_overview_warmup(scheduler, settings, warmup)
                if plugins is not None:
                    await _schedule_plugin_work(
                        scheduler, plugins, retained_subscribers=retained_subscribers
                    )
                scheduler.start()
                runtime.scheduler = scheduler
                event(
                    logger,
                    "SCHEDULER_STARTED",
                    reconciliation_enabled=settings.reconciliation_enabled,
                    watchdog_enabled=settings.watchdog_enabled,
                    identity_reconcile_enabled=settings.identity_reconcile_enabled,
                    garmin_enabled=settings.garmin_enabled,
                )
                if (
                    settings.google_enabled or settings.garmin_enabled
                ) and settings.watchdog_enabled:
                    runtime.spawn(runtime.watchdog.startup_check())
            _spawn_overview_warmup(runtime, warmup)
            event(logger, "APPLICATION_READY")
            yield
            event(logger, "APPLICATION_STOPPING")
        finally:
            try:
                if scheduler:
                    if (plugins := getattr(runtime, "plugins", None)) is not None:
                        plugins.lifecycle.registrations_changed = None
                        plugins.development.registrations_changed = None
                        plugins.close_admissions()
                    await scheduler.shutdown_and_wait()
                    runtime.scheduler = None
            finally:
                await runtime.shutdown()


# HealthOS holds health data and sends no telemetry at runtime: FastAPI's built-in OpenTelemetry
# stays off whatever FASTAPI_OTEL_AUTO_CONFIGURE and OTEL_* say (tests/test_telemetry_disabled.py).
_NO_TELEMETRY: TelemetryConfig = {
    "tracing": False,
    "metrics": False,
    "logs": False,
    "operation_spans": False,
    "auto_configure": False,
}


def install_boundaries(
    application: FastAPI,
    settings: Settings,
    runtime: Runtime,
    *,
    plugins: plugin_api.PluginAPI | None,
    docs: bool,
) -> None:
    host = getattr(runtime, "plugins", None)
    if not settings.healthos_plugins_enabled or settings.healthos_plugins_safe_mode:
        plugins = None
    if plugins is None and host is not None:
        plugins = plugin_api.PluginAPI(
            management=host.management,
            write_budget=host.runtime.write_budget,
            assets=plugin_assets.PluginAssets(host.runtime, host.active_plugin),
            extensions=plugin_dispatch.PluginExtensions(
                runtime=host.runtime,
                context=host.contexts.route,
                readonly_db=host.readonly_db,
                imports=host.imports,
                webhooks=host.webhooks,
                exports=host.exports,
                sending=host.sending,
                public_lookup=host.public_lookup,
                receiver_status=host.status,
                sources=host.sources,
                read_source=host.route_read_source,
            ),
        )
    application.state.plugin_readers = host.readers if host is not None else None
    sessions = getattr(runtime, "ui_sessions", None) or SessionStore()
    application.state.ui_sessions = sessions
    application.state.oauth_states = OAuthStateStore()
    policy = PublicWebhookPolicy(
        settings.google_health_webhook_endpoint_uri if settings.google_enabled else None,
        receiver_lookup=plugin_webhooks.lookup_public_receiver if plugins is not None else None,
        apple_endpoint=settings.active_apple_receiver_endpoint,
    )
    # Last added runs first. Host and UI auth share the admission used by dispatch.
    read_limits.install(application)
    application.add_middleware(ReadSnapshotMiddleware)
    if plugins is not None:
        plugin_api.install(application, plugins)
    application.add_middleware(
        UITokenMiddleware, token=settings.app_ui_token, sessions=sessions, policy=policy
    )
    application.add_middleware(
        CanonicalHostMiddleware, enabled=redirect_enabled(settings.app_public_url)
    )
    application.add_middleware(HostValidationMiddleware, policy=policy)
    application.add_middleware(plugin_assets.PluginWorkerGuard)
    application.add_middleware(SecurityHeadersMiddleware, docs_enabled=docs)


class HealthOSApplication(FastAPI):
    def build_middleware_stack(self) -> ASGIApp:
        # Cover the error response generated by FastAPI outside its user middleware.
        return dashboard_explanation.private_cache_boundary(super().build_middleware_stack())


def create_app(
    *, plugins: plugin_api.PluginAPI | None = None, static_root: Path | None = None
) -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    runtime = build_runtime(settings, SessionLocal)

    # The interactive docs need inline scripts and the jsDelivr CDN (see
    # security_headers.DOCS_POLICY); they are a development tool, so production, where
    # the login cookie lives, serves none of them.
    docs = not settings.production
    application = HealthOSApplication(
        title="HealthOS",
        version=app_version(),
        description="Read-only, raw-first archive of your own health data",
        lifespan=partial(_application_lifespan, settings=settings, runtime=runtime),
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
        telemetry=_NO_TELEMETRY,
    )
    application.state.settings = settings
    application.state.runtime = runtime
    application.state.write_limits = WriteLimits(settings)
    application.state.theme_registry = themes.build_registry(settings)
    install_boundaries(application, settings, runtime, plugins=plugins, docs=docs)
    application.include_router(health.router)
    application.include_router(login.router)
    if settings.google_enabled:
        for router in (
            auth.router,
            sync.router,
            sync.coverage_router,
            backfill.router,
            google_health.router,
            webhooks.router,
        ):
            application.include_router(router)
    application.include_router(fit_import.router)
    application.include_router(dashboard.router)
    application.include_router(codex.router)
    application.include_router(umay_confirmation.router)
    application.include_router(settings_api.router)
    application.include_router(themes.router)
    application.include_router(profile.router)
    application.include_router(context_journal.router)
    application.include_router(plan.router)
    application.include_router(map_tiles.router)
    application.include_router(devices.router)
    application.include_router(demo.router)
    if settings.garmin_enabled:
        application.include_router(garmin.router)
    if settings.apple_enabled:
        application.state.apple_sessions = SessionLocal
        application.include_router(apple.router)
        if settings.active_apple_receiver_endpoint is not None:
            application.include_router(apple_receiver.router)
    static = static_root if static_root is not None else Path(__file__).parent / "static"
    if static.is_dir():
        application.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")
        if (static / "models").is_dir():
            application.mount("/models", ModelFiles(directory=static / "models"), name="models")

        @application.get("/", include_in_schema=False)
        async def index():
            return FileResponse(static / "index.html", headers={"Cache-Control": "no-cache"})

    return application


app = create_app()
