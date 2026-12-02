"""The person's own profile answers, shared by every device; for now only their sex.

It is something the person states about themselves, not a display preference, so it has its
own row (`user_profile`) instead of a key in `display_preferences`. Nothing here guesses: until
it is answered the value stays None, and the interface shows it as not set.

A deployment can answer it once without the interface (HEALTHOS_PROFILE_SEX, applied at
start-up). That seed writes only while the table has no row at all, so a choice made in the
interface, clearing it included, is never replaced by it.
"""

import logging
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import event
from app.core.timeutil import as_utc
from app.db.dialect import dialect_insert
from app.models.profile import UserProfile
from app.schemas.profile import Profile, Sex

logger = logging.getLogger(__name__)
SINGLETON_ID = 1


class ProfileBody(BaseModel):
    """The whole profile; `sex` must be present, null clears it."""

    model_config = ConfigDict(extra="forbid", strict=True)

    sex: Sex | None


def _response(row: UserProfile | None) -> Profile:
    if row is None:
        return {"sex": None, "updated_at": None}
    # The check constraint keeps other values out; anything else still reads as not set.
    sex: Sex | None = "male" if row.sex == "male" else "female" if row.sex == "female" else None
    return {"sex": sex, "updated_at": as_utc(row.updated_at)}


async def get_profile(session: AsyncSession) -> Profile:
    return _response(await session.get(UserProfile, SINGLETON_ID))


async def put_profile(session: AsyncSession, body: ProfileBody) -> Profile:
    """Replace the profile (last write wins) without ending the caller's transaction."""
    now = datetime.now(UTC)
    values = {"sex": body.sex, "updated_at": now}
    statement = dialect_insert(session, UserProfile).values(id=SINGLETON_ID, **values)
    statement = statement.on_conflict_do_update(index_elements=[UserProfile.id], set_=values)
    result = await session.scalars(
        statement.returning(UserProfile), execution_options={"populate_existing": True}
    )
    result.all()  # Refresh a row already loaded by this session too.
    return {"sex": body.sex, "updated_at": now}


async def seed_sex(session: AsyncSession, sex: Sex) -> bool:
    """Store `sex` only if the profile was never answered; True when it was written."""
    statement = (
        dialect_insert(session, UserProfile)
        .values(id=SINGLETON_ID, sex=sex)
        .on_conflict_do_nothing(index_elements=[UserProfile.id])
        .returning(UserProfile.id)
    )
    return (await session.execute(statement)).first() is not None


async def seed_from_deployment(sessions: async_sessionmaker, sex: Sex | None) -> None:
    """Apply HEALTHOS_PROFILE_SEX at start-up; unset does nothing. The value is never logged."""
    if sex is None:
        return
    async with sessions.begin() as session:
        written = await seed_sex(session, sex)
    event(logger, "PROFILE_SEX_SEEDED" if written else "PROFILE_SEX_SEED_SKIPPED")
