"""The daily tool's derived card is byte-bounded and moves detail instead of dropping it."""

import asyncio
import json
import weakref
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from functools import wraps
from types import SimpleNamespace

import pytest
from derived_records import DAY, PHONE, T0, manual, sleep, stage, steps, store
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from support.selection_oracle import KeyedOracle

from app.core.config import Settings
from app.core.providers import GARMIN
from app.db.base import Base
from app.db.dialect import PostgreSQL, database, for_dialect
from app.models.derived import DerivedDay
from app.models.state import RawHealthData
from app.services.dashboard_views import selected_build
from app.services.interpretation import canonical_daily, derived
from app.services.providers import ingestion_readers
from app.services.readers import DailyInputBudget, daily_input_row
from app.services.umay import codex_health
from app.services.umay.codex_health import DERIVED_BUDGET_BYTES, read_health
from app.services.umay.health_transfer import describe_result
from app.services.umay.selection_witness import UnsendableForm, selection_witness


def size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


def daily(first, last=DAY):
    return {"action": "daily", "start_date": str(first), "end_date": str(last), "timezone": "UTC"}


async def five_minute_steps(sessions, days):
    for offset in range(days):
        start = T0 - timedelta(days=offset)
        await store(
            sessions,
            "steps",
            *(
                steps(
                    f"d{offset}m{i}",
                    10 + i,
                    start + timedelta(minutes=5 * i),
                    start + timedelta(minutes=5 * i + 5),
                    PHONE,
                )
                for i in range(288)
            ),
        )


async def test_detail_is_full_when_it_fits_and_a_summary_when_it_does_not(sessions, monkeypatch):
    await store(sessions, "steps", steps())
    await store(sessions, "sleep", sleep(stages=[stage("LIGHT", 1, 3)]))
    await manual(sessions, 70)
    sparse = (await read_health(sessions, daily(DAY)))["derived"]
    assert sparse["detail"] == "full" and size(sparse) <= DERIVED_BUDGET_BYTES
    full = {row["metric"]: row for row in sparse["days"][0]["result"]["streams"]}
    assert full["steps"]["observations"] and full["steps"]["source_metadata"]
    assert full["sleep_seconds"]["sleep"]["timeline"] is not None
    # Five-minute step intervals: a single day's observations alone exceed 64 KiB.
    await five_minute_steps(sessions, 3)
    one = await read_health(sessions, daily(DAY))
    assert one["derived"]["detail"] == "summary" and size(one["derived"]) <= DERIVED_BUDGET_BYTES
    assert one["derived"]["suggested_range"] is None  # one day: detail is in records/sleep
    wide = await read_health(sessions, daily(DAY - timedelta(days=2)))
    card = wide["derived"]
    assert card["detail"] == "summary" and size(card) <= DERIVED_BUDGET_BYTES
    assert card["reason_codes"] == ["derived_detail_budget_exceeded"]
    assert card["size_bytes"] > DERIVED_BUDGET_BYTES and card["budget_bytes"] == 64 * 1024
    assert [item["state"] for item in card["days"]] == ["current"] * 3
    last = card["days"][-1]["result"]
    summary = {(row["metric"], row["observation_count"]): row for row in last["streams"]}
    dense = summary["steps", 288]
    assert dense["value"] == sum(10 + i for i in range(288)) and dense["state"] == "estimated"
    assert dense["uncertainties"] == ["uniform_interval_allocation"]
    summary = {row["metric"]: row for row in last["streams"] if row is not dense}
    assert "observations" not in dense and "source_metadata" not in dense
    assert "timeline" not in summary["sleep_seconds"]["sleep"]
    assert summary["sleep_seconds"]["sleep"]["estimated_asleep_seconds"] is not None
    for key in ("value", "state", "uncertainties", "source", "definition"):
        assert summary["sleep_seconds"][key] == full["sleep_seconds"][key]
    assert last["manual_profile"][0]["value"] == 70
    assert last["manual_profile"][0]["measured_at"] == T0.isoformat()
    # Detail moved, not removed: every source record is still readable through records.
    pages, offset = [], 0
    while offset is not None:
        page = await read_health(
            sessions,
            daily(DAY)
            | {"action": "records", "data_type": "steps", "offset": offset, "limit": 200},
        )
        pages += page["records"]
        offset = page["next_offset"]
    assert sum(row["start"].startswith(str(DAY)) for row in pages) == 288 + 1
    receipt = describe_result(daily(DAY - timedelta(days=2)), wide, True)
    assert receipt["counts"]["derived_observations"] == 0
    assert receipt["counts"]["derived_summaries"] == 6 + 4  # streams/profile plus chosen cells
    assert receipt["profile_dates"] == {"first": str(DAY), "last": str(DAY)}
    assert "derived.days[].result.streams[].observation_count" in receipt["fields"]
    assert {"derived.detail", "derived.budget_bytes", "derived.size_bytes"} <= set(
        receipt["fields"]
    )
    # Only sleep-stage labels stay hidden as dynamic map keys.
    assert all(field.endswith("_seconds.*") for field in receipt["fields"] if "*" in field)


async def test_a_full_year_is_bounded_and_its_suggested_range_fits(sessions, monkeypatch):
    first = DAY - timedelta(days=365)
    for offset in range(366):
        start = T0 - timedelta(days=offset)
        await store(
            sessions,
            "steps",
            steps(f"band{offset}", 100, start),
            steps(f"phone{offset}", 300, start, source=PHONE),
        )
    # Bound builds and SQL work independently of machine speed; timeout only guards hangs.
    built_days = statements = 0
    original_build_day = derived.build_day

    async def counted_build_day(*args, **kwargs):
        nonlocal built_days
        built_days += 1
        return await original_build_day(*args, **kwargs)

    def trace(conn, cursor, statement, parameters, context, executemany):
        nonlocal statements
        statements += 1

    engine = sessions.kw["bind"].sync_engine
    with monkeypatch.context() as patch:
        patch.setattr(derived, "build_day", counted_build_day)
        event.listen(engine, "before_cursor_execute", trace)
        try:
            result = await read_health(sessions, daily(first))
        finally:
            event.remove(engine, "before_cursor_execute", trace)
    assert built_days == 366  # one build per cold day; the primary, backend-independent oracle
    card = result["derived"]
    assert card["detail"] == "omitted" and card["days"] == []
    assert card["reason_codes"] == ["derived_budget_exceeded"]
    assert size(card) <= DERIVED_BUDGET_BYTES and card["size_bytes"] > DERIVED_BUDGET_BYTES
    assert len(result["days"]) == 366  # legacy scalars still span the whole year
    narrower = await read_health(
        sessions, daily(card["suggested_range"]["start_date"], card["suggested_range"]["end_date"])
    )
    assert narrower["derived"]["detail"] in {"full", "summary"}
    assert size(narrower["derived"]) <= DERIVED_BUDGET_BYTES
    assert describe_result(daily(first), result, True)["counts"]["derived_summaries"] == 0
    assert all("selection" not in row for row in result["days"])
    from app.services.umay.codex_bridge_filter import MAX_CLIENT_FRAME_BYTES

    frame = {
        "id": 7,
        "result": {
            "success": True,
            "contentItems": [
                {"type": "inputText", "text": json.dumps(result, ensure_ascii=False)},
            ],
        },
    }
    assert size(frame) <= MAX_CLIENT_FRAME_BYTES
    # SQLite at 9999175: 4047 statements (~11/day); allow at most 1.5 times that baseline.
    assert statements <= 6070


def test_tool_description_states_the_only_write():
    description = codex_health.HEALTH_TOOL["description"]
    assert "No SQL or writes allowed. Reads refresh only a disposable derived cache" in description
    assert "raw and manual data are never written" in description
    assert (
        "input_bytes is the day's input size rounded up to a multiple of 65,536 bytes."
        in description
    )
    assert "Sleep choice keys are installation-keyed labels for comparison." in description
    assert "This tool cannot change the main sleep." in description
    assert (
        "input_bytes, günlük girdi boyutunu 65.536 baytın katına yukarı yuvarlayarak gösterir."
        in description
    )
    assert (
        "Uyku seçim anahtarları, karşılaştırma için kuruluma özgü bir anahtarla üretilen "
        "etiketlerdir." in description
    )
    assert "Bu araç ana uykuyu değiştiremez." in description


async def test_daily_selection_shares_one_budget_and_receipt(sessions):
    from app.services.umay.codex_bridge_filter import MAX_CLIENT_FRAME_BYTES, ChatSession
    from app.services.umay.codex_chat_thread import chat_thread_params

    await five_minute_steps(sessions, 1)
    arguments = daily(DAY)
    reply = await read_health(sessions, arguments)
    [row] = reply["days"]
    card = reply["derived"]
    assert card["detail"] == "summary"
    assert size({"derived": card}) + size({"selection": row["selection"]}) <= DERIVED_BUDGET_BYTES
    selected = row["selection"]["steps"]
    cached = card["days"][0]["result"]["selected"]["steps"]
    assert selected["value"] == row["steps"] == cached["value"]
    assert selected["evidence"] == cached["evidence"] and selected["evidence"]["count"] == 288
    assert set(selected["evidence"]) == {"digest", "count"}
    text = json.dumps(reply, ensure_ascii=False)
    frame = {
        "id": 7,
        "result": {"success": True, "contentItems": [{"type": "inputText", "text": text}]},
    }
    assert size(frame) <= MAX_CLIENT_FRAME_BYTES
    bridge = ChatSession(chat_thread_params())
    bridge.from_server(json.dumps({"id": 7, "method": "item/tool/call"}))
    forwarded = bridge.from_client(json.dumps(frame, ensure_ascii=False))
    assert len(forwarded.encode()) <= MAX_CLIENT_FRAME_BYTES
    transmitted = json.loads(forwarded)["result"]["contentItems"][0]["text"]
    assert json.loads(transmitted) == reply
    receipt = describe_result(arguments, json.loads(transmitted), True)
    assert "days[].selection.steps.evidence.digest" in receipt["fields"]
    assert "derived.days[].result.selected.steps.evidence.count" in receipt["fields"]
    assert selected["evidence"]["digest"] not in json.dumps(receipt)
    assert receipt["counts"]["daily_summaries"] == 1
    assert receipt["counts"]["derived_summaries"] == 2
    assert receipt["counts"]["derived_observations"] == 0


async def test_plugin_winner_does_not_inherit_core_evidence(sessions, monkeypatch, time_machine):
    from test_provider_scope import DAY as plugin_day
    from test_provider_scope import NOW, SAMPLE, enable_plugin

    from app.core.config import Settings

    # A real core value remains available in the cache while the live reader wins.
    time_machine.move_to(NOW, tick=False)
    enable_plugin(monkeypatch)
    await store(sessions, "steps", steps(count=913, start=SAMPLE))
    settings = Settings(_env_file=None, source_precedence_health="EXAMPLE_SENSOR,FITBIT")
    arguments = daily(plugin_day, plugin_day) | {"timezone": "Etc/GMT-1"}
    result = await read_health(sessions, arguments, settings=settings)
    [row] = result["days"]
    assert row["steps"] == 913
    assert row["sources"]["steps"]["source"] == "EXAMPLE_SENSOR"
    live = row["selection"]["steps"]
    assert live["missing_reason"] == "plugin_reader_not_cached" and live["evidence"] is None
    cached = result["derived"]["days"][0]["result"]["selected"]["steps"]
    assert cached["value"] == 913 and cached["selected"]["provider"] == "GOOGLE"
    assert cached["evidence"]["count"] == 1 and live["selected"] != cached["selected"]


@pytest.mark.parametrize("provider", ["APPLE", "DEMO", "GARMIN", "GOOGLE"])
@pytest.mark.parametrize("metric", codex_health._DAILY_METRICS)
@pytest.mark.parametrize("plugin_next", [True, False])
def test_refused_provider_selection_equals_ordinary_precedence(provider, metric, plugin_next):
    from dataclasses import asdict

    from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
    from app.services.dashboard_views.dashboard import _winner
    from app.services.dashboard_views.dashboard_daily import CollectedDays
    from app.services.identities import Policy
    from app.services.readers import BoundReader
    from app.services.readers import DailyRead as CoreRead
    from app.services.readers import DailyValue as CoreValue
    from app.services.readers.health_evidence import VerifiedDailyReader

    binding = LegacySourceBinding("example.synthetic", "SYNTH", "synthetic:", "FIXTURE")
    reader = BoundReader(
        binding,
        object(),
        ArchiveReaders("synthetic"),
        verified_daily=VerifiedDailyReader(binding, "synthetic", "ae" * 32),
    )
    first = (CoreRead({DAY: {metric: CoreValue(61, "GARMIN", provider)}}), None)
    remaining = [
        (CoreRead({DAY: {metric: CoreValue(59, "HEALTH_KIT", source)}}), None)
        for source in ("GOOGLE", "APPLE")
        if source != provider
    ]
    definition = {"hrv_ms": "SDNN", "spo2": "daily_average"}.get(metric)
    plugin = (DailyRead({DAY: {metric: DailyValue(65, "FIXTURE", "SYNTH", definition)}}), reader)
    order = ("FIXTURE", "HEALTH_KIT") if plugin_next else ("HEALTH_KIT", "FIXTURE")
    policy = Policy(health=("GARMIN", *order))
    control = CollectedDays(policy, [*remaining, plugin]).resolve(DAY, metric)
    core = CollectedDays(policy, remaining).resolve(DAY, metric)
    refused = CollectedDays(policy, [first, *remaining, plugin]).resolve(
        DAY, metric, include_alternatives=True
    )
    core_winner = _winner(core, metric=metric)
    cached = {
        metric: {
            "selected": asdict(core_winner.selected),
            "value": core_winner.value,
            "metric": metric,
            "rival_records": 0,
        }
    }
    empty = _winner(CollectedDays(policy, []).resolve(DAY, metric))
    winners = dict.fromkeys(((DAY, name) for name in codex_health._DAILY_METRICS), empty)
    winners[DAY, metric] = _winner(refused, metric=metric)
    row = {"date": str(DAY), "hrv_definition": None} | dict.fromkeys(codex_health._DAILY_METRICS)
    row[metric] = 61
    selected = codex_health._selection_cells(
        row,
        cached,
        winners,
        "synthetic",
        "derived_build_failed",
        refused={f"{provider.lower()}.{metric}"},
    )[metric]

    ordinary = _winner(control, metric=metric)
    assert selected["selected"] == asdict(ordinary.selected)
    assert selected["value"] == ordinary.value
    if plugin_next:
        assert selected["definition"] == ordinary.definition
        assert selected["method_version"] == ordinary.method_version
        assert selected["evidence"] is None


async def test_daily_resting_refusal_selects_verified_plugin_before_core_tie(
    sessions, monkeypatch, time_machine
):
    from apple_norm_records import quantity
    from derived_records import summary
    from garmin_records import daily_summary, store_page
    from test_apple_readers import ingest
    from test_host_health_read import DAY as sample_day
    from test_host_health_read import NOW, at, settings

    from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
    from app.models.health import RestingHeartRate
    from app.services.dashboard_views import active_readers
    from app.services.readers import BoundReader, PluginReaders
    from app.services.readers.health_evidence import VerifiedDailyReader

    time_machine.move_to(NOW, tick=False)
    configured = settings().model_copy(
        update={"source_precedence_health": "GARMIN,FIXTURE,HEALTH_KIT"}
    )
    args = daily(sample_day, sample_day)
    kind = "daily-resting-heart-rate"
    await store(sessions, kind, summary(kind, "relay", sample_day, source=PHONE, beatsPerMinute=59))
    await ingest(sessions, quantity("RestingHeartRate", 59, "count/min", at(8)))

    async def callback(_call, _window):
        return [DailyRead({sample_day: {"resting_bpm": DailyValue(65, "FIXTURE", "SYNTH")}})]

    binding = LegacySourceBinding("example.synthetic", "SYNTH", "synthetic:", "FIXTURE")
    reader = BoundReader(
        binding,
        object(),
        ArchiveReaders("synthetic", daily=callback),
        verified_daily=VerifiedDailyReader(binding, "synthetic", "ae" * 32),
    )
    snapshot = active_readers.ReadSnapshot(PluginReaders((reader,)), frozenset(), object())
    with monkeypatch.context() as patch:
        patch.setattr(active_readers, "current_readers", lambda: snapshot)
        control = await read_health(sessions, args, settings=configured)
        async with sessions.begin() as writer:
            writer.add(
                RestingHeartRate(
                    provider=GARMIN,
                    google_data_point_id="synthetic-garmin-resting",
                    source_record_id=f"resting-heart-rate:{sample_day}",
                    timestamp=at(9),
                    bpm=61,
                )
            )
        payload = daily_summary(sample_day) | {"synthetic_padding": "x" * (16 * 1024 * 1024)}
        await store_page(sessions, "daily-summaries", [payload], at(10))
        refused = await read_health(sessions, args, settings=configured)
    [item] = refused["derived"]["days"]
    assert item["state"] == "current"
    assert dict(item["result"]["scope"]["skipped"])["garmin.resting_bpm"] == "input_budget_exceeded"
    [day] = refused["days"]
    assert day["resting_bpm"] == 61
    chosen = day["selection"]["resting_bpm"]
    assert chosen == control["days"][0]["selection"]["resting_bpm"]
    assert (chosen["value"], chosen["method_version"], chosen["evidence"]) == (
        65,
        "plugin/daily/1",
        None,
    )
    without_plugin = await read_health(sessions, args, settings=configured)
    chosen = without_plugin["days"][0]["selection"]["resting_bpm"]
    assert (chosen["value"], chosen["selected"]["provider"], chosen["evidence"]["count"]) == (
        59,
        "GOOGLE",
        1,
    )


@pytest.mark.parametrize(
    ("metric", "reported", "expected"),
    [
        ("hrv_ms", "SDNN", "SDNN"),
        ("hrv_ms", "RMSSD", "RMSSD"),
        ("hrv_ms", None, None),
        ("resting_bpm", None, "resting_heart_rate"),
        ("steps", None, "daily_step_total"),
        ("spo2", "daily_average", "daily_average"),
    ],
)
async def test_plugin_selection_retains_host_definition_and_method(
    sessions, monkeypatch, time_machine, metric, reported, expected
):
    from test_host_health_read import DAY as sample_day
    from test_host_health_read import NOW, host_read, settings

    from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
    from app.services.dashboard_views import active_readers
    from app.services.readers import BoundReader, PluginReaders
    from app.services.readers.health_evidence import VerifiedDailyReader

    async def callback(_call, _window):
        return [
            DailyRead(
                {sample_day: {metric: DailyValue(41, "FIXTURE", "SYNTH", definition=reported)}}
            )
        ]

    binding = LegacySourceBinding("example.synthetic", "SYNTH", "synthetic:", "FIXTURE")
    reader = BoundReader(
        binding,
        object(),
        ArchiveReaders("synthetic", daily=callback),
        verified_daily=VerifiedDailyReader(binding, "synthetic", "ae" * 32),
    )
    snapshot = active_readers.ReadSnapshot(PluginReaders((reader,)), frozenset(), object())
    monkeypatch.setattr(active_readers, "current_readers", lambda: snapshot)
    time_machine.move_to(NOW, tick=False)

    result = await read_health(sessions, daily(sample_day, sample_day), settings=settings(False))
    [day] = result["days"]
    selected = day["selection"][metric]
    assert selected["value"] == day[metric] == 41
    assert selected["definition"] == expected
    assert selected["evidence"] is None and selected["missing_reason"] == "plugin_reader_not_cached"
    if expected is None:
        assert selected["method_version"] is None
        with pytest.raises(ValueError, match="^reader_scope_unsupported$"):
            await host_read(sessions, metric, apple=False, snapshot=snapshot)
    else:
        host, _ = await host_read(sessions, metric, apple=False, snapshot=snapshot)
        [row] = host["rows"]
        for field in ("value", "unit", "definition", "method_version"):
            assert selected[field] == row[field]


async def test_daily_retries_snapshot_invalidated_after_build(sessions, monkeypatch):
    await store(sessions, "steps", steps(count=100))
    build = codex_health.build_range
    attempts = 0

    async def invalidated_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        await build(*args, **kwargs)
        if attempts == 1:
            await store(sessions, "steps", steps(count=101))

    monkeypatch.setattr(codex_health, "build_range", invalidated_once)
    reply = await read_health(sessions, daily(DAY))
    assert attempts == 2
    [day] = reply["days"]
    [cached] = reply["derived"]["days"]
    assert cached["state"] == "current"
    assert day["steps"] == day["selection"]["steps"]["value"] == 101
    assert (
        day["selection"]["steps"]["evidence"]["digest"]
        == (cached["result"]["selected"]["steps"]["evidence"]["digest"])
    )


async def test_daily_keeps_single_day_digest_when_even_stream_summary_is_omitted(sessions):
    await store(
        sessions,
        "steps",
        *(
            steps(
                f"source-{i}",
                1,
                start=T0 + timedelta(minutes=i),
                source={"platform": "FITBIT", "device": {"displayName": f"Synthetic band {i}"}},
            )
            for i in range(320)
        ),
    )
    reply = await read_health(sessions, daily(DAY))
    card = reply["derived"]
    assert card["detail"] == "omitted" and card["suggested_range"] is None
    assert card["reason_codes"] == ["derived_budget_exceeded"]
    [day] = reply["days"]
    selected = day["selection"]["steps"]
    assert selected["value"] == day["steps"]
    assert selected["evidence"]["count"] == 320 and len(selected["evidence"]["digest"]) == 64
    assert size({"derived": card}) + size({"selection": day["selection"]}) <= DERIVED_BUDGET_BYTES


_STAGE = ContextVar("daily_statement_stage", default="unassigned")
_STAGE_LIMITS = {
    "cache": (4, 4, 4),
    "public_snapshot": (4, 4, 4),
    "live": (25, 25, 25),
    "fenced": (4, 124, 1464),
    "google_preflight": (3, 93, 1098),
    "google_traced": (3, 93, 1098),
    "google_canonical": (3, 93, 1098),
    "chunk_snapshot": (0, 8, 92),
    "chunk_revisions": (0, 2, 23),
    "chunk_direct": (0, 10, 115),
    "chunk_manual": (0, 8, 92),
    "manual_preflight": (4, 0, 0),
    "manual_profile": (4, 0, 0),
    "garmin_normalized": (5, 0, 0),
    "garmin_raw": (8, 0, 0),
    "garmin_traced": (5, 0, 0),
    "demo_normalized": (5, 0, 0),
    "demo_traced": (5, 0, 0),
    "barrier": (0, 0, 0),
}


@contextmanager
def _stage(name):
    token = _STAGE.set(name)
    try:
        yield
    finally:
        _STAGE.reset(token)


def _staged(call, stage):
    @wraps(call)
    async def wrapped(*args, **kwargs):
        label = stage(*args, **kwargs) if callable(stage) else stage
        with _stage(label):
            return await call(*args, **kwargs)

    return wrapped


def _trace_stage_calls(patch, builds, preparations):
    def build_stage(_sessions, day, *_args, **_kwargs):
        builds.append(day)
        return "fenced"

    def direct_stage(_session, _first, _last, _zone, reading, *_args, **_kwargs):
        if _STAGE.get() != "fenced":
            return _STAGE.get()
        return "garmin_traced" if reading.provider == GARMIN else "demo_traced"

    def preflight_stage(_session, _first, _last, _zone, reading, *_args, **_kwargs):
        return "garmin_normalized" if reading.provider == GARMIN else "demo_normalized"

    def budget_stage(_budget, _session, query):
        label = _STAGE.get()
        if label == "garmin_normalized" and query.selected_columns[0].value == "garmin_raw_records":
            return "garmin_raw"
        return label

    def preparation_stage(name):
        def record(*_args, **_kwargs):
            preparations.append(name)
            return name

        return record

    for module, attribute, label in (
        (codex_health, "build_range", "cache"),
        (codex_health, "transfer_window", "cache"),
        (codex_health, "dashboard_data", "live"),
        (PostgreSQL, "stream_one", "cache"),
        (derived, "build_day", build_stage),
        (derived, "_preparation_barrier", preparation_stage("barrier")),
        (derived, "_prepare_chunk", preparation_stage("chunk_revisions")),
        (selected_build, "prepare_manual_daily", "chunk_manual"),
        (selected_build, "prepare_direct_daily", "chunk_direct"),
        (canonical_daily, "_preflight_google", "google_preflight"),
        (canonical_daily, "_daily_groups", "google_canonical"),
        (canonical_daily, "_preflight_manual", "manual_preflight"),
        (canonical_daily, "_manual_profile", "manual_profile"),
        (ingestion_readers, "preflight_daily", preflight_stage),
        (ingestion_readers, "read_daily_values", direct_stage),
        (DailyInputBudget, "preflight", budget_stage),
    ):
        patch.setattr(module, attribute, _staged(getattr(module, attribute), label))

    google = ingestion_readers.GOOGLE_ARCHIVE
    traced = replace(google, traced_daily=_staged(google.traced_daily, "google_traced"))
    patch.setattr(ingestion_readers, "ARCHIVES", (traced, *ingestion_readers.ARCHIVES[1:]))

    adapter = for_dialect("sqlite")
    readonly = adapter.readonly

    @asynccontextmanager
    async def tagged_snapshot(session, **kwargs):
        owner = _STAGE.get()
        label = "chunk_snapshot" if owner == "chunk_revisions" else "public_snapshot"
        with _stage(label):
            async with readonly(session, **kwargs):
                with _stage(owner):
                    yield

    patch.setattr(adapter, "readonly", tagged_snapshot)


async def _trace_cold_daily(days):
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    counts, warm, builds, preparations = Counter(), Counter(), [], []
    current = counts

    def trace(*_args):
        current[_STAGE.get()] += 1

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        for offset in range(days):
            start = T0 - timedelta(days=offset)
            await store(
                sessions,
                "steps",
                steps(f"band{offset}", 100, start),
                steps(f"phone{offset}", 300, start, source=PHONE),
            )
        first = DAY - timedelta(days=days - 1)
        arguments = daily(first)
        settings = Settings(_env_file=None, healthos_sources="google")
        with pytest.MonkeyPatch.context() as patch:
            _trace_stage_calls(patch, builds, preparations)
            event.listen(engine.sync_engine, "before_cursor_execute", trace)
            try:
                reply = await read_health(sessions, arguments, settings=settings)
                assert builds == [first + timedelta(days=offset) for offset in range(days)]
                assert preparations == (
                    ["barrier"] + ["chunk_revisions"] * ((days + 15) // 16) if days > 1 else []
                )
                builds.clear()
                preparations.clear()
                current = warm
                assert await read_health(sessions, arguments, settings=settings) == reply
                assert builds == preparations == []
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", trace)
        async with sessions() as session:
            saved = (await session.scalars(select(DerivedDay).order_by(DerivedDay.day))).all()
            raw = RawHealthData
            sizes = await session.execute(
                daily_input_row(session, raw.__tablename__, raw.id, raw.raw_json).add_columns(
                    raw.source_start_time
                )
            )
            charged = Counter()
            for _, _, byte_count, timestamp in sizes:
                charged[timestamp.date()] += byte_count
        assert len(saved) == len(reply["days"]) == days
        for row in saved:
            assert row.build_count == 1 and row.built_revision == row.revision
            assert len(row.result["selected"]) == 5
            assert row.result["input_rows"] == 2
            assert row.result["input_bytes"] == charged[row.day] > 0
        return counts, warm
    finally:
        await engine.dispose()


@pytest.fixture(scope="module", params=[1, 31, 366], ids=["1d", "31d", "366d"])
def daily_statement_trace(request):
    counts, warm = asyncio.run(_trace_cold_daily(request.param))
    print(
        f"{request.param} days: cold {counts.total()} {dict(counts)}; "
        f"warm {warm.total()} {dict(warm)}"
    )
    assert counts.keys() <= _STAGE_LIMITS.keys(), counts
    assert warm == {"cache": 4, "live": 25, "public_snapshot": 4}, warm
    return (1, 31, 366).index(request.param), counts


@pytest.mark.parametrize("stage", _STAGE_LIMITS)
def test_cold_daily_statement_counts_by_stage(daily_statement_trace, stage):
    size_index, counts = daily_statement_trace
    assert counts[stage] <= _STAGE_LIMITS[stage][size_index], counts


async def _seed_cached_replies(sessions, context, first, kind):
    """Store synthetic current cards; returns each card's own production, generated from
    the same fixture parameters before any read (``synthetic_production``)."""
    productions = {}
    async with sessions.begin() as session:
        await derived.register_range(session, first, DAY, "UTC", context=context)
        sample = (await context.build(session, DAY, "UTC")).model_dump(
            mode="json", exclude_unset=True
        )
        for offset in range((DAY - first).days + 1):
            day = first + timedelta(days=offset)
            # Synthetic current rows carry explicit scoped accounting: they were built from
            # no archive input, so every scope paid an explicit empty set.
            result = sample | {"date": str(day), "streams": [], "_scoped_input_members": []}
            if kind in {"summary", "dense_year", "single_omitted"}:
                # The observation body alone exceeds 64 KiB in UTF-8. Summary drops it,
                # while a long retained source field forces the one-day omission case.
                result["streams"] = [
                    {
                        "metric": "steps",
                        "source": "synthetic" * (8000 if kind == "single_omitted" else 1),
                        "observations": [{"source_metadata": {"display": "ä" * 32769}}],
                    }
                ]
            if kind == "error":
                result = {
                    "build_error": {
                        "reason_codes": ["derived_build_failed"],
                        "error_type": "ValueError",
                    }
                }
            else:
                productions[day] = {
                    name: deepcopy(value)
                    for name, value in result.items()
                    if name != "_scoped_input_members"
                }
            await session.execute(
                update(DerivedDay)
                .where(DerivedDay.day == day)
                .values(
                    result=result,
                    built_revision=DerivedDay.revision,
                    build_count=1,
                )
            )
    return productions


def synthetic_production(monkeypatch, productions):
    """The producer fixture seam of the synthetic cards: each seeded day's production is
    its own synthetic projection (generated from the fixture's parameters before the
    read, never from the returned card), one fixture member per stream under a synthetic
    sealed key, and the count arm holds the same. The gate then compares as always."""
    from app.services.interpretation import daily_publication, daily_transfer
    from app.services.readers import StreamKey

    def keys(day, result):
        return tuple(
            StreamKey(day, "UTC", "GOOGLE", group["metric"], group["source"], *("fixture",) * 4)
            for group in result["streams"]
        )

    def production(self, day):
        result = productions[day]
        found = keys(day, result)
        counts = (_FIXTURE_MEMBERS,) * len(found)
        return daily_publication.DayProduction(deepcopy(result), counts, found)

    def of(self, day):
        found = productions.get(day)
        return {key: _FIXTURE_MEMBERS for key in keys(day, found)} if found else {}

    monkeypatch.setattr(daily_transfer.DailyTransfer, "production", production)
    monkeypatch.setattr(daily_transfer.DailyTransfer, "of", of)


@pytest.mark.parametrize("kind", ["summary", "error", "sparse"])
async def test_seeded_cached_replies_count_from_their_scoped_accounting(sessions, kind):
    """The count arm over ``_seed_cached_replies``: the synthetic days are current with
    explicit empty accounting, so a count read pays nothing, returns no raw row and counts
    nothing; a seeded build error stays the failed build."""
    from app.services.interpretation import daily_replay
    from app.services.interpretation.interpretation_inputs import BudgetError

    settings = Settings(_env_file=None, healthos_sources="google")
    context = selected_build.selected_build_context(settings)
    first = DAY - timedelta(days=1)
    await _seed_cached_replies(sessions, context, first, kind)
    dates = (first, DAY)
    async with sessions() as session:
        if kind == "error":
            with pytest.raises(BudgetError, match=derived.BUILD_FAILED):
                await daily_replay.count_window(session, dates, "UTC", context=context)
            return
        cache, counts = await daily_replay.count_window(session, dates, "UTC", context=context)
        # Present but empty accounting is current (missing accounting would be stale).
        assert not counts.plan.paid and not counts.plan.sizes and not counts.omitted
        items = cache.items(session, counts=counts)
        try:
            found = [(item["state"], dict(counts.of(DAY))) async for item in items]
        finally:
            await items.aclose()
    assert found == [("current", {}), ("current", {})]


async def _unstreamed_reply(sessions, arguments, settings, context, first, *, late_stale):
    with codex_health.read_scope() as snapshot:
        winners = {}
        async with sessions() as session, database(session).readonly(session, repeatable=True):
            card = await derived.derived_range(session, first, DAY, "UTC", context=context)
            dashboard = await codex_health.dashboard_data(
                session,
                query=codex_health.DashboardQuery(DAY, (DAY - first).days + 1, "UTC"),
                settings=settings,
                daily_winners=winners,
            )
        if late_stale:
            card["days"][-1].update(state="stale", result=None)
        cache = {item["date"]: item for item in card["days"]}
        cache = {
            day: codex_health._stale(item) if item["state"] == "stale" else item
            for day, item in cache.items()
        }
        card = card | {"days": list(cache.values())}
        selections = {
            row["date"]: codex_health._daily_selection(row, cache[row["date"]], winners, context)
            for row in dashboard["days"]
        }
        # P07/P08: the reply is keyed on the way out; the expected side gets the same witness.
        witness = KeyedOracle(settings)
        card = card | {"days": [witness.derived_day(item) for item in card["days"]]}
        selections = {day: witness.daily_selection(cells) for day, cells in selections.items()}
        bounded = codex_health.bounded_derived(card, selections, _fixture_counts(card))
        return codex_health._with_provider_scope(
            arguments, codex_health._daily_reply(dashboard, *bounded), snapshot, settings=settings
        )


class _TrackedObservations(list):
    pass


# Each synthetic stream of _seed_cached_replies and _padded_daily_candidate stands for one
# fixture member: an explicit count, independent of the production count arm (the seeded
# streams were never produced from archive inputs, so the arm has nothing to count).
_FIXTURE_MEMBERS = 1


def _fixture_day_counts(item):
    result = item.get("result")
    if item.get("state") != "current" or result is None:
        return None
    return [_FIXTURE_MEMBERS] * len(result["streams"])


def _fixture_counts(card):
    return {item["date"]: _fixture_day_counts(item) for item in card["days"]}


def _measure_streamed_replies(monkeypatch, kind):
    observations, scans, buffers, fetch_sizes = [], [], [], []
    current, stream_one = derived._current, PostgreSQL.stream_one
    add, stream = codex_health._DailyDelivery.add, AsyncSession.stream

    def track(day, revision, result):
        for group in result.get("streams", []):
            observed = _TrackedObservations(group["observations"])
            group["observations"] = observed
            observations.append(weakref.ref(observed))
        return current(day, revision, result)

    def track_add(delivery, item, selection, counts):
        add(delivery, item, selection, counts)
        buffers.append(
            (
                sum(reference() is not None for reference in observations),
                len(delivery.full.days or []),
                len(delivery.summary.days or []),
                len(delivery.selections),
            )
        )

    async def track_stream(session, statement, **kwargs):
        fetch_sizes.append(kwargs.get("execution_options", {}).get("yield_per"))
        return await stream(session, statement, **kwargs)

    async def track_scan(adapter, session, statement):
        rows = await stream_one(adapter, session, statement)
        stats = {"rows": 0, "closed": False}
        scans.append(stats)

        class Cursor:
            async def fetchone(self):
                row = await rows.fetchone()
                if row is not None:
                    stats["rows"] += 1
                    if kind == "late_stale" and row.day == DAY:
                        return SimpleNamespace(
                            **(dict(row._mapping) | {"revision": row.revision + 1})
                        )
                return row

            async def close(self):
                await rows.close()
                stats["closed"] = rows.closed

        return Cursor()

    monkeypatch.setattr(derived, "_current", track)
    monkeypatch.setattr(codex_health._DailyDelivery, "add", track_add)
    monkeypatch.setattr(PostgreSQL, "stream_one", track_scan)
    monkeypatch.setattr(AsyncSession, "stream", track_stream)
    return scans, buffers, fetch_sizes


@pytest.mark.parametrize(
    ("days", "kind", "detail"),
    [
        (2, "sparse", "full"),
        (3, "summary", "summary"),
        (1, "single_omitted", "omitted"),
        (366, "sparse_year", "omitted"),
        (366, "dense_year", "omitted"),
        (1, "error", "full"),
        (2, "late_stale", "full"),
    ],
)
async def test_streamed_daily_matches_bounded_derived_and_releases_large_rows(
    sessions, monkeypatch, days, kind, detail
):
    first = DAY - timedelta(days=days - 1)
    arguments = daily(first)
    settings = Settings(_env_file=None, healthos_sources="google")
    context = selected_build.selected_build_context(settings)
    productions = await _seed_cached_replies(sessions, context, first, kind)
    synthetic_production(monkeypatch, productions)
    expected = await _unstreamed_reply(
        sessions, arguments, settings, context, first, late_stale=kind == "late_stale"
    )
    scans, buffers, fetch_sizes = _measure_streamed_replies(monkeypatch, kind)
    actual = await read_health(sessions, arguments, settings=settings)
    assert json.dumps(actual, ensure_ascii=False) == json.dumps(expected, ensure_ascii=False)
    assert json.dumps(describe_result(arguments, actual, True)) == json.dumps(
        describe_result(arguments, expected, True)
    )
    assert actual["derived"]["detail"] == detail
    assert scans == [{"rows": days, "closed": True}] * (2 if kind == "late_stale" else 1)
    assert fetch_sizes.count(1) == len(scans)
    if kind in {"summary", "single_omitted", "dense_year"}:
        assert max(peak for peak, *_ in buffers) == 1
        assert all(full == 0 for _, full, *_ in buffers)
    if kind == "summary":
        assert buffers[-1] == (1, 0, 3, 3)
    if kind.endswith("year"):
        assert buffers[-1] == (0 if kind == "sparse_year" else 1, 0, 0, 0)
    if kind == "single_omitted":
        assert len(actual["days"][0]["selection"]) == 5
    print(
        f"{kind}: fetched {scans}; peak (raw bodies, full, summary, selections) "
        f"{tuple(map(max, zip(*buffers, strict=True)))}"
    )


@pytest.mark.parametrize(
    ("charged", "rounded"),
    [
        (None, None),
        (0, 0),
        (1, 65536),
        (65535, 65536),
        (65536, 65536),
        (65537, 131072),
        (131071, 131072),
        (131072, 131072),
        (131073, 196608),
        (16777216, 16777216),
    ],
)
def test_daily_input_size_projection_is_idempotent(charged, rounded):
    settings = Settings(_env_file=None)
    witness = selection_witness(settings)
    item = {"result": {"input_bytes": charged}, "input_bytes": charged}
    expected = {"result": {"input_bytes": rounded}, "input_bytes": charged}
    assert KeyedOracle(settings).derived_day(item) == expected
    assert witness.derived_day(item) == expected
    assert witness.derived_day(expected) == expected
    assert item["result"]["input_bytes"] == charged
    for untouched in ({}, {"result": None}, {"result": {}}):
        assert witness.derived_day(untouched) == untouched


@pytest.mark.parametrize("bad", [True, -99, 2.5, "invented size"])
def test_daily_input_size_refuses_malformed_values(bad):
    witness = selection_witness(Settings(_env_file=None))
    with pytest.raises(UnsendableForm) as caught:
        witness.derived_day({"result": {"input_bytes": bad}})
    assert caught.value.category == "input_size"
    assert caught.value.path == "derived.days[].result.input_bytes"
    assert caught.value.form_class == "invalid input size"


async def assert_charged_day(sessions, request, settings, *, rows):
    async def cache():
        async with sessions() as session:
            return (await session.scalars(select(DerivedDay))).one().result

    cold = await read_health(sessions, request, settings=settings)
    local = await cache()
    assert local["input_rows"] == rows
    exact = local["input_bytes"]
    assert bool(exact) == bool(rows)
    warm = await read_health(sessions, request, settings=settings)
    assert cold == warm
    assert await cache() == local
    (day,) = warm["derived"]["days"]
    result = day["result"]
    assert day["state"] == "current" and result["manual_profile"] == []
    assert result["input_rows"] == rows
    assert result["input_bytes"] == KeyedOracle.input_size(exact)
    assert not {"_input_members", "_scoped_input_members"} & result.keys()


@pytest.mark.parametrize("rows", [0, 1])
async def test_daily_input_size_keeps_exact_cache_for_empty_and_excluded_days(sessions, rows):
    from app.services.archive import record_flag

    if rows:
        measurement = await manual(sessions, 70)
        async with sessions.begin() as writer:
            await record_flag(writer, measurement, "test", True)
    settings = Settings(_env_file=None, healthos_sources="google")
    await assert_charged_day(sessions, daily(DAY), settings, rows=rows)


async def test_daily_input_size_preserves_absence_null_and_day_buckets(sessions, monkeypatch):
    settings = Settings(_env_file=None, healthos_sources="google")
    first = DAY - timedelta(days=3)
    productions = await _seed_cached_replies(
        sessions, selected_build.selected_build_context(settings), first, "sparse"
    )
    sizes = dict(zip(sorted(productions), (None, None, 9, 65537), strict=True))
    for day, value in sizes.items():
        productions[day]["input_bytes"] = value
    del productions[first]["input_bytes"]
    synthetic_production(monkeypatch, productions)
    async with sessions.begin() as session:
        days = (await session.scalars(select(DerivedDay).order_by(DerivedDay.day))).all()
        for row in days:
            row.result = dict(row.result, input_bytes=sizes[row.day])
        days[0].result = {
            name: value for name, value in days[0].result.items() if name != "input_bytes"
        }
    reply = await read_health(sessions, daily(first), settings=settings)
    absent, null, small, large = (item["result"] for item in reply["derived"]["days"])
    assert "input_bytes" not in absent
    assert [day["input_bytes"] for day in (null, small, large)] == [None, 65536, 131072]


async def test_daily_invalid_input_size_refuses_entire_reply(sessions, caplog):
    # Storage alone (bounded fix round, B4): the stored card's malformed charged size
    # refuses the whole reply before any comparison can make its day stale.
    settings = Settings(_env_file=None, healthos_sources="google")
    await _seed_cached_replies(
        sessions, selected_build.selected_build_context(settings), DAY, "sparse"
    )
    sentinel = "invented malformed charged size"
    async with sessions.begin() as session:
        row = (await session.scalars(select(DerivedDay))).one()
        row.result = dict(row.result, input_bytes=sentinel)
    reply = await read_health(sessions, daily(DAY), settings=settings)
    assert reply["code"] == "evidence_form_unsupported"
    assert reply["reason_codes"] == ["evidence_form_unsupported"]
    assert reply["form_category"] == "input_size" and "derived" not in reply
    assert sentinel not in caplog.text and sentinel not in json.dumps(reply)
    assert "field derived.days[].result.input_bytes, form invalid input size" in caplog.text


async def test_daily_invalid_input_size_refuses_entire_reply_through_production(
    sessions, caplog, monkeypatch
):
    settings = Settings(_env_file=None, healthos_sources="google")
    productions = await _seed_cached_replies(
        sessions, selected_build.selected_build_context(settings), DAY, "sparse"
    )
    sentinel = "invented malformed charged size"
    productions[DAY]["input_bytes"] = sentinel
    synthetic_production(monkeypatch, productions)
    async with sessions.begin() as session:
        row = (await session.scalars(select(DerivedDay))).one()
        row.result = dict(row.result, input_bytes=sentinel)
    reply = await read_health(sessions, daily(DAY), settings=settings)
    assert reply["code"] == "evidence_form_unsupported"
    assert reply["reason_codes"] == ["evidence_form_unsupported"]
    assert reply["form_category"] == "input_size" and "derived" not in reply
    assert sentinel not in caplog.text and sentinel not in json.dumps(reply)
    assert "field derived.days[].result.input_bytes, form invalid input size" in caplog.text


def _padded_daily_candidate(representation, target, settings, *, charged=9, days=1):
    card = {"days": []}
    selections = {}
    for offset in range(days):
        day = str(DAY - timedelta(days=days - offset - 1))
        stream = {"source": "", "observations": [{"source_metadata": {"display": ""}}]}
        result = {
            "input_bytes": charged,
            "streams": [stream],
            "manual_profile": [],
            "selected": {},
            "sleep": {"sessions": []},
        }
        card["days"].append({"date": day, "state": "current", "result": result})
        selections[day] = {"steps": {"state": "empty"}}

    # Pick the padding using the reference encoding plus its actual selection and envelope.
    def candidate_size():
        projected = [KeyedOracle(settings).derived_day(item) for item in card["days"]]
        full = card | {"days": projected, "detail": "full"}
        if representation == "full":
            return codex_health._daily_extra_size(full, selections)
        summary = codex_health._summary_card(
            card
            | {
                "days": [
                    codex_health._summary_day(item, _fixture_day_counts(item)) for item in projected
                ]
            },
            codex_health._daily_extra_size(full, selections),
            codex_health._suggested(projected, selections),
        )
        return codex_health._daily_extra_size(summary, selections)

    if representation == "summary":
        # Keep the measured full size six digits before and after source padding.
        stream["observations"][0]["source_metadata"]["display"] = "D" * 131074
        if days > 1:
            card["days"][0]["result"]["streams"][0]["observations"][0]["source_metadata"] = {
                "display": "D" * 65537,
            }
        stream["source"] = "S" * (target - candidate_size())
    else:
        stream["observations"][0]["source_metadata"]["display"] = "D" * (target - candidate_size())
    assert candidate_size() == target
    return card, selections


@pytest.mark.parametrize(("form", "days"), [("full", 1), ("summary", 1), ("summary", 2)])
@pytest.mark.parametrize("target", [65535, 65536, 65537])
def test_daily_projected_delivery_obeys_exact_budget_boundary(form, days, target):
    settings = Settings(_env_file=None)
    card, selections = _padded_daily_candidate(form, target, settings, days=days)
    oracle = KeyedOracle(settings)
    expected = codex_health.bounded_derived(
        card | {"days": [oracle.derived_day(day) for day in card["days"]]},
        selections,
        _fixture_counts(card),
    )
    want = {"full": "summary", "summary": "omitted"}[form] if target > 65536 else form
    assert expected[0]["detail"] == want

    witness = selection_witness(settings)
    for charge in (9, 10):
        delivery = codex_health._DailyDelivery(card | {"days": []}, DAY, days == 1)
        for day in card["days"]:
            day["result"]["input_bytes"] = charge
            delivery.add(
                witness.derived_day(day), selections[day["date"]], _fixture_day_counts(day)
            )
        actual = delivery.finish()
        assert json.dumps(actual) == json.dumps(expected)
        assert codex_health._daily_extra_size(*actual) <= DERIVED_BUDGET_BYTES
    if want == "omitted":
        assert actual[1] == (selections if days == 1 else {})
    if form == "full" and target == 65537:
        raw = codex_health.bounded_derived(card, selections, _fixture_counts(card))
        assert raw[0]["detail"] == "full"


async def test_daily_sleep_disclosures_in_actual_relay_frame_and_receipt(sessions):
    from support.health_transfer import receipts, started, tool

    from app.core.config import get_settings

    await store(sessions, "sleep", sleep("night", T0, T0 + timedelta(hours=6)))
    arguments = daily(DAY)
    chat, socket, bridge = await started(sessions)
    reply, success = await tool(chat, bridge, arguments)
    assert success
    text = bridge.sent[-1]["result"]["contentItems"][0]["text"]
    assert json.loads(text) == reply and reply["derived"]["detail"] == "full"
    async with sessions() as session:
        local = (await session.scalars(select(DerivedDay))).one().result
    oracle = KeyedOracle(get_settings())
    expected = oracle.daily_disclosures(local)
    (item,) = reply["derived"]["days"]
    result = item["result"]
    rounded = result["input_bytes"]
    assert 0 < local["input_bytes"] < rounded == expected["input_bytes"] == 65536
    label = result["sleep"]["main_session_key"]
    assert label == expected["sleep"]["main_session_key"] != local["sleep"]["main_session_key"]
    assert [row["key"] for row in result["sleep"]["sessions"]] == [label]
    (call,) = receipts(socket)[-1]["calls"]
    assert call == describe_result(arguments, reply, True)
    assert {
        "derived.days[].result.input_bytes",
        "derived.days[].result.sleep.main_session_key",
        "derived.days[].result.sleep.sessions[].key",
    } <= set(call["fields"])
    receipt = json.dumps(call)
    assert all(
        value not in receipt for value in (str(rounded), label, local["sleep"]["main_session_key"])
    )
