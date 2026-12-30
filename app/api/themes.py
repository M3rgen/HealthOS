"""Themes: the installed ones, their sheets from this origin, and the list to install from.

Reading is behind the login like every ``/api/`` route. A call that makes the server look at the
registry or write brings in content from outside the project, so it is admitted as a plugin write
is: a configured login, the deliberate request header and, from a browser session, this page's
own origin. It spends the manual write budget. Nothing goes out on a GET.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import bounded_body, json_request_body, require_budget, require_job_request
from app.api.deps import settings as settings_dep
from app.api.plugin_api import require_operator_write
from app.core.config import Settings
from app.core.plugin_types import DEFAULT_BUDGETS
from app.core.theme_package import THEME_ID, RuleBroken, ThemeError, ThemePackage
from app.core.theme_sheet import RULES
from app.core.version import app_version
from app.db.session import get_session
from app.schemas.themes import (
    InstalledThemeList,
    ListedTheme,
    ThemeInfo,
    ThemeProblem,
    ThemeRefusal,
    ThemeRemoval,
    ThemeStoreList,
)
from app.services.operations import settings as appearance
from app.services.operations import themes

router = APIRouter(prefix="/api/themes", tags=["themes"])

MAX_BODY_BYTES = 1024
MAX_REFUSALS = 20
# No browser may keep a sheet. With "no-cache" and an ETag, Chromium filled a second link to the
# same address from memory after the server had answered 404, so a removed theme, or one that a
# stricter HealthOS refuses, stayed on the page. Without a copy an ETag has nothing to confirm. An
# error is not kept either: a missing theme would look missing after its installation.
# Firefox reuses a sheet for the same address in one tab whatever this header says. Only the page
# can prevent that, by asking under a new address: the route ignores a query.
NO_STORE = {"Cache-Control": "no-store"}
STATUS = {
    "theme_not_listed": 404,
    "theme_changed": 409,
    "theme_limit": 409,
    "theme_older": 409,
    "theme_incompatible": 409,
    "theme_refused": 422,
    "theme_list_busy": 429,
    "theme_list_refused": 502,
    "registry_off": 503,
    "registry_unavailable": 503,
    "theme_storage_unavailable": 503,
}


class ThemeInstall(BaseModel):
    """The ``sha256`` the store list gave. It covers the whole entry, so a theme of which anything
    has changed since then is not installed. ``downgrade`` replaces a newer installed version."""

    model_config = ConfigDict(extra="forbid", strict=True)

    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    downgrade: bool = False


def refusal(error: RuleBroken) -> ThemeRefusal:
    return {
        "rule": error.number,
        "message": RULES[error.rule],
        "line": error.line,
        "field": error.field,
        "about": error.about or None,
        "allowed": error.allowed or None,
    }


def problem(error: ThemeError) -> ThemeProblem:
    """The first broken rule in the fields a page shows, and every one of them in ``refusals``."""
    if not isinstance(error, RuleBroken):
        nothing = dict.fromkeys(("rule", "message", "line", "field", "about", "allowed"))
        return cast(ThemeProblem, {"code": str(error), **nothing, "refusals": []})
    return {
        "code": str(error),
        **refusal(error),
        "refusals": [refusal(each) for each in error.all[:MAX_REFUSALS]],
    }


def refused(error: ThemeError) -> HTTPException:
    """A fixed code, or for a broken rule an object that also carries its number and words."""
    code = str(error)
    detail = problem(error) if isinstance(error, RuleBroken) else code
    return HTTPException(STATUS.get(code, 503), detail)


def installed_themes(settings: Settings = Depends(settings_dep)) -> themes.InstalledThemes:
    return themes.InstalledThemes(settings.healthos_plugin_state_dir)


def theme_registry(request: Request) -> themes.ThemeRegistry:
    return request.app.state.theme_registry


def build_registry(settings: Settings) -> themes.ThemeRegistry:
    """With plugins disabled the server has no business with the registry, so not here either."""
    enabled = settings.healthos_plugins_enabled
    return themes.ThemeRegistry(settings.healthos_plugin_registry if enabled else "off")


def require_write(request: Request) -> None:
    require_operator_write(request)
    require_budget(request.app.state.write_limits.manual)


def info(theme: ThemePackage) -> ThemeInfo:
    entry = theme.entry() | {"sha256": theme.digest}
    del entry["css"]
    return cast(ThemeInfo, entry)


def listed(offer: themes.Offer) -> ListedTheme:
    present = offer.installed
    return {
        **info(offer.theme),
        "installed_version": present.version if present else None,
        "update": present is not None and offer.theme.newer_than(present),
        "problem": problem(offer.problem) if offer.problem else None,
    }


@router.get("", response_model=InstalledThemeList)
async def installed(
    store: themes.InstalledThemes = Depends(installed_themes),
) -> InstalledThemeList:
    """The installed themes; empty without a usable state directory."""
    return {"themes": [info(theme) for theme in await asyncio.to_thread(store.list)]}


@router.get(
    "/{theme_id}.css",
    response_class=Response,
    responses={
        200: {"content": {"text/css": {}}},
        404: {"description": "Not installed"},
    },
)
async def sheet(
    theme_id: str, store: themes.InstalledThemes = Depends(installed_themes)
) -> Response:
    """An installed theme's stylesheet, checked again before it is served."""
    theme = await asyncio.to_thread(store.read, theme_id)
    if theme is None:  # Absent, damaged on disk, or refused by this version's checks.
        raise HTTPException(404, "theme_not_installed", headers=NO_STORE)
    return Response(theme.css, media_type="text/css", headers=NO_STORE)


@router.post(
    "/store",
    response_model=ThemeStoreList,
    dependencies=[Depends(require_job_request), Depends(require_write)],
)
async def store_list(
    registry: themes.ThemeRegistry = Depends(theme_registry),
    store: themes.InstalledThemes = Depends(installed_themes),
) -> ThemeStoreList:
    """Read the list from the configured registry now, beside what is installed."""
    try:
        offers = await themes.offers(registry, store, app_version())
    except ThemeError as error:
        raise refused(error) from None
    return {"themes": [listed(offer) for offer in offers]}


@router.put(
    "/{theme_id}",
    response_model=ThemeInfo,
    dependencies=[Depends(require_job_request), Depends(require_write)],
    openapi_extra=json_request_body(ThemeInstall),
)
async def install(
    theme_id: str,
    request: Request,
    registry: themes.ThemeRegistry = Depends(theme_registry),
    store: themes.InstalledThemes = Depends(installed_themes),
) -> ThemeInfo:
    """Install or update one listed theme. It does not choose it: the page's look stays."""
    try:
        async with asyncio.timeout(DEFAULT_BUDGETS.callback_seconds):
            raw = await bounded_body(request, MAX_BODY_BYTES)
    except TimeoutError:
        raise HTTPException(408, "theme_body_timeout") from None
    try:
        body = ThemeInstall.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "invalid_theme_request") from None
    if THEME_ID.fullmatch(theme_id) is None:
        raise HTTPException(404, "theme_not_listed")
    try:
        theme = await themes.install(
            registry, store, theme_id, body.sha256, app_version(), downgrade=body.downgrade
        )
    except ThemeError as error:
        raise refused(error) from None
    return info(theme)


@router.delete(
    "/{theme_id}",
    response_model=ThemeRemoval,
    dependencies=[Depends(require_job_request), Depends(require_write)],
)
async def remove(
    theme_id: str,
    store: themes.InstalledThemes = Depends(installed_themes),
    session: AsyncSession = Depends(get_session),
) -> ThemeRemoval:
    """Delete the installed copy; a stored choice of this theme returns to the default."""
    # The choice first, still uncommitted: a file that cannot be deleted leaves both as they were.
    await appearance.forget_theme(session, theme_id)
    try:
        removed = await asyncio.to_thread(store.remove, theme_id)
    except ThemeError as error:
        raise refused(error) from None
    if not removed:
        raise HTTPException(404, "theme_not_installed")
    await session.commit()
    return {"removed": theme_id}
