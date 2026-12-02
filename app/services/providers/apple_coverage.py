"""Select disjoint Apple observations using half-open UTC intervals."""

from bisect import bisect_right
from collections.abc import Iterable, Iterator
from datetime import datetime

type Interval = tuple[datetime, datetime]
type CountedInterval = tuple[datetime, datetime, float]


def merged_stream(items: list[CountedInterval]) -> Iterator[CountedInterval]:
    """Preserve the existing counts from one device, including overlapping records."""
    left, right, total = items[0]
    for start, stop, count in items[1:]:
        if start >= right:
            yield left, right, total
            left, right, total = start, stop, count
        else:
            right = max(right, stop)
            total += count
    yield left, right, total


def largest_disjoint_total(items: Iterable[CountedInterval]) -> float:
    """Compare each observation with the best combination available without it.

    Sorting by end lets us find the prefix of observations disjoint from the current
    one. An overlapping observation cannot block two disjoint observations if their
    sum is greater.
    """
    ordered = sorted(items, key=lambda item: (item[1], item[0], item[2]))
    ends = [end for _, end, _ in ordered]
    best = [0.0]
    for index, (start, _, count) in enumerate(ordered):
        preceding = bisect_right(ends, start, hi=index)
        best.append(max(best[-1], best[preceding] + count))
    return best[-1]
