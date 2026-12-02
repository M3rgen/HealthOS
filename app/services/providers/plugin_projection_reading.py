"""Windowed API-1 reads of normalized rows whose referenced raw version is still current."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import FromClause, and_, exists, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import class_mapper

from app.core.plugin_types import (
    DEFAULT_BUDGETS,
    DailyRead,
    DailyValue,
    JsonObject,
    LegacySourceBinding,
    ProjectionKind,
    ReadWindow,
)
from app.core.plugin_validation import PROJECTION_UNITS, SLEEP_NUMBERS, projection_text
from app.db.dialect import database
from app.models import health
from app.models.plugin_archive import PluginLegacyArchive
from app.models.plugin_projection import PluginProjectionOutput
from app.services.archive import LegacyArchive, PluginArchiveError, replay_query

from .plugin_projection import TARGETS

DAILY_NAMES = {
    "resting_heart_rate": "resting_bpm",
    "heart_rate_variability": "hrv_ms",
    "oxygen_saturation": "spo2",
    "sleep_sessions": "sleep_seconds",
    "exercise_sessions": "exercise_seconds",
}
INTERVAL_TOTALS = {"steps", "distance", "energy_expenditure", "exercise_sessions"}


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def normalized_values(
    kind: ProjectionKind, row: health.SourceMixin, extra: Mapping[str, Any]
) -> dict[str, Any]:
    value_column = TARGETS[kind][1]
    result = dict(extra)
    start = getattr(row, "start_time", None) or getattr(row, "timestamp", None)
    if not isinstance(start, datetime):
        raise PluginArchiveError("projection_timestamp")
    result["start_time"] = utc(start).isoformat()
    if isinstance(end := getattr(row, "end_time", None), datetime):
        result["end_time"] = utc(end).isoformat()
    if value_column:
        value = getattr(row, value_column)
        if value is not None or kind == "scalar_metrics":
            result.update(value=value, unit=PROJECTION_UNITS.get(kind))
    if isinstance(row, health.ScalarMetric):
        result.update(metric_type=row.data_type, unit=row.unit, attributes=row.attributes)
    elif isinstance(row, health.Temperature | health.RespiratoryRate | health.Vo2Max):
        result["metric_type"] = row.metric_type
    elif isinstance(row, health.HeartRateVariability):
        result["metrics"] = row.metrics
    elif kind == "sleep_sessions":
        result.update((k, getattr(row, k)) for k in SLEEP_NUMBERS)
    elif isinstance(row, health.ExerciseSession):
        for k in ("exercise_type", "duration_seconds", "calories_kcal", "distance_meters"):
            if getattr(row, k) is not None:
                result[k] = getattr(row, k)
    return {k: float(v) if isinstance(v, Decimal) else v for k, v in result.items()}


@dataclass
class DailyMeasurement:
    total: float = 0
    count: int = 0
    last: float = 0

    def add(self, value: float) -> None:
        self.total += value
        self.count += 1
        self.last = value


type DailyMeasurements = defaultdict[tuple[tuple, date, str], DailyMeasurement]


def validate_window(window: ReadWindow) -> None:
    try:
        zone = ZoneInfo(window.timezone)
        if (
            window.start.utcoffset() is None
            or window.stop.utcoffset() is None
            or utc(window.start) >= utc(window.stop)
        ):
            raise ValueError
        final_day = (utc(window.stop) - timedelta(microseconds=1)).astimezone(zone).date()
        if (final_day - window.start.astimezone(zone).date()).days >= DEFAULT_BUDGETS.metric_days:
            raise ValueError
        size = 0
        for names in (window.sources, window.metrics):
            if not isinstance(names, tuple) or len(names) > DEFAULT_BUDGETS.metric_records:
                raise ValueError
            for name in names:
                if not projection_text(name, 128):
                    raise ValueError
                size += len(name.encode("utf-8")) + 4
                if size > DEFAULT_BUDGETS.json_input_bytes:
                    raise ValueError
    except (ValueError, TypeError, AttributeError, ZoneInfoNotFoundError, OverflowError):
        raise PluginArchiveError("archive_query_window") from None


class ProjectionReader:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        binding: LegacySourceBinding,
        legacy: LegacyArchive | None,
        retained: FromClause | None,
    ):
        # P20's reviewed view maps a pre-plugin normalized row to its actual retained
        # receipt. It must expose the columns selected below including bounded extra_fields.
        if retained is not None and (legacy is None or legacy.binding != binding):
            raise PluginArchiveError("projection_binding")
        self.sessions, self.binding, self.legacy, self.retained = (
            sessions,
            binding,
            legacy,
            retained,
        )

    def evidence(self, kind: ProjectionKind):
        ledger = PluginProjectionOutput.__table__.c
        names = (
            "row_id",
            "normalized_key",
            "output_key",
            "record_id",
            "source_record_id",
            "extra_fields",
        )
        native = select(
            *(ledger[n] for n in names),
            ledger.raw_kind,
            ledger.channel,
            ledger.source_key,
            literal(False).label("retained"),
        ).where(
            ledger.kind == kind,
            ledger.plugin_id == self.binding.plugin_id,
            ledger.provider == self.binding.provider,
            ledger.source_code == self.binding.source_code,
        )
        if self.retained is None:
            return native.subquery()
        retained = self.retained.c
        mapping = PluginLegacyArchive.__table__
        old = (
            select(
                *(retained[n] for n in names),
                mapping.c.kind.label("raw_kind"),
                mapping.c.channel,
                mapping.c.source_key,
                literal(True).label("retained"),
            )
            .select_from(
                self.retained.join(
                    mapping,
                    and_(
                        mapping.c.canonical_record_id == retained.record_id,
                        mapping.c.evidence_type == "record",
                        mapping.c.plugin_id == self.binding.plugin_id,
                    ),
                )
            )
            .where(
                retained.kind == kind,
                ~exists(
                    select(1).where(
                        ledger.kind == kind, ledger.normalized_key == retained.normalized_key
                    )
                ),
            )
        )
        return union_all(native, old).subquery()

    def eligible(
        self, session: AsyncSession, kind: ProjectionKind, window: ReadWindow, *, wake_day: bool
    ):
        model = TARGETS[kind][0]
        mapper = class_mapper(model)
        table = mapper.local_table.c
        start = table["start_time" if "start_time" in table else "timestamp"]
        end = table.get("end_time")
        evidence = self.evidence(kind)
        first, stop = utc(window.start), utc(window.stop)
        overlap = start >= first if end is None else or_(start >= first, end > first)
        if wake_day:
            overlap = and_(table.end_time >= first, table.end_time < stop)
        query = (
            select(evidence, start.label("observed_at"))
            .select_from(
                evidence.join(
                    mapper.local_table,
                    and_(
                        table.id == evidence.c.row_id,
                        table.google_data_point_id == evidence.c.normalized_key,
                        table.source_record_id == evidence.c.source_record_id,
                    ),
                )
            )
            .where(
                table.provider == self.binding.provider,
                table.is_quarantined.is_(False),
                table.google_data_point_id.startswith(self.binding.key_prefix, autoescape=True),
                start < stop,
                overlap,
            )
        )
        if window.metrics and kind not in window.metrics:
            if kind == "heart_rate_variability":
                hrv = []
                if "hrv_ms" in window.metrics:
                    hrv.append(table.rmssd.is_not(None))
                if "sdnn_ms" in window.metrics:
                    hrv.append(table.metrics["sdnn_ms"].as_float().is_not(None))
                query = query.where(or_(literal(False), *hrv))
            elif DAILY_NAMES.get(kind) not in window.metrics:
                metric = (
                    table.get("data_type") if kind == "scalar_metrics" else table.get("metric_type")
                )
                query = query.where(
                    database(session).among(metric, window.metrics)
                    if metric is not None
                    else literal(False)
                )
        return query.cte()

    def statement(
        self,
        session: AsyncSession,
        kind: ProjectionKind,
        window: ReadWindow,
        limit: int,
        *,
        wake_day: bool,
    ):
        model = TARGETS[kind][0]
        mapper = class_mapper(model)
        eligible = self.eligible(session, kind, window, wake_day=wake_day)
        data = eligible.c
        keys = select(data.raw_kind, data.channel, data.source_key)
        latest = replay_query(self.binding, self.legacy, None, identities=keys)
        winners = latest.c
        return (
            select(
                model,
                data.output_key,
                data.record_id,
                data.extra_fields,
                data.channel,
                data.raw_kind,
                data.source_key,
                winners.content_hash,
            )
            .select_from(
                eligible.join(mapper.local_table, model.id == data.row_id).join(
                    latest,
                    and_(
                        winners.id == data.record_id,
                        winners.raw_kind == data.raw_kind,
                        winners.channel == data.channel,
                        winners.source_key == data.source_key,
                        or_(data.retained.is_(False), winners.legacy.is_(True)),
                    ),
                )
            )
            .order_by(data.observed_at, data.normalized_key, data.row_id)
            .limit(limit)
        )

    async def rows(
        self, kind: str, window: ReadWindow, limit: int, *, wake_day: bool = False
    ) -> AsyncIterator[dict[str, Any]]:
        if kind not in TARGETS:
            raise PluginArchiveError("archive_query_kind")
        validate_window(window)
        if window.sources and self.binding.source_code not in window.sources:
            return
        key = cast(ProjectionKind, kind)
        size = 0
        async with self.sessions() as session:
            result = await session.stream(
                self.statement(session, key, window, limit, wake_day=wake_day).execution_options(
                    yield_per=1
                )
            )
            try:
                async for (
                    model,
                    output,
                    receipt,
                    extra,
                    channel,
                    raw_kind,
                    raw_key,
                    digest,
                ) in result:
                    record = {
                        "kind": kind,
                        "key": output,
                        "id": str(model.id),
                        "normalized_key": model.google_data_point_id,
                        "record_id": receipt,
                        "source_record_id": model.source_record_id,
                        "provider": self.binding.provider,
                        "source": self.binding.source_code,
                        "channel": channel,
                        "raw_kind": raw_kind,
                        "source_key": raw_key,
                        "content_hash": digest,
                        "device": model.device,
                        "source_timezone": model.source_timezone,
                        "values": normalized_values(key, model, extra),
                    }
                    size += len(json.dumps(record, ensure_ascii=False, allow_nan=False).encode())
                    if size > DEFAULT_BUDGETS.metric_input_bytes:
                        raise PluginArchiveError("archive_query_bytes")
                    yield record
            finally:
                await result.close()

    async def query(self, kind: str, window: ReadWindow, limit: int) -> list[JsonObject]:
        if type(limit) is not int or not 1 <= limit <= DEFAULT_BUDGETS.metric_records:
            raise PluginArchiveError("archive_query_limit")
        return [row async for row in self.rows(kind, window, limit)]

    async def daily(self, kind: str, window: ReadWindow) -> list[DailyRead]:
        totals: DailyMeasurements = defaultdict(DailyMeasurement)
        count = 0
        async for row in self.rows(
            kind, window, DEFAULT_BUDGETS.metric_records + 1, wake_day=kind == "sleep_sessions"
        ):
            count += 1
            if count > DEFAULT_BUDGETS.metric_records:
                raise PluginArchiveError("archive_query_limit")
            accumulate(totals, row, window)
        groups = defaultdict(dict)
        for (source, day, metric), values in totals.items():
            if kind in INTERVAL_TOTALS or kind == "sleep_sessions":
                value = values.total
            elif kind in {"resting_heart_rate", "weight", "scalar_metrics", "vo2_max"}:
                value = values.last
            else:
                value = values.total / values.count
            groups[source].setdefault(day, {})[metric] = DailyValue(
                value, self.binding.source_code, self.binding.provider
            )
        return [DailyRead(days) for days in groups.values()]


def accumulate(totals: DailyMeasurements, row: Mapping[str, Any], window: ReadWindow) -> None:
    kind: str = row["kind"]
    values = row["values"]
    zone = ZoneInfo(window.timezone)
    start = datetime.fromisoformat(values["start_time"])
    stop = datetime.fromisoformat(values.get("end_time", values["start_time"]))
    metric: str = DAILY_NAMES.get(kind, kind)
    value = values.get("value", values.get("duration_seconds"))
    group = (row["channel"], row["device"], values.get("metric_type"), values.get("unit"))
    if kind == "heart_rate_variability" and "sdnn_ms" in values["metrics"]:
        if not window.metrics or kind in window.metrics or "sdnn_ms" in window.metrics:
            totals[group, start.astimezone(zone).date(), "sdnn_ms"].add(
                values["metrics"]["sdnn_ms"]
            )
    if value is None or (
        window.metrics
        and not {kind, metric, values.get("metric_type")}.intersection(window.metrics)
    ):
        return
    if kind == "scalar_metrics":
        metric = values["metric_type"]
    if kind == "sleep_sessions":
        # Keep the summarized night separate from its stages and retain the wake day.
        stage = values.get("stage")
        if stage in {"awake", "in_bed", "unknown"}:
            return
        group = (*group, stage)
        if utc(window.start) <= stop < utc(window.stop):
            totals[group, stop.astimezone(zone).date(), metric].add(value)
        return
    if kind not in INTERVAL_TOTALS or start == stop:
        if utc(window.start) <= start < utc(window.stop):
            totals[group, start.astimezone(zone).date(), metric].add(value)
        return
    cursor, end = max(start, utc(window.start)), min(stop, utc(window.stop))
    seconds = (stop - start).total_seconds()
    while cursor < end:
        day = cursor.astimezone(zone).date()
        following = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
        boundary = min(end, following)
        totals[group, day, metric].add(value * (boundary - cursor).total_seconds() / seconds)
        cursor = boundary
