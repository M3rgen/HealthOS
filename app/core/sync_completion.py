"""Value-free sync summaries passed to the host's transactional outbox."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from app.core.plugin_types import ReadWindow, SyncEvent
from app.core.timeutil import as_utc

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

type RecordCompletion = Callable[["AsyncSession", SyncEvent], Awaitable[str]]


def completion(
    source: str,
    start: datetime,
    end: datetime,
    counts: dict[str, int],
    *,
    event_id: UUID | None = None,
) -> SyncEvent:
    return SyncEvent(
        str(event_id or uuid4()), source, ReadWindow(as_utc(start), as_utc(end)), counts
    )
