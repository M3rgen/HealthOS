"""Shared sleep estimate with independent evidence for timed stages and supplied totals."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from typing import Any

from app.core.timeutil import as_utc
from app.models.health import SleepSession

from .sleep_estimate import SleepAccumulator, SleepMeasure, sleep_estimate, sleep_measure
from .sleep_timeline import SleepTimelineAccumulator, sleep_timeline, timed_stages


@dataclass
class SleepEvidenceAccumulator:
    """Accumulate complete canonical evidence as each raw document is read."""

    estimate: SleepAccumulator = field(default_factory=SleepAccumulator)
    timeline: SleepTimelineAccumulator = field(default_factory=SleepTimelineAccumulator)

    totals_by_span: dict[tuple[datetime, datetime], Fraction] = field(default_factory=dict)
    conflicting_totals: bool = False

    def add(
        self, row: SleepSession, payload: dict[str, Any], *, measure: SleepMeasure | None = None
    ) -> None:
        measure = measure or sleep_measure(row, payload)
        self.estimate.add_measure(row, measure)
        self.timeline.add(
            row, payload, tie_breaker=row.google_data_point_id, admitted=measure.seconds is not None
        )
        if measure.seconds is None:
            return
        span = row.start_time, row.end_time
        if self.totals_by_span.setdefault(span, measure.seconds) != measure.seconds:
            self.conflicting_totals = True

    def result(self):
        return self.estimate.result(), self.timeline.result()


@dataclass
class SleepFlagsAccumulator:
    """A baseline's sleep evidence: the same measurement and overlap fold and equal-span
    total comparison as ``SleepEvidenceAccumulator``, plus a flag-only sweep of the
    admitted sessions' spans and timed stage boundaries. No timeline cell, session detail
    or stage total is constructed or published."""

    estimate: SleepAccumulator = field(default_factory=SleepAccumulator)
    spans: list[tuple[datetime, datetime]] = field(default_factory=list)
    stages: list[tuple[datetime, datetime, str]] = field(default_factory=list)
    totals_by_span: dict[tuple[datetime, datetime], Fraction] = field(default_factory=dict)
    conflicting_totals: bool = False

    def add(
        self, row: SleepSession, payload: dict[str, Any], *, measure: SleepMeasure | None = None
    ) -> None:
        measure = measure or sleep_measure(row, payload)
        self.estimate.add_measure(row, measure)
        if measure.seconds is None:
            return
        start, end = as_utc(row.start_time), as_utc(row.end_time)
        if end > start:
            self.spans.append((start, end))
            self.stages.extend(timed_stages(payload or {}, start, end))
        span = row.start_time, row.end_time
        if self.totals_by_span.setdefault(span, measure.seconds) != measure.seconds:
            self.conflicting_totals = True

    def session_overlap(self) -> bool:
        """Two admitted sessions share a positive span (half-open)."""
        right = None
        for start, end in sorted(self.spans):
            if right is not None and start < right:
                return True
            right = end if right is None else max(right, end)
        return False

    def conflicting_stages(self) -> bool:
        """Two distinct timed labels share a positive span of the admitted sessions."""
        events: dict[datetime, list[tuple[int, str]]] = {}
        for start, end, label in self.stages:
            events.setdefault(start, []).append((1, label))
            events.setdefault(end, []).append((-1, label))
        counts: dict[str, int] = {}
        for point in sorted(events):
            for delta, label in sorted(events[point]):
                counts[label] = counts.get(label, 0) + delta
                if not counts[label]:
                    del counts[label]
            if len(counts) > 1:
                return True
        return False


def sleep_evidence(sessions: Sequence[tuple[SleepSession, dict[str, Any] | None]]):
    return sleep_estimate(sessions), sleep_timeline(sessions)
