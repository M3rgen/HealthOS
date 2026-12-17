"""Evidence-only sleep boundaries; totals never locate stages on a clock."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, DecimalException
from fractions import Fraction
from itertools import pairwise
from typing import Any

from app.core.daily_operands import finite_sleep_seconds
from app.core.timeutil import as_utc, microseconds
from app.models.health import SleepSession
from app.parsers.common import parse_datetime
from app.parsers.sleep import (
    nonnegative_sleep_duration,
    sleep_duration_operand,
    sleep_minutes_seconds,
    sleep_stages,
)
from app.services.shared import finite_calculation, finite_number

STAGES = {"awake", "wake", "restless", "asleep", "light", "deep", "rem"}


@dataclass
class SleepTimelineAccumulator:
    """Retain parsed clock evidence and supplied totals, never sessions or payloads."""

    spans: list[tuple[datetime, datetime]] = field(default_factory=list)
    stages: list[tuple[datetime, datetime, str]] = field(default_factory=list)
    details: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    reasons: set[str] = field(default_factory=set)
    supplied: dict[str, list[Decimal | None]] = field(default_factory=lambda: defaultdict(list))

    def add(
        self,
        row: SleepSession,
        payload: dict[str, Any] | None,
        *,
        tie_breaker: str = "",
        admitted: bool = True,
    ) -> None:
        spans, stages, details, reasons = _session_evidence([(row, payload)])
        if admitted:
            self.spans.extend(spans)
            self.stages.extend(stages)
            for item in details:
                for label, seconds in item["stage_totals_seconds"].items():
                    self.supplied["awake" if label == "wake" else label].append(seconds)
        point = tie_breaker or getattr(row, "google_data_point_id", "") or ""
        self.details.extend((point, detail) for detail in details)
        self.reasons.update(reasons)

    def result(self) -> dict[str, Any]:
        details = [detail for _, detail in sorted(self.details, key=_detail_order)]
        return _finish_timeline(
            self.spans, self.stages, details, self.reasons.copy(), self.supplied
        )


def _detail_order(entry: tuple[str, dict[str, Any]]) -> tuple:
    point, detail = entry
    totals = tuple(
        (label, value is None, value) for label, value in detail["stage_totals_seconds"].items()
    )
    return detail["start"], detail["end"], totals, point


def sleep_timeline(
    sessions: Sequence[tuple[SleepSession, dict[str, Any] | None]],
) -> dict[str, Any]:
    """Accept only the explicit startTime/endTime entries supported by synthetic fixtures.

    Each input is (normalized session, payload). Gaps between sessions are separate from
    unknown stages inside a session. The supplied totals and the union of timed stages
    are reported independently, including their differences; neither rewrites the other.

    Boundary events take O((n+m) log(n+m)) time and O(n+m) space for n sessions
    and m stages. Per-cell work depends only on the fixed stage vocabulary.
    """
    accumulator = SleepTimelineAccumulator()
    for row, payload in sessions:
        accumulator.add(row, payload)
    return accumulator.result()


def _finish_timeline(
    spans: list[tuple[datetime, datetime]],
    stages: list[tuple[datetime, datetime, str]],
    details: list[dict[str, Any]],
    reasons: set[str],
    supplied: dict[str, list[Decimal | None]],
) -> dict[str, Any]:
    episodes = []
    spans.sort()
    for left, right in spans:
        if episodes and left <= episodes[-1][1]:
            episodes[-1][1] = max(episodes[-1][1], right)
        else:
            episodes.append([left, right])
    result = {
        "sessions": [_publish_detail(item) for item in details],
        "episodes": [{"start": a.isoformat(), "end": b.isoformat()} for a, b in episodes],
        "timeline": None,
        "reason_codes": sorted(reasons),
    }
    cells, totals, unknown, conflict, covered, overlap, session_overlap, gaps = _sweep(
        spans, stages
    )
    differences = {}
    for label, values in sorted(supplied.items()):
        difference = _stage_difference(totals.get(label, 0), values)
        if difference is None:
            reasons.add("numeric_overflow:stage_total_difference:" + label)
        differences[label] = difference
    result.update(
        timeline=cells if stages else None,
        timeline_stage_seconds={
            label: micros / 1_000_000 for label, micros in sorted(totals.items())
        }
        if stages
        else None,
        stage_total_differences_seconds=differences if stages else None,
        reason_codes=sorted(reasons),
        unknown_seconds=unknown / 1_000_000,
        known_seconds=sum(totals.values()) / 1_000_000 if totals else 0,
        conflict_seconds=conflict / 1_000_000,
        covered_session_seconds=covered / 1_000_000,
        session_total_seconds=(
            sum(item["interval_seconds"] for item in details) / 1_000_000 if details else 0
        ),
        stage_overlap_seconds=overlap / 1_000_000 if stages else None,
        session_overlap_seconds=session_overlap / 1_000_000,
        between_sessions_seconds=gaps / 1_000_000,
    )
    return result


def _stage_difference(micros: int, values: list[Decimal | None]) -> float | None:
    if None in values:
        return None
    supplied = sum((Fraction(value) for value in values if value), Fraction())
    difference = Fraction(micros, 1_000_000) - supplied
    return finite_calculation(0.0, lambda: difference)


def _publish_detail(item: dict[str, Any]) -> dict[str, Any]:
    return item | {
        "interval_seconds": item["interval_seconds"] / 1_000_000,
        "stage_totals_seconds": {
            label: float(value) if value is not None else None
            for label, value in item["stage_totals_seconds"].items()
        },
        "supplied_asleep_seconds": finite_number(item["supplied_asleep_seconds"]),
        "payload_period_seconds": finite_number(item["payload_period_seconds"]),
    }


def _supplied_period(value: object, reasons: set[str]) -> Decimal | None:
    try:
        period = sleep_duration_operand(value)
        if period is not None:
            return nonnegative_sleep_duration(finite_sleep_seconds(period))
    except DecimalException:
        pass
    if value is not None:
        reasons.add("unsupported_or_missing_value:period_seconds")
    return None


def _session_evidence(sessions: Sequence[tuple[SleepSession, dict[str, Any] | None]]):
    spans, stages, details = [], [], []
    reasons = set()

    def stage_total(value: Decimal, label: str) -> Decimal | None:
        try:
            return nonnegative_sleep_duration(finite_sleep_seconds(value))
        except DecimalException:
            reasons.add("unsupported_or_missing_value:stage_total:" + label)
            return None

    for row, payload in sessions:
        start, end = as_utc(row.start_time), as_utc(row.end_time)
        if end <= start:
            reasons.add("invalid_sessions_skipped")
            continue
        spans.append((start, end))
        payload = payload or {}
        timed = _timed_stages(payload, start, end, reasons)
        stages.extend(timed)
        totals = {
            key: stage_total(value, key) for key, value in sorted(sleep_stages(payload).items())
        }
        summary = payload.get("summary")
        try:
            supplied_asleep = (
                sleep_minutes_seconds(summary.get("minutesAsleep"))
                if isinstance(summary, dict)
                else None
            )
        except DecimalException:
            supplied_asleep = None
            reasons.add("unsupported_or_missing_value:asleep_seconds")
        details.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "interval_seconds": microseconds(end - start),
                "stage_totals_seconds": totals,
                "supplied_asleep_seconds": supplied_asleep,
                "payload_period_seconds": _supplied_period(payload.get("duration"), reasons),
                "timeline": [
                    {"start": left.isoformat(), "end": right.isoformat(), "stage": label}
                    for left, right, label in sorted(timed)
                ]
                or None,
            }
        )
        if not timed:
            reasons.add("timeline_unavailable")
    return spans, stages, details, reasons


def _timed_stages(
    payload: dict[str, Any], start: datetime, end: datetime, reasons: set[str]
) -> list[tuple[datetime, datetime, str]]:
    entries = payload.get("stages") or payload.get("sleepStages") or []
    if isinstance(entries, dict):
        entries = entries.get("stages") or entries.get("data") or []
    timed = []
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            left = parse_datetime(entry.get("startTime"))
            right = parse_datetime(entry.get("endTime"))
            label = str(entry.get("stage") or entry.get("type") or "").lower()
            label = "awake" if label == "wake" else label
            if left is None or right is None or right <= left:
                reasons.add("unsupported_stage_timing")
                continue
            if left < start or right > end:
                reasons.add("stage_outside_session")
            if label not in STAGES:
                reasons.add("unknown_stage")
            left, right = max(start, left), min(end, right)
            if left < right:
                timed.append((left, right, label if label in STAGES else "unknown"))
    return timed


def timed_stages(
    payload: dict[str, Any], start: datetime, end: datetime
) -> list[tuple[datetime, datetime, str]]:
    """The admitted timed stage boundaries of one session (no cell, no detail)."""
    return _timed_stages(payload, start, end, set())


def interval_stages(payload: dict[str, Any], start: datetime, end: datetime) -> list[dict] | None:
    timed = _timed_stages(payload, start, end, set())
    return [
        {"start": left.isoformat(), "end": right.isoformat(), "stage": label}
        for left, right, label in sorted(timed)
    ] or None


def _sweep(spans: list[tuple[datetime, datetime]], stages: list[tuple[datetime, datetime, str]]):
    events: dict[datetime, list[tuple[int, str]]] = defaultdict(list)
    for left, right in spans:
        events[left].append((1, ""))
        events[right].append((-1, ""))
    for left, right, label in stages:
        events[left].append((1, label))
        events[right].append((-1, label))
    cells, totals = [], defaultdict(int)
    active = stage_count = 0
    counts: dict[str, int] = defaultdict(int)
    unknown = conflict = covered = overlap = session_overlap = gaps = 0
    for left, right in pairwise(sorted(events)):
        # Remove endings before starts at the boundary, preserving half-open cells.
        for delta, label in sorted(events[left]):
            if not label:
                active += delta
            else:
                stage_count += delta
                counts[label] += delta
                # Presence denotes an active label, not evidence from an earlier cell.
                if not counts[label]:
                    del counts[label]
        duration = microseconds(right - left)
        # At most the supported stage vocabulary plus "unknown", regardless of
        # duplicate samples. Multiplicity is retained separately in stage_count.
        distinct = sorted(counts)
        state = (
            "between_sessions"
            if not active
            else "unknown"
            if not stage_count or distinct == ["unknown"]
            else "known"
        )
        if len(distinct) > 1:
            state = "conflict"
        if not active:
            gaps += duration
        elif state == "conflict":
            conflict += duration
        elif state == "unknown":
            unknown += duration
        elif len(distinct) == 1:
            totals[distinct[0]] += duration
        if active:
            covered += duration
        if stage_count > 1:
            overlap += duration
        if active > 1:
            session_overlap += duration
        cells.append(
            {
                "start": left.isoformat(),
                "end": right.isoformat(),
                "state": state,
                "stages": distinct,
                "session_count": active,
                "stage_count": stage_count,
            }
        )
    return cells, totals, unknown, conflict, covered, overlap, session_overlap, gaps
