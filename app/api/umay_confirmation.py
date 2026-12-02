"""Browser-only confirmation of an ephemeral Umay tool proposal."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import ManualWriteRoute, require_job_request
from app.core.auth import authenticated_session_digest

router = APIRouter(prefix="/api/umay", tags=["umay"], route_class=ManualWriteRoute)


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]


@router.post("/plugin-confirmations", dependencies=[Depends(require_job_request)])
async def confirm_plugin_tool(
    body: Confirmation, request: Request, response: Response
) -> dict[str, bool]:
    session = authenticated_session_digest(request.headers, request.app.state.ui_sessions)
    if not session or len(request.headers.getlist("origin")) != 1:
        raise HTTPException(403, "browser_session_required")
    if not request.app.state.runtime.umay_plugin_grants.confirm(body.operation_id, session):
        raise HTTPException(409, "confirmation_unavailable")
    response.headers["Cache-Control"] = "no-store"
    return {"confirmed": True}
