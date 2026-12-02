"""The coverage report halves an evidence read that exceeds its budget, and stops in time.

The evidence reader is replaced by a budget that refuses windows longer than a given number
of days; each day's state then comes from the real ``daily_evidence`` (no attempts and no
receipt horizon: unknown), so the halving order, the per-day results and the refusals are
observable.
"""

from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.google_health.data_types import REGISTRY
from app.services.synchronization import retrieval_coverage as coverage
from app.services.synchronization.coverage_types import Window

FIRST = date(2026, 3, 1)
ZONE = ZoneInfo("Europe/Brussels")
SPEC = REGISTRY["heart-rate"]


def budget(monkeypatch, longest, code="coverage_evidence_limit"):
    reads = []

    async def evidence(session, name, window):
        reads.append((window.first, window.end))
        if (window.end - window.first).days + 1 > longest:
            raise coverage.CoverageLimit(code)
        return [], {}

    monkeypatch.setattr(coverage, "evidence", evidence)
    return reads


def window(days):
    return Window(FIRST, FIRST + timedelta(days=days - 1), FIRST + timedelta(days=60), ZONE)


async def test_an_oversized_read_is_halved_until_every_day_is_read(monkeypatch):
    reads = budget(monkeypatch, longest=2)
    states = await coverage.daily_evidence_pieces(None, SPEC, window(5), None)

    def day(offset):
        return FIRST + timedelta(days=offset)

    assert reads == [
        (day(0), day(4)),
        (day(0), day(2)),
        (day(0), day(1)),
        (day(2), day(2)),
        (day(3), day(4)),
    ]
    assert sorted(states) == [day(offset) for offset in range(5)]
    # No attempt and no receipt horizon: every day's retrieval is unknown, none invented.
    assert {state for state, _, _ in states.values()} == {"unknown"}


async def test_a_single_day_over_budget_refuses_the_report(monkeypatch):
    reads = budget(monkeypatch, longest=0, code="coverage_receipt_limit")
    with pytest.raises(coverage.CoverageLimit, match="coverage_receipt_limit"):
        await coverage.daily_evidence_pieces(None, SPEC, window(2), None)
    assert reads == [(FIRST, FIRST + timedelta(days=1)), (FIRST, FIRST)]


async def test_other_limits_are_never_split(monkeypatch):
    reads = budget(monkeypatch, longest=1, code="coverage_lineage_limit")
    with pytest.raises(coverage.CoverageLimit, match="coverage_lineage_limit"):
        await coverage.daily_evidence_pieces(None, SPEC, window(4), None)
    assert len(reads) == 1


async def test_the_number_of_reads_is_bounded(monkeypatch):
    reads = budget(monkeypatch, longest=1)
    monkeypatch.setattr(coverage, "MAX_EVIDENCE_PIECES", 3)
    with pytest.raises(coverage.CoverageLimit, match="coverage_evidence_limit"):
        await coverage.daily_evidence_pieces(None, SPEC, window(8), None)
    assert len(reads) == 3
