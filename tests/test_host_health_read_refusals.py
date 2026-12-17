"""Host health reads refuse what they cannot answer exactly and never echo unknown names."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from derived_records import sleep, store, summary
from test_host_health_read import DAY as FIXTURE_DAY
from test_host_health_read import NOW, RESTING, at, host_read, settings

from app import plugin_health_context
from app.core.plugin_health_contract import CivilWindow, HealthReadError, Invocation, ReceiptLedger
from app.core.plugin_sdk import ArchiveReaders, DailyRead, DailyValue, LegacySourceBinding
from app.core.providers import DEMO
from app.models.health import SleepSession
from app.services.dashboard_views import host_health_read as health
from app.services.dashboard_views import selected_read
from app.services.dashboard_views.active_readers import CORE, ArchiveSelection, ReadSnapshot
from app.services.identities import Policy
from app.services.providers import active_archives
from app.services.readers import (
    BoundReader,
    CalendarRead,
    DashboardSources,
    DashboardWindow,
    InputEvidence,
    PluginReaders,
    SleepInput,
    health_evidence,
)

DAY = date(2026, 4, 2)
REQUEST = {"metric": "heart_rate_by_minute", "start_date": "2026-04-01", "end_date": "2026-04-02"}


async def test_an_unsupported_metric_is_refused_before_any_read():
    selection = SimpleNamespace(snapshot=SimpleNamespace(plugins=SimpleNamespace(readers=[1])))
    with pytest.raises(ValueError, match="unsupported_metric"):
        await health.prefetch_health_daily(REQUEST, selection, caller=None, deadline=None)
    nothing = SimpleNamespace(snapshot=SimpleNamespace(plugins=SimpleNamespace(readers=[])))
    assert await health.prefetch_health_daily(REQUEST, nothing, caller=None, deadline=None) == []
    with pytest.raises(ValueError, match="unsupported_metric"):
        await health.read_host_health(
            None, REQUEST, selection=selection, policy=None, trace=SimpleNamespace()
        )


def test_unknown_providers_are_named_only_by_a_digest():
    code = selected_read.provider_code("synthetic-provider")
    assert code.startswith("OTHER.") and len(code) == len("OTHER.") + 16
    assert "synthetic" not in code
    assert selected_read.provider_code("synthetic-provider") == code


def test_a_reader_day_without_its_reader_value_is_refused():
    decision = SimpleNamespace(reader=None, measurement=None)
    with pytest.raises(HealthReadError, match="read_context_unavailable"):
        selected_read._reader_input(DAY, "steps", decision)


def test_a_sleep_session_without_evidence_is_refused():
    moment = datetime(2026, 4, 2, 1, tzinfo=UTC)
    item = SleepInput(moment, moment, None, (), InputEvidence("synthetic/1", ()))
    with pytest.raises(ValueError, match="read_context_unavailable"):
        health._sleep_row(DAY, "FITBIT", "GOOGLE", item)


async def test_sleep_scope_refusal_leaves_the_same_invocation_able_to_read(sessions, monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(plugin_health_context, "datetime", FixedClock)
    start = at(0) + timedelta(days=1)
    plugin_day = start.date() + timedelta(days=1)
    await store(
        sessions,
        "sleep",
        sleep(
            "long-platform",
            start + timedelta(hours=1),
            start + timedelta(hours=2),
            source={"platform": " " * (16 * 1024 * 1024) + "synthetic"},
        ),
    )
    await store(sessions, RESTING, summary(RESTING, "follow-up", FIXTURE_DAY, beatsPerMinute=47))

    async def daily(_, window):
        if window.metrics == ("sleep_seconds",):
            value = DailyValue(60, "FIXTURE", "SOFT_FIXTURE")
            return [DailyRead({plugin_day: {"sleep_seconds": value}})]
        return []

    binding = LegacySourceBinding("fixture.third", "SOFT_FIXTURE", "synthetic:", "FIXTURE")
    reader = BoundReader(
        binding,
        object(),
        ArchiveReaders("synthetic", daily=daily),
        verified_daily=health_evidence.VerifiedDailyReader(binding, "synthetic", "ae" * 32),
    )
    snapshot = ReadSnapshot(PluginReaders((reader,)), frozenset(), object())
    selection = ArchiveSelection(active_archives(settings(False)), snapshot)
    ledger = ReceiptLedger(Invocation("fixture.consumer", 1, "fixture", "job"))
    bound = plugin_health_context.BoundHealth(
        plugin_health_context.ScopedHealthReads(sessions, selection, Policy()),
        plugin_health_context.ReadAccess(lambda: True, True, True),
        ledger,
        None,
    )

    until = (plugin_day + timedelta(days=1)).isoformat()
    with pytest.raises(HealthReadError) as refused:
        await bound.sleep_sessions(window=CivilWindow(start.date().isoformat(), until, "UTC"))
    assert refused.value.code == "reader_scope_unsupported"
    assert ledger.failure is None

    ordinary = CivilWindow(FIXTURE_DAY.isoformat(), start.date().isoformat(), "UTC")
    page = await bound.daily("resting_bpm", window=ordinary)
    assert [row.value for row in page.rows] == [47]


async def test_daily_sleep_total_traces_all_contributors_over_the_session_cap(sessions):
    async with sessions.begin() as session:
        session.add_all(
            SleepSession(
                provider=DEMO,
                google_data_point_id=f"synthetic:session:{index}",
                source_record_id=f"session:{index}",
                duration_seconds=20,
                awake_seconds=0,
                start_time=at(0) + timedelta(minutes=index),
                end_time=at(0) + timedelta(minutes=index, seconds=20),
            )
            for index in range(257)
        )
    stop = at(0) + timedelta(days=1)
    window = DashboardWindow(FIXTURE_DAY, stop.date(), at(0), stop)
    calendar = CalendarRead(
        FIXTURE_DAY, ZoneInfo("UTC"), DashboardSources(metrics=("sleep_seconds",))
    )
    selection = ArchiveSelection(active_archives(settings(False)), CORE)
    read = selected_read.SelectedReadRequest(window, calendar, Policy(), selection, trace=True)
    async with sessions() as session:
        [day] = (await selected_read.selected_days(session, read)).days
    assert day.value == 5140
    assert day.method_version == "selected_sleep_duration/1"
    assert (day.unit, day.definition) == ("s", "estimated_asleep_duration")
    assert len(set(day.input_evidence.ids)) == 257
    assert day.evidence == health_evidence.evidence_for(day.input_evidence.ids)
    assert day.evidence.count == 257 and not day.evidence.complete
    with pytest.raises(ValueError, match="^metric_output_budget$"):
        await host_read(sessions, "sleep_sessions", apple=False)
