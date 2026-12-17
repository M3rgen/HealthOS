"""Request-scoped qualification of each civil day and metric."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Literal

SelectionState = Literal["selected", "empty", "displaced", "uncertain"]
SelectionKind = Literal["established", "request_scoped"]
SelectionIssues = dict[tuple[str, str], str]


@dataclass(frozen=True)
class DaySelection:
    state: SelectionState
    reason: str | None = None
    kind: SelectionKind = "established"

    @classmethod
    def uncertain(cls, reason: str) -> DaySelection:
        return cls("uncertain", reason, "request_scoped")


@dataclass(frozen=True)
class DaySelections:
    first: date
    last: date
    metrics: frozenset[str]
    states: Mapping[tuple[date, str], DaySelection]
    plugin_consulted: bool = False

    def covers(self, first: date, last: date, metrics: Collection[str]) -> bool:
        return (
            self.first <= first <= last <= self.last
            and self.metrics.issuperset(metrics)
            and all(
                (date.fromordinal(ordinal), metric) in self.states
                for ordinal in range(first.toordinal(), last.toordinal() + 1)
                for metric in metrics
            )
        )

    def get(self, day: date, metric: str) -> DaySelection:
        key = (day, metric)
        if not self.first <= day <= self.last or metric not in self.metrics:
            raise KeyError(key)
        return self.states[key]

    def issues(self, first: date, last: date) -> SelectionIssues:
        return {
            (day.isoformat(), metric): cell.reason
            for (day, metric), cell in self.states.items()
            if first <= day <= last and cell.reason is not None
        }

    def lookback_issues(self, first: date, last: date, lookback: int) -> SelectionIssues:
        issues = self.issues(first, last)
        latest: dict[str, tuple[date, str]] = {}
        for (day, metric), cell in sorted(self.states.items()):
            if cell.kind == "request_scoped" and cell.reason is not None:
                latest[metric] = day, cell.reason
            if first <= day <= last and metric in latest:
                prior, reason = latest[metric]
                if (day - prior).days <= lookback:
                    issues[day.isoformat(), metric] = reason
        return issues
