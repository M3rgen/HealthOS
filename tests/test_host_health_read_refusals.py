"""Host health reads refuse what they cannot answer exactly and never echo unknown names."""

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from app.core.plugin_health_contract import HealthReadError
from app.services.dashboard_views import host_health_read as health
from app.services.readers.health_evidence import InputEvidence, SleepInput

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
    code = health._provider_code("synthetic-provider")
    assert code.startswith("OTHER.") and len(code) == len("OTHER.") + 16
    assert "synthetic" not in code
    assert health._provider_code("synthetic-provider") == code


def test_a_reader_day_without_its_reader_value_is_refused():
    decision = SimpleNamespace(reader=None, measurement=None)
    with pytest.raises(HealthReadError, match="read_context_unavailable"):
        health._reader_day_row(DAY, "steps", decision)


def test_a_sleep_session_without_evidence_is_refused():
    moment = datetime(2026, 4, 2, 1, tzinfo=UTC)
    item = SleepInput(moment, moment, None, (), InputEvidence("synthetic/1", ()))
    with pytest.raises(ValueError, match="read_context_unavailable"):
        health._sleep_row(DAY, "FITBIT", "GOOGLE", item)
