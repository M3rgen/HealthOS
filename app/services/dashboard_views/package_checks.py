"""Offline civil-day checks with the dashboard's own values and evidence."""

import json
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Select, and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.config import Settings
from app.core.provider_scope import VERSION, dashboard_part, provider_scope
from app.core.providers import APPLE, DEMO, GARMIN
from app.core.timeutil import as_utc
from app.models.health import (
    HeartRateVariability,
    OxygenSaturation,
    RestingHeartRate,
    SleepSession,
    Steps,
)
from app.models.identity_queries import plan_each_query
from app.models.state import RawHealthData
from app.services.identities import Policy
from app.services.interpretation import Metric, google_summary_key
from app.services.providers import ARCHIVES, ARCHIVES_WITH_APPLE, active_archives
from app.services.readers import (
    DAILY_METRICS,
    ArchiveTrace,
    CalendarRead,
    DashboardSources,
    DashboardWindow,
    DateWindowError,
    daily_window,
)

from .active_readers import CORE, ArchiveSelection
from .dashboard_daily import CollectedDays, DayDecision, ReadOrigin, day_status
from .selected_read import SelectedReadRequest, collect_selected_days, selection_key

_SCOPE = "daily"
_WINDOW_DAYS = 31
_GOOGLE_SUMMARIES = (
    "daily-resting-heart-rate",
    "daily-heart-rate-variability",
    "daily-oxygen-saturation",
)
_DAY_KEYS = (
    (Steps, "steps"),
    (RestingHeartRate, "resting-heart-rate"),
    (HeartRateVariability, "hrv"),
    (OxygenSaturation, "spo2"),
)
_METRICS = cast("tuple[Metric, ...]", DAILY_METRICS)
_UNSUPPORTED = "Unsupported daily comparison context / Desteklenmeyen günlük karşılaştırma bağlamı"


def _canonical(value: object) -> str:
    def plain(item: object) -> object:
        if isinstance(item, Mapping):
            return dict(item)
        raise ValueError(_UNSUPPORTED)

    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=plain)


def _instant(value: object) -> datetime:
    try:
        instant = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        instant = None
    if instant is None or instant.utcoffset() is None:
        raise ValueError(_UNSUPPORTED)
    return instant


def _zone(value: object) -> ZoneInfo:
    if not isinstance(value, str):
        raise ValueError(_UNSUPPORTED)
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(_UNSUPPORTED) from None


def _selection(readers: object) -> ArchiveSelection:
    # The exporter reads either supported archive tuple; the daily readers identify it.
    for archives in (ARCHIVES, ARCHIVES_WITH_APPLE):
        names = [archive.name for archive in archives if archive.daily is not None]
        if isinstance(readers, list | tuple) and list(readers) == names:
            return ArchiveSelection(archives, CORE)
    raise ValueError(_UNSUPPORTED)


def _policy(precedence: Mapping[str, object]) -> Policy:
    if set(precedence) != {"activity", "health"}:
        raise ValueError(_UNSUPPORTED)
    orders = []
    for category in ("activity", "health"):
        codes = precedence[category]
        if not isinstance(codes, list | tuple) or not all(isinstance(code, str) for code in codes):
            raise ValueError(_UNSUPPORTED)
        # Exactly what the settings validator yields, split back into its codes.
        listed = tuple(cast("Sequence[str]", codes))
        try:
            normalized = tuple(Settings.normalize_precedence(",".join(listed)).split(","))
        except ValueError:
            normalized = None
        if normalized != listed:
            raise ValueError(_UNSUPPORTED)
        orders.append(listed)
    return Policy(*orders)


@dataclass(frozen=True)
class PackageDayContext:
    as_of: datetime
    zone: ZoneInfo
    selection: ArchiveSelection
    policy: Policy
    include_source_deleted: bool = False

    @classmethod
    def from_settings(
        cls, settings: Settings, as_of: datetime, *, timezone: str = "UTC"
    ) -> "PackageDayContext":
        return cls(
            as_of,
            ZoneInfo(timezone),
            ArchiveSelection(active_archives(settings), CORE),
            Policy.from_settings(settings),
        )

    @property
    def scope(self) -> dict[str, object]:
        # This exclusion describes package execution, independent of the live registry.
        part = dashboard_part(
            "dashboard_day_values",
            ((archive.name, archive.daily is not None) for archive in self.selection.archives),
            plugin_reader=False,
        )
        scope = provider_scope(part).model_dump(mode="json")
        for exclusion in scope["parts"][0]["excluded"]:
            if exclusion["provider"] == "plugin":
                exclusion["reason"] = "unavailable_offline"
        return scope

    @classmethod
    def from_package(
        cls,
        read_context: Mapping[str, object],
        provider_scope: Mapping[str, object],
        precedence: Mapping[str, object],
    ) -> "PackageDayContext":
        """Rebuild the context of a complete exported daily check, or raise ValueError.

        Only a context this revision writes is reproducible: its readers, methods, scope,
        precedence, time zone and complete core coverage, with the original as-of spelling.
        """
        context = cls(
            _instant(read_context.get("as_of")),
            _zone(read_context.get("timezone")),
            _selection(read_context.get("reader_ids")),
            _policy(precedence),
            read_context.get("include_source_deleted") is True,
        )
        written = context.manifest([])
        written.update(as_of=read_context["as_of"], core_daily_complete=True)
        if (
            _canonical(read_context) != _canonical(written)
            or _canonical(provider_scope) != _canonical(context.scope)
            or _canonical(precedence) != _canonical(context.policy.as_dict())
        ):
            raise ValueError(_UNSUPPORTED)
        return context

    def manifest(self, unavailable: list[dict[str, str]]) -> dict[str, object]:
        return {
            "timezone": self.zone.key,
            "as_of": self.as_of.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "apple_selected": "apple" in self.reader_ids,
            "include_source_deleted": self.include_source_deleted,
            "reader_ids": self.reader_ids,
            "methods": {"daily": "dashboard_selected_days/2", "status": "dashboard_day_status/1"},
            "selection_key": selection_key(self.policy, self.selection.archives),
            "scope_version": VERSION,
            "scope_id": _SCOPE,
            "plugin_daily": "unavailable_offline",
            "unrepresentable_days": unavailable,
        }

    @property
    def reader_ids(self) -> list[str]:
        return [archive.name for archive in self.selection.archives if archive.daily is not None]


@dataclass(frozen=True)
class _Range:
    first: date
    last: date

    def windows(self, *, reverse: bool = False) -> Iterator["_Range"]:
        first, last = self.first.toordinal(), self.last.toordinal()
        if reverse:
            for stop in range(last, first - 1, -_WINDOW_DAYS):
                yield _Range(
                    date.fromordinal(max(first, stop - _WINDOW_DAYS + 1)), date.fromordinal(stop)
                )
        else:
            for start in range(first, last + 1, _WINDOW_DAYS):
                yield _Range(
                    date.fromordinal(start), date.fromordinal(min(last, start + _WINDOW_DAYS - 1))
                )

    def __iter__(self) -> Iterator[date]:
        return map(date.fromordinal, range(self.first.toordinal(), self.last.toordinal() + 1))


@dataclass(frozen=True)
class _Times:
    statement: Select
    local: bool = True
    interval: bool = False
    padding: int = 0


def _google_inputs(sources: DashboardSources) -> Iterator[_Times]:
    for model, kind in ((Steps, "steps"), (SleepSession, "sleep")):
        raw = aliased(RawHealthData)
        left = raw.source_start_time if model is Steps else raw.source_end_time
        yield _Times(
            select(left.label("first"), raw.source_end_time.label("last"))
            .select_from(model)
            .join(
                raw,
                and_(raw.data_type == kind, raw.google_data_point_id == model.google_data_point_id),
            )
            .where(model.is_quarantined.is_(False), sources.normalized(model, kind)),
            interval=model is Steps,
        )


def _projection_inputs(reader_ids: list[str]) -> Iterator[_Times]:
    providers = [provider for provider in (GARMIN, DEMO, APPLE) if provider.lower() in reader_ids]
    sleep = SleepSession
    yield _Times(
        select(sleep.end_time.label("first"), sleep.end_time.label("last")).where(
            sleep.provider.in_(providers), sleep.is_quarantined.is_(False)
        )
    )
    if APPLE not in providers:
        return
    yield _Times(
        select(Steps.start_time.label("first"), Steps.end_time.label("last")).where(
            Steps.provider == APPLE,
            Steps.is_quarantined.is_(False),
            Steps.end_time >= Steps.start_time,
        ),
        interval=True,
        padding=2,  # Apple's own reader checks source-local daily buckets across this margin.
    )
    for model, _ in _DAY_KEYS[1:]:
        stamp = model.timestamp
        yield _Times(
            select(stamp.label("first"), stamp.label("last")).where(
                model.provider == APPLE, model.is_quarantined.is_(False)
            )
        )


def _supported(zone: ZoneInfo) -> _Range:
    first, last = date.min, date.max - timedelta(days=1)
    try:
        daily_window(first, 1, zone)
    except DateWindowError:
        first += timedelta(days=1)
    try:
        daily_window(last, 1, zone)
    except DateWindowError:
        last -= timedelta(days=1)
    return _Range(first, last)


def _note_unavailable(unavailable: list[dict[str, str]], days: _Range) -> None:
    entry = {
        "first": days.first.isoformat(),
        "last": days.last.isoformat(),
        "reason": "civil_day_unrepresentable",
    }
    if entry not in unavailable:
        unavailable.append(entry)


async def _time_bounds(
    session: AsyncSession,
    inputs: _Times,
    zone: ZoneInfo,
    supported: _Range,
    unavailable: list[dict[str, str]],
) -> _Range | None:
    clock = zone if inputs.local else ZoneInfo("UTC")
    start = daily_window(supported.first, 1, clock).start
    stop = daily_window(supported.last, 1, clock).stop
    span = inputs.statement.subquery().c
    first, last = span.first, span.last
    eligible = (
        and_(last >= start, first < stop) if inputs.interval else and_(first >= start, last < stop)
    )
    bounds = select(
        func.min(case((eligible, case((first < start, start), else_=first)))),
        func.max(
            case((eligible, case((last >= stop, stop - timedelta(microseconds=1)), else_=last)))
        ),
        func.max(case((first < start, 1), else_=0)),
        func.max(case((last >= stop, 1), else_=0)),
    ).where(first.is_not(None), last.is_not(None))
    low, high, outside_low, outside_high = (await session.execute(bounds)).one()
    if outside_low:
        day = (
            date.fromordinal(supported.first.toordinal() - 1)
            if supported.first > date.min
            else date.min
        )
        _note_unavailable(unavailable, _Range(day, day))
    if outside_high:
        _note_unavailable(unavailable, _Range(supported.last + timedelta(days=1), date.max))
    if low is None or high is None:
        return None
    # Local dates can go backwards at a rollback. Bound by UTC dates and
    # the maximum offset in either direction, then resolve the actual edges.
    padding = 1 + inputs.padding if inputs.local else 0
    return _Range(
        date.fromordinal(
            max(
                supported.first.toordinal(),
                as_utc(low).date().toordinal() - padding,
            )
        ),
        date.fromordinal(
            min(
                supported.last.toordinal(),
                as_utc(high).date().toordinal() + padding,
            )
        ),
    )


async def _key_bounds(
    session: AsyncSession,
    reader_ids: list[str],
    supported: _Range,
    unavailable: list[dict[str, str]],
) -> _Range | None:
    providers = [provider for provider in (GARMIN, DEMO) if provider.lower() in reader_ids]
    first = last = None
    for model, kind in _DAY_KEYS:
        key = model.source_record_id
        day_key = func.substr(key, len(kind) + 2, 10)
        values = await session.stream_scalars(
            select(day_key)
            .where(
                model.provider.in_(providers),
                model.is_quarantined.is_(False),
                key.like(kind + ":%"),
            )
            .distinct()
            .execution_options(yield_per=1000)
        )
        try:
            async for value in values:
                try:
                    day = date.fromisoformat(value)
                except ValueError:
                    continue
                if supported.first <= day <= supported.last:
                    first = day if first is None else min(first, day)
                    last = day if last is None else max(last, day)
                else:
                    _note_unavailable(unavailable, _Range(day, day))
        finally:
            await values.close()
    return _Range(first, last) if first is not None and last is not None else None


async def _google_summary_bounds(
    session: AsyncSession,
    sources: DashboardSources,
    supported: _Range,
    unavailable: list[dict[str, str]],
) -> _Range | None:
    raw = RawHealthData
    days = (
        select(google_summary_key(session, raw, _GOOGLE_SUMMARIES).label("day"))
        .where(raw.data_type.in_(_GOOGLE_SUMMARIES), sources.raw(_GOOGLE_SUMMARIES))
        .offset(0)
        .subquery()
    )
    key = days.c.day
    inside = key.between(supported.first.isoformat(), supported.last.isoformat())
    low, high, first, last = (
        await session.execute(
            select(
                func.min(key).filter(inside),
                func.max(key).filter(inside),
                func.min(key),
                func.max(key),
            )
        )
    ).one()
    if (
        first
        and last
        and (first < supported.first.isoformat() or last > supported.last.isoformat())
    ):
        outside = await session.scalars(select(key).where(~inside).distinct().order_by(key))
        for edge in outside:
            day = date.fromisoformat(edge)
            _note_unavailable(unavailable, _Range(day, day))
    return _Range(date.fromisoformat(low), date.fromisoformat(high)) if low and high else None


async def _candidate_range(
    session: AsyncSession, context: PackageDayContext, unavailable: list[dict[str, str]]
) -> _Range | None:
    supported = _supported(context.zone)
    reader_ids = context.reader_ids
    ranges = [await _key_bounds(session, reader_ids, supported, unavailable)]
    if "google" in reader_ids:
        sources = DashboardSources(context.include_source_deleted)
        ranges.append(await _google_summary_bounds(session, sources, supported, unavailable))
        for inputs in _google_inputs(sources):
            ranges.append(await _time_bounds(session, inputs, context.zone, supported, unavailable))
    for inputs in _projection_inputs(reader_ids):
        ranges.append(await _time_bounds(session, inputs, context.zone, supported, unavailable))
    found = [span for span in ranges if span is not None]
    return _Range(min(r.first for r in found), max(r.last for r in found)) if found else None


def _read_window(span: _Range, zone: ZoneInfo) -> DashboardWindow:
    window = daily_window(span.last, (span.last - span.first).days + 1, zone)
    midnight = datetime.combine(window.following, time.min)
    later = midnight.replace(tzinfo=zone, fold=1).astimezone(UTC)
    if later > window.stop and later.astimezone(zone).replace(tzinfo=None) == midnight:
        # A midnight rollback can put part of the last owned day after the
        # first following midnight. Widen only the instant range.
        return DashboardWindow(window.first, window.following, window.start, later)
    return window


async def _collect(
    session: AsyncSession, context: PackageDayContext, span: _Range, *, trace: bool
) -> CollectedDays:
    window = _read_window(span, context.zone)
    calendar = CalendarRead(
        span.last,
        context.zone,
        DashboardSources(context.include_source_deleted, project_google_summaries=True),
    )
    request = SelectedReadRequest(
        window, calendar, context.policy, context.selection, trace=trace, plugin_reads=[]
    )
    collected, _ = await collect_selected_days(session, request, daily_sleep=trace)
    return collected


async def _read_windows(
    session: AsyncSession,
    context: PackageDayContext,
    span: _Range,
    unavailable: list[dict[str, str]],
    *,
    trace: bool,
    reverse: bool = False,
) -> AsyncGenerator[tuple[_Range, CollectedDays], None]:
    try:
        result = await _collect(session, context, span, trace=trace)
    except (DateWindowError, OverflowError):
        if span.first == span.last:
            _note_unavailable(unavailable, span)
            return
        split = span.first + timedelta(days=(span.last - span.first).days // 2)
        halves = (_Range(span.first, split), _Range(split + timedelta(days=1), span.last))
        for half in reversed(halves) if reverse else halves:
            async for entry in _read_windows(
                session, context, half, unavailable, trace=trace, reverse=reverse
            ):
                yield entry
    else:
        yield span, result


async def _represented_edge(
    session: AsyncSession,
    context: PackageDayContext,
    candidates: _Range,
    unavailable: list[dict[str, str]],
    *,
    reverse: bool = False,
) -> date | None:
    for span in candidates.windows(reverse=reverse):
        async with aclosing(
            _read_windows(session, context, span, unavailable, trace=False, reverse=reverse)
        ) as windows:
            async for checked, reads in windows:
                dates = reversed(tuple(checked)) if reverse else iter(checked)
                for day in dates:
                    if any(
                        reads.resolve(day, metric).resolution.value is not None
                        for metric in _METRICS
                    ):
                        return day
    return None


def _origin(day: date, metric: Metric, source: str, origin: ReadOrigin) -> dict[str, object]:
    inputs = None
    ids: tuple[str, ...] = ()
    method = None
    if isinstance(origin, ArchiveTrace):
        if metric == "sleep_seconds":
            sleep_ids = (origin.daily_sleep_ids or {}).get((day, source), ())
            ids = tuple(identifier for identifier in sleep_ids if identifier is not None)
            method = "selected_sleep_duration/1"
        elif inputs := origin.scalars.get((day, metric, source)):
            ids = inputs.ids
            method = inputs.method_version
    return {
        "evidence_ids": sorted(set(ids)),
        "method": method,
        "definition": inputs.definition if inputs else None,
    }


def _proof(decision: DayDecision, day: date, metric: Metric) -> dict[str, object]:
    winner = decision.resolution.selected
    selected = None
    if winner is not None:
        selected = {
            "source": winner.source,
            "provider": winner.provider,
            **_origin(day, metric, winner.source, decision.evidence),
        }
        if metric == "hrv_ms":
            selected["definition"] = winner.extra.get("hrv_definition")
    alternatives = [
        {
            "source": item.source,
            "provider": item.provider,
            "value": item.value,
            **_origin(day, metric, item.source, origin),
        }
        for item, (_, origin) in zip(
            decision.resolution.alternatives, decision.alternatives, strict=True
        )
    ]
    if metric == "hrv_ms":
        for entry, item in zip(alternatives, decision.resolution.alternatives, strict=True):
            entry["definition"] = item.extra.get("hrv_definition")
    return {"selected": selected, "alternatives": alternatives}


def _day_row(day: date, context: PackageDayContext, values: CollectedDays, traced: CollectedDays):
    metrics: dict[str, object] = {}
    evidence = {}
    for metric in _METRICS:
        decision = traced.resolve(day, metric, include_alternatives=True)
        ordinary = values.resolve(day, metric).resolution
        if ordinary != decision.resolution:
            raise ValueError("Daily evidence differs from CSV / Günlük kanıt CSV ile uyuşmuyor")
        metrics[metric] = ordinary.value
        evidence[metric] = _proof(decision, day, metric)
    today = context.as_of.astimezone(context.zone).date()
    return {
        "date": day.isoformat(),
        "timezone": context.zone.key,
        **metrics,
        "status": day_status(sum(value is not None for value in metrics.values()), day == today),
        "scope": _SCOPE,
        "sources": evidence,
    }


async def iter_package_days(
    session: AsyncSession,
    context: PackageDayContext,
    *,
    unavailable: list[dict[str, str]] | None = None,
) -> AsyncGenerator[dict[str, object], None]:
    """Emit the represented span in ascending civil order, keeping gaps and evidence."""
    missing = [] if unavailable is None else unavailable
    await plan_each_query(session)
    candidates = await _candidate_range(session, context, missing)
    if candidates is None:
        return
    first = await _represented_edge(session, context, candidates, missing)
    if first is None:
        return
    last = await _represented_edge(
        session, context, _Range(first, candidates.last), missing, reverse=True
    )
    if last is None:
        raise ValueError("Daily bounds changed / Günlük sınırlar değişti")
    for span in _Range(first, last).windows():
        async with aclosing(_read_windows(session, context, span, missing, trace=True)) as windows:
            async for checked, traced in windows:
                normal = await _collect(session, context, checked, trace=False)
                for day in checked:
                    row = _day_row(day, context, normal, traced)
                    window = _read_window(_Range(day, day), context.zone)
                    if window.start >= window.stop:
                        _note_unavailable(missing, _Range(day, day))
                        row["status"] = "incomplete"
                    yield row
