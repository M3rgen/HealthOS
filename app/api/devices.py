from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import runtime as runtime_dep
from app.api.deps import settings as settings_dep
from app.core.config import Settings
from app.db.session import get_session
from app.runtime import Runtime
from app.schemas.status import DeviceReport, IdentityRuleReport
from app.services.dashboard_views.devices import Thresholds, device_report
from app.services.dashboard_views.identity_rules import identity_rule_report
from app.services.identities.source_precedence import Policy

router = APIRouter(tags=["devices"])


@router.get("/api/devices", response_model=DeviceReport)
async def devices(
    response: Response,
    session: AsyncSession = Depends(get_session),
    runtime: Runtime = Depends(runtime_dep),
    settings: Settings = Depends(settings_dep),
) -> DeviceReport:
    """Cihazlarım: every device the archive has seen, with its freshness status; Google's
    paired-device sync times when Google answers (``google: unavailable`` otherwise)."""
    response.headers["Cache-Control"] = "no-store"
    return await device_report(
        session,
        paired_devices=runtime.discovery.devices if settings.google_enabled else None,
        thresholds=Thresholds(settings.devices_connected_hours, settings.devices_delayed_days),
        policy=Policy.from_settings(settings),
        garmin_name=settings.garmin_device_name,
    )


@router.get("/api/identity/rules", response_model=IdentityRuleReport)
async def identity_rules(
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> IdentityRuleReport:
    """Count the outcomes of the archive's identity rules on request."""
    response.headers["Cache-Control"] = "no-store"
    return await identity_rule_report(session)
