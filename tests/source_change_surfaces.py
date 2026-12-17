"""Read the same synthetic archive through every provider regression surface."""

import csv
import io
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text
from support.selection_oracle import KeyedOracle

from app.api.dashboard import export
from app.core.config import Settings
from app.db.dialect import database
from app.google_health.data_types import REGISTRY
from app.parsers.common import payload_hash, source_id
from app.services.dashboard_views import ReadSnapshot, active_readers
from app.services.dashboard_views.active_readers import CORE, ArchiveSelection, read_policy
from app.services.dashboard_views.dashboard import dashboard_data
from app.services.dashboard_views.dashboard_history import HistoryReading, history_data
from app.services.dashboard_views.host_health_read import HealthTrace, read_host_health
from app.services.identities.analytics_views import view_select
from app.services.providers import active_archives
from app.services.readers import DashboardQuery
from app.services.umay.codex_health import read_health


@dataclass(frozen=True)
class SurfaceContext:
    settings: Settings
    zone: str = "UTC"
    snapshot: ReadSnapshot = CORE
    cutoff: datetime = datetime(2026, 12, 1, tzinfo=UTC)


@contextmanager
def _snapshot(context: SurfaceContext):
    token = active_readers._current.set(lambda: context.snapshot)
    try:
        yield
    finally:
        active_readers._current.reset(token)


@dataclass(frozen=True)
class Metric:
    history: str | None
    table: str
    column: str
    data_type: str
    plugin: str


METRICS = {
    "steps": Metric("steps", "steps", "count", "steps", "steps"),
    "resting_bpm": Metric(
        "heart", "resting_heart_rate", "bpm", "daily-resting-heart-rate", "resting_bpm"
    ),
    "hrv_ms": Metric(
        None, "heart_rate_variability", "rmssd", "daily-heart-rate-variability", "hrv_ms"
    ),
    "spo2": Metric(None, "oxygen_saturation", "spo2", "daily-oxygen-saturation", "spo2"),
    "sleep_seconds": Metric(
        "sleep", "sleep_sessions", "duration_seconds", "sleep", "sleep_sessions"
    ),
}


def number(value) -> Decimal | None:
    return None if value is None or value == "" else Decimal(str(value))


def stream_key(source: dict) -> str:
    return "kaynak-" + payload_hash(source)


@dataclass(frozen=True)
class Cell:
    value: Decimal | None
    source: str | None


@dataclass(frozen=True)
class Stream:
    source: str
    value: Decimal | None
    state: str
    uncertainties: tuple[str, ...]
    records: tuple[str, ...]


@dataclass(frozen=True)
class Reading:
    days: tuple[date, ...]
    dashboard: dict[date, Cell]
    alternatives: dict[date, tuple[tuple[str, Decimal], ...]]
    csv: dict[date, Decimal | None]
    csv_text: dict[date, str]
    history: dict[date, Decimal | None] | None
    umay_daily: dict[date, Cell]
    plugin: dict[date, Cell] | None
    plugin_rows: tuple[dict, ...]
    plugin_provider: dict[date, str | None]
    plugin_evidence_count: dict[date, int]
    plugin_missing_reason: dict[date, str | None]
    plugin_digests: tuple[str, ...]
    plugin_digests_again: tuple[str, ...]
    # P07/P08: the host's plain digests as Umay receives them (keyed, same settings).
    umay_digests: tuple[str, ...]
    plugin_sessions: tuple[tuple[date, str, str, str], ...]
    plugin_sessions_again: tuple[tuple[date, str, str, str], ...]
    interpretation: dict[date, tuple[Stream, ...]]
    interpretation_definitions: dict[date, tuple[str, ...]]
    derived_selected: dict[date, dict]
    daily_selected: dict[date, dict]
    derived_streams: dict[date, tuple[tuple[str, Decimal | None], ...]]
    derived_sleep: dict[date, dict]
    dashboard_sources: dict[date, dict]
    missing: dict[date, bool]
    selected_missing: dict[date, bool]
    analytics: tuple[tuple[str, str, Decimal | None], ...]
    inventory: dict[tuple[str, str], int]
    records: tuple[str, ...]
    record_witnesses: tuple[str, ...]


async def plugin_read(sessions, metric, first, last, context: SurfaceContext) -> dict:
    request = {
        "metric": metric,
        "window": {
            "first": first.isoformat(),
            "until": (last + timedelta(days=1)).isoformat(),
            "timezone": context.zone,
        },
        "cutoff_at": context.cutoff.isoformat(),
    }
    async with sessions.begin() as session, database(session).readonly(session):
        return await read_host_health(
            session,
            request,
            selection=ArchiveSelection(active_archives(context.settings), context.snapshot),
            policy=read_policy(context.settings),
            trace=HealthTrace(),
        )


def _umay_window(first, last, context: SurfaceContext) -> dict:
    return {"start_date": first.isoformat(), "end_date": last.isoformat(), "timezone": context.zone}


async def archive_listing(sessions, request, field, context: SurfaceContext) -> list[dict]:
    rows = []
    position = {}
    while True:
        reply = await read_health(
            sessions,
            {"archive_protocol": "bounded/1", **request, **position},
            settings=context.settings,
        )
        rows.extend(reply[field])
        if reply["next_cursor"] is None:
            return rows
        position = {"cursor": reply["next_cursor"]}


async def record_entries(sessions, data_type, first, last, context: SurfaceContext) -> list[dict]:
    return await archive_listing(
        sessions,
        {"action": "records", "data_type": data_type, **_umay_window(first, last, context)},
        "records",
        context,
    )


def record_names(rows) -> tuple[str, ...]:
    names = []
    for row in rows:
        payload = row["payload"]
        if row["provider"] in ("google", "fit") and "name" in payload:
            names.append(payload["name"])
        elif row["provider"] == "google" and row["data_type"] in REGISTRY:
            names.append(source_id(REGISTRY[row["data_type"]], payload))
        else:
            names.append(row["evidence_id"])
    return tuple(names)


async def records_on(sessions, data_type, first, last, context: SurfaceContext) -> tuple[str, ...]:
    return record_names(await record_entries(sessions, data_type, first, last, context))


def _day_cells(rows, metric) -> dict[date, Cell]:
    return {
        date.fromisoformat(str(row["date"])): Cell(
            number(row[metric]), row["sources"][metric]["source"]
        )
        for row in rows
    }


def _plugin_by_day(rows):
    by_day = {}
    for row in rows:
        day = date.fromisoformat(row["date"])
        assert day not in by_day, ("multiple plugin rows for day", day)
        by_day[day] = row
    return by_day


def _plugin_providers(rows, sleep):
    providers = {}
    for row in rows:
        day = date.fromisoformat(row["wake_date" if sleep else "date"])
        provider = (row["selected"] or {}).get("provider")
        assert providers.setdefault(day, provider) == provider
    return providers


def _sleep_sessions(rows):
    return tuple(
        (date.fromisoformat(row["wake_date"]), row["start"], row["end"], row["session_id"])
        for row in rows
    )


async def read_selected_sleep(sessions, first, last, context: SurfaceContext, host_rows):
    with _snapshot(context):
        reply = await read_health(
            sessions,
            {"action": "sleep", "basis": "selected", **_umay_window(first, last, context)},
            settings=context.settings,
        )
    summaries = reply["summaries"]
    keyed = KeyedOracle(context.settings)  # P07/P08: the host keeps plain session ids
    assert tuple(
        (date.fromisoformat(day["date"]), row["start"], row["end"], row["session_id"])
        for day in summaries
        for row in day.get("sessions", ())
    ) == tuple((*row[:3], keyed.session(row[3])) for row in _sleep_sessions(host_rows))
    return summaries


async def read_surfaces(sessions, metric, first, last, context: SurfaceContext) -> Reading:
    with _snapshot(context):
        return await _read_surfaces(sessions, metric, first, last, context)


async def _read_surfaces(sessions, metric, first, last, context: SurfaceContext) -> Reading:
    spec = METRICS[metric]
    count = (last - first).days + 1
    days = tuple(first + timedelta(days=offset) for offset in range(count))
    async with sessions() as session:
        dashboard = await dashboard_data(
            session, query=DashboardQuery(last, count, context.zone), settings=context.settings
        )
        response = await export(count, last, context.zone, session, context.settings)
        history = None
        if spec.history is not None:
            history = await history_data(
                session,
                spec.history,
                1,
                context.zone,
                last,
                reading=HistoryReading(settings=context.settings),
            )
        analytics = await session.execute(
            text(
                f"SELECT v.google_data_point_id, v.provider, v.{spec.column} "
                f"FROM ({view_select(spec.table)}) AS v"
            )
        )
        analytics_rows = tuple(
            sorted((key, provider, number(value)) for key, provider, value in analytics)
        )
    daily = await read_health(
        sessions,
        {"action": "daily", **_umay_window(first, last, context)},
        settings=context.settings,
    )
    inventory = await archive_listing(
        sessions, {"action": "inventory", "timezone": context.zone}, "streams", context
    )
    records = await record_entries(sessions, spec.data_type, first, last, context)
    plugin = await plugin_read(sessions, spec.plugin, first, last, context)
    repeated = await plugin_read(sessions, spec.plugin, first, last, context)

    csv_text = {
        date.fromisoformat(row["date"]): row[metric]
        for row in csv.DictReader(io.StringIO(bytes(response.body).decode("utf-8-sig")))
    }
    sleep = spec.plugin == "sleep_sessions"
    plugin_days = {} if sleep else _plugin_by_day(plugin["rows"])
    plugin_providers = _plugin_providers(plugin["rows"], sleep)
    if sleep:
        assert plugin["rows"] == repeated["rows"], "plugin sleep sessions and individual evidence"
    canonical = {date.fromisoformat(row["date"]): row["result"] for row in daily["derived"]["days"]}
    return Reading(
        days=days,
        dashboard=_day_cells(dashboard["days"], metric),
        alternatives={
            date.fromisoformat(str(row["date"])): tuple(
                (item["source"], Decimal(str(item["value"])))
                for item in row["sources"][metric]["alternatives"]
            )
            for row in dashboard["days"]
        },
        csv={day: number(value) for day, value in csv_text.items()},
        csv_text=csv_text,
        history={
            day: number(row["value"])
            for row in history["days"]
            if first <= (day := date.fromisoformat(str(row["date"]))) <= last
        }
        if history is not None
        else None,
        umay_daily=_day_cells(daily["days"], metric),
        plugin=None
        if sleep
        else {
            day: Cell(number(row["value"]), (row["selected"] or {}).get("source"))
            for day, row in plugin_days.items()
        },
        plugin_rows=tuple(plugin["rows"]),
        plugin_provider=plugin_providers,
        plugin_evidence_count={day: row["evidence"]["count"] for day, row in plugin_days.items()},
        plugin_missing_reason={day: row["missing_reason"] for day, row in plugin_days.items()},
        plugin_digests=tuple(row["evidence"]["digest"] for row in plugin["rows"]),
        plugin_digests_again=tuple(row["evidence"]["digest"] for row in repeated["rows"]),
        umay_digests=tuple(
            KeyedOracle(context.settings).digest(row["evidence"]["digest"])
            for row in plugin["rows"]
        ),
        plugin_sessions=_sleep_sessions(plugin["rows"]) if sleep else (),
        plugin_sessions_again=_sleep_sessions(repeated["rows"]) if sleep else (),
        interpretation={
            day: tuple(
                Stream(
                    row["source"],
                    number(row["value"]),
                    row["state"],
                    tuple(row["uncertainties"]),
                    tuple(item["record"] for item in row["observations"]),
                )
                for row in result["streams"]
                if row["metric"] == metric and row["provider"] == "GOOGLE"
            )
            for day, result in canonical.items()
        },
        interpretation_definitions={
            day: tuple(row["definition"] for row in result["streams"] if row["metric"] == metric)
            for day, result in canonical.items()
        },
        derived_selected={day: result["selected"][metric] for day, result in canonical.items()},
        daily_selected={
            date.fromisoformat(row["date"]): row["selection"][metric] for row in daily["days"]
        },
        derived_streams={
            day: tuple(
                (row["provider"], number(row["value"]))
                for row in result["streams"]
                if row["metric"] == metric
            )
            for day, result in canonical.items()
        },
        derived_sleep={day: result["sleep"] for day, result in canonical.items()},
        dashboard_sources={
            date.fromisoformat(str(row["date"])): row["sources"][metric]
            for row in dashboard["days"]
        },
        missing={day: metric in result["missing_metrics"] for day, result in canonical.items()},
        selected_missing={
            day: metric in result["selected_missing_metrics"] for day, result in canonical.items()
        },
        analytics=analytics_rows,
        inventory={(row["provider"], row["data_type"]): row["count"] for row in inventory},
        records=record_names(records),
        record_witnesses=tuple(row["evidence_id"] for row in records),
    )


def assert_oracle_agreement(reading: Reading, *, plugin_source: str | None = None) -> None:
    for day in reading.days:
        expected = reading.dashboard[day]
        assert reading.csv[day] == expected.value, ("CSV export", day)
        if reading.history is not None:
            assert reading.history[day] == expected.value, ("history", day)
        assert reading.umay_daily[day] == expected, ("Umay daily", day)
        if reading.plugin is not None:
            assert reading.plugin[day] == Cell(
                expected.value,
                plugin_source if expected.source is not None and plugin_source else expected.source,
            ), ("plugin health read", day)
    assert reading.plugin_digests == reading.plugin_digests_again, "plugin evidence digest"
