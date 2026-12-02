"""Capacity admission and status for synchronization producers."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.plugin_capacity import (
    DEFAULT_INTAKE,
    RECEIPT_BYTES,
    IntakeLimits,
    locked_capacity,
    reserve,
)
from app.models.plugins import PluginRuntimeCapacity

__all__ = (
    "DEFAULT_INTAKE",
    "RECEIPT_BYTES",
    "IntakeLimits",
    "IntakeStatus",
    "admitted_capacity",
    "intake_status",
    "locked_capacity",
    "reserve",
)


async def admitted_capacity(session: AsyncSession) -> PluginRuntimeCapacity | None:
    # Producers never initialize intake. A committed subscriber already owns a reservation.
    return await session.scalar(
        select(PluginRuntimeCapacity).filter_by(id=1).with_for_update(nowait=True)
    )


@dataclass(frozen=True)
class IntakeStatus:
    status: str
    used_rows: int
    used_bytes: int


async def intake_status(sessions: async_sessionmaker[AsyncSession]) -> IntakeStatus:
    async with sessions() as session:
        row = await session.get(PluginRuntimeCapacity, 1)
        if row is None:
            return IntakeStatus("ready", 0, 0)
        return IntakeStatus(row.status, row.used_rows, row.used_bytes)
