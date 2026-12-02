"""Bounded request parsing and HTTP responses for the person's own profile answers."""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import bounded_body, require_job_request
from app.db.session import get_session
from app.schemas.profile import Profile
from app.services.operations import profile
from app.services.operations.profile import ProfileBody

router = APIRouter(prefix="/api/profile", tags=["profile"])

# The payload is one short value; anything near this size is not a real request.
MAX_BODY_BYTES = 1024


@router.get("", response_model=Profile)
async def get_profile(session: AsyncSession = Depends(get_session)) -> Profile:
    """The stored answers; `sex` is null until it is answered."""
    return await profile.get_profile(session)


@router.put(
    "",
    dependencies=[Depends(require_job_request)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ProfileBody.model_json_schema()}},
        }
    },
    response_model=Profile,
)
async def put_profile(request: Request, session: AsyncSession = Depends(get_session)) -> Profile:
    """Replace the answers (last write wins); `sex` null clears it."""
    raw = await bounded_body(request, MAX_BODY_BYTES, "Profile payload is too large")
    try:
        body = ProfileBody.model_validate_json(raw)
    except ValidationError as error:
        raise HTTPException(
            422, jsonable_encoder(error.errors(include_url=False, include_context=False))
        ) from error
    result = await profile.put_profile(session, body)
    await session.commit()
    return result
