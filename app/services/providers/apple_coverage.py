"""Select disjoint Apple observations using half-open UTC intervals."""

from bisect import bisect_right
from collections.abc import Iterable, Iterator
from datetime import datetime
from fractions import Fraction
from typing import overload

type Interval = tuple[datetime, datetime]
type CountedInterval[Weight] = tuple[datetime, datetime, Weight]


def merged_stream[Weight: (float, Fraction)](
    items: list[CountedInterval[Weight]],
) -> Iterator[CountedInterval[Weight]]:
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


@overload
def largest_disjoint_total(
    items: Iterable[CountedInterval[float]], *, chosen: list[int] | None = None
) -> float: ...


@overload
def largest_disjoint_total(
    items: Iterable[CountedInterval[int]], *, zero: int, chosen: list[int] | None = None
) -> int: ...


@overload
def largest_disjoint_total(
    items: Iterable[CountedInterval[Fraction]], *, zero: Fraction, chosen: list[int] | None = None
) -> Fraction: ...


def largest_disjoint_total(
    items: Iterable[CountedInterval[int] | CountedInterval[float] | CountedInterval[Fraction]],
    *,
    zero: int | float | Fraction = 0.0,
    chosen: list[int] | None = None,
) -> int | float | Fraction:
    """Compare each observation with the best combination available without it.

    Sorting by end lets us find the prefix of observations disjoint from the current
    one. An overlapping observation cannot block two disjoint observations if their
    sum is greater.
    """
    if chosen is None:
        ordered = sorted(items, key=lambda item: (item[1], item[0], item[2]))
        ranks = None
    else:
        ranked = sorted(enumerate(items), key=lambda entry: (entry[1][1], entry[1][0], entry[1][2]))
        ranks = [rank for rank, _ in ranked]
        ordered = [item for _, item in ranked]
    ends = [end for _, end, _ in ordered]
    best = [zero]
    for index, (start, _, count) in enumerate(ordered):
        preceding = bisect_right(ends, start, hi=index)
        best.append(max(best[-1], best[preceding] + count))
    if chosen is not None and ranks:
        index = len(ordered)
        while index:
            if best[index] == best[index - 1]:
                index -= 1
            else:
                chosen.append(ranks[index - 1])
                index = bisect_right(ends, ordered[index - 1][0], hi=index - 1)
        if not chosen:
            chosen.append(ranks[0])  # The eligible zero still owns one observation.
    return best[-1]
