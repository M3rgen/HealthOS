"""Compose the package writer with the offline dashboard reader for a local command."""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import datetime
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.services.archive.package.encode import (
    ColumnSchema,
    EncodedRow,
    JsonText,
    compact_json,
    encode_row,
)
from app.services.archive.package.export import Checks, PreparedChecks
from app.services.archive.package.writer import Snapshot
from app.services.dashboard_views import package_checks
from app.services.interpretation import canonical_daily, derived
from app.services.providers import package_replay_inputs
from app.services.readers import (
    coverage_cells,
    coverage_maintenance,
    heart_fill,
    heart_projection,
    step_maintenance,
    step_packets,
)

# One instance: the package rebuild (package_rebuild.cache_readers) compares with it too.
CACHE_READERS = package_replay_inputs.CacheReaders(
    day_method=canonical_daily.METHOD,
    canonical_day=canonical_daily.canonical_day,
    day_error_reason=derived.BUILD_FAILED,
    heart_method=heart_projection.METHOD,
    unpack_heart=heart_projection.unpack,
    heart_sample=heart_fill.sample,
    step_method=step_packets.METHOD,
    step_entries=step_maintenance.replay_entries,
    step_gate=step_packets.statement,
    step_unpacked=step_packets.unpacked_reaching,
    coverage_gate=coverage_cells.statement,
    coverage_contents=coverage_maintenance.cells,
)

_DAILY_FIELDS = (
    ColumnSchema("date", "text", False),
    ColumnSchema("timezone", "text", False),
    ColumnSchema("steps", "json", True),
    ColumnSchema("sleep_seconds", "json", True),
    ColumnSchema("resting_bpm", "json", True),
    ColumnSchema("hrv_ms", "json", True),
    ColumnSchema("spo2", "json", True),
    ColumnSchema("status", "text", False),
    ColumnSchema("scope", "text", False),
    ColumnSchema("sources", "json", False),
)


async def _rows(
    session: AsyncSession,
    context: package_checks.PackageDayContext,
    unavailable: list[dict[str, str]],
    metadata: dict[str, object],
) -> AsyncGenerator[EncodedRow, None]:
    async with aclosing(
        package_checks.iter_package_days(session, context, unavailable=unavailable)
    ) as rows:
        async for row in rows:
            yield encode_row(
                _DAILY_FIELDS,
                {
                    field.name: (
                        JsonText(compact_json(row[field.name]))
                        if field.type == "json"
                        else row[field.name]
                    )
                    for field in _DAILY_FIELDS
                },
            )
    metadata["core_daily_complete"] = not unavailable


async def _prepare(
    settings: Settings, timezone: str, session: AsyncSession, snapshot: Snapshot
) -> PreparedChecks:
    context = package_checks.PackageDayContext.from_settings(
        settings, datetime.fromisoformat(snapshot["began_at"]), timezone=timezone
    )
    unavailable: list[dict[str, str]] = []
    metadata = context.manifest(unavailable)
    return PreparedChecks(
        _rows(session, context, unavailable, metadata),
        context.policy.as_dict(),
        context.scope,
        metadata,
        package_replay_inputs.replay_adapters(CACHE_READERS),
    )


def daily_checks(settings: Settings, *, timezone: str = "UTC") -> Checks:
    """Bind the settings, then bind the clock and data when the snapshot opens."""
    return partial(_prepare, settings, timezone)
