"""Per-platform step arithmetic and a chronological sweep of raw-free interval tails."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from heapq import heappop, heappush
from itertools import chain, count
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

from app.core.daily_validity import publish_ratio
from app.services.readers import DailyRead, DailyValue, InputEvidence

if TYPE_CHECKING:
    from app.services.readers import StepWindow

Term = tuple[Decimal | Fraction | int | None, int, int]
Terms = Iterator[tuple[datetime, Term]]


@dataclass
class StepEvidence:
    """The raw references of one traced (day, platform) step total."""

    ids: set[str] = field(default_factory=set)
    missing: bool = False

    def add(self, identifier: str | None) -> None:
        if identifier is None:
            self.missing = True
        else:
            self.ids.add(identifier)

    def evidence(self, platform: str | None) -> InputEvidence:
        return InputEvidence(
            "google/steps/interval_prorated/1",
            () if self.missing else tuple(sorted(self.ids)),
            platform=platform,
            definition="daily_step_total",
        )


class StepTotals:
    """Sum exact shares by source and round only when publishing a day or hour."""

    def __init__(self, bucket_day: date | None = None):
        self.days: dict[date, dict[str, Fraction]] = {}
        self.platforms: dict[tuple[date, str], str] = {}
        self.buckets: dict[str, dict[int, Fraction]] = defaultdict(lambda: defaultdict(Fraction))
        self.bucket_day = bucket_day

    def add(
        self,
        source: str,
        local: datetime,
        term: Term,
        *,
        platform: str | None = None,
        hours: dict[int, int] | None = None,
    ) -> None:
        day = local.date()
        totals = self.days.setdefault(day, defaultdict(Fraction))
        value, included, duration = term
        count = cast(Decimal, value)  # step_window without missing_bounds requires a count
        whole = Fraction(count)
        share = whole if included == duration and duration > 0 else whole * included / duration
        totals[source] += share
        if platform is not None:
            # Keep the original spelling stable when two reports normalize alike.
            key = day, source
            self.platforms[key] = min(platform, self.platforms.get(key, platform))
        if day == self.bucket_day:
            if hours is None:
                self.buckets[source][local.hour] += share
            else:
                for hour, micros in hours.items():
                    self.buckets[source][hour] += (
                        share if micros == included else whole * micros / duration
                    )

    def finish(self, before: int) -> Iterator[tuple[date, str, int | None]]:
        for day in sorted(self.days):
            if day.toordinal() >= before:
                break
            totals = self.days.pop(day)
            for source, value in totals.items():
                yield day, source, round(value) if publish_ratio(value) is not None else None

    def publish(
        self,
        reads: dict[str, DailyRead],
        note: Callable[[date, str, str | None], None] | None = None,
    ) -> None:
        """Every day's total and the bucket day's hours into ``reads`` (sources registered)."""
        for day, source, value in self.finish(date.max.toordinal() + 1):
            platform = self.platforms.pop((day, source), None)
            reads[source].days.setdefault(day, {})["steps"] = DailyValue(
                value, source, "GOOGLE", platform=platform
            )
            if note is not None:
                note(day, source, platform)
        for source, buckets in self.buckets.items():
            reads[source] = DailyRead(
                reads[source].days,
                [publish_ratio(buckets[h]) if h in buckets else None for h in range(24)],
            )


class StepSweep:
    """Merge interval tails without retaining JSON or materializing future days.

    Input starts must be in UTC order. Only unfinished intervals keep an iterator
    over numeric bounds and counts, with one pending civil share each. Pending state
    is proportional to the concurrently unfinished intervals.

    UTC hour order need not imply civil date order during rollbacks. Since offsets
    are within +/-24 hours, at UTC day D only local days D-1 and later remain open.
    This also covers transitions that repeat midnight or skip an entire date.
    """

    def __init__(self, zone: ZoneInfo):
        self.zone = zone
        self.totals = StepTotals()
        self.pending: list[tuple[datetime, int, str, datetime, Term, Terms]] = []
        self.serial = count()

    def _schedule(self, source: str, terms: Terms) -> None:
        item = next(terms, None)
        if item is not None:
            local, term = item
            heappush(
                self.pending,
                (local.astimezone(UTC), next(self.serial), source, local, term, terms),
            )

    def add(self, source: str, allocation: StepWindow) -> None:
        terms = ((local, term) for local, term, _ in allocation.day_terms(self.zone))
        first = next(terms, None)
        if first is None:
            return
        local, term = first
        if local.astimezone(UTC).date() == allocation.start.date():
            self.totals.add(source, local, term)
            self._schedule(source, terms)
        else:
            self._schedule(source, chain((first,), terms))

    def advance(self, before: datetime | None) -> Iterator[tuple[date, str, int | None]]:
        while self.pending and (before is None or self.pending[0][0] < before):
            instant, _, source, local, term, terms = heappop(self.pending)
            yield from self.totals.finish(instant.date().toordinal() - 1)
            self.totals.add(source, local, term)
            self._schedule(source, terms)
        yield from self.totals.finish(
            before.date().toordinal() - 1 if before is not None else date.max.toordinal() + 1
        )
