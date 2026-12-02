"""Reserve shared queue rows and storage before accepting durable plugin work."""

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.dialect import database
from app.models.plugins import PluginRuntimeCapacity

# Conservative storage reservation for one bounded receipt and its indexes.
RECEIPT_BYTES = 4096


@dataclass(frozen=True)
class IntakeLimits:
    rows: int = 100_000
    bytes: int = 512 * 1024 * 1024
    subscribers: int = 128
    available_bytes: Callable[[], int] | None = None

    def __post_init__(self) -> None:
        if min(self.rows, self.bytes, self.subscribers) < 1:
            raise ValueError("invalid_intake_limits")


DEFAULT_INTAKE = IntakeLimits()


async def locked_capacity(session: AsyncSession) -> PluginRuntimeCapacity:
    # Existing receipts are reserved by the migration. Clean databases initialize on first use.
    query = select(PluginRuntimeCapacity).where(PluginRuntimeCapacity.id == 1).with_for_update()
    row = await session.scalar(query)
    if row is None:
        await session.execute(
            database(session)
            .insert(PluginRuntimeCapacity)
            .values(id=1, used_rows=0, used_bytes=0, status="ready")
            .on_conflict_do_nothing(index_elements=["id"])
        )
        row = (await session.scalars(query)).one()
    return row


def reserve(row: PluginRuntimeCapacity, limits: IntakeLimits, rows: int, size: int = 0) -> bool:
    size += RECEIPT_BYTES * rows
    if (
        row.used_rows + rows > limits.rows
        or row.used_bytes + size > limits.bytes
        or (limits.available_bytes is not None and limits.available_bytes() < size)
    ):
        row.status = "capacity"
        return False
    row.used_rows += rows
    row.used_bytes += size
    row.status = (
        "capacity" if row.used_rows >= limits.rows or row.used_bytes >= limits.bytes else "ready"
    )
    return True


async def reserve_receipt(session: AsyncSession) -> bool:
    """Reserve one new durable plugin receipt in its admission transaction."""
    return reserve(await locked_capacity(session), DEFAULT_INTAKE, 1)
