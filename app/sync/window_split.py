"""Fetch again, in halves, a window whose answer Google cut at its response maximum.

A last page holding the maximum without a continuation (app.google_health.pagination.
may_be_cut_short) left records out that Google still holds: the oldest
records of a window can be missing from such a page. Such a round stores what it got and marks
nothing; its window is then fetched again as two halves, each a round of its own,
recursively. A half that
comes back whole is an ordinary complete fetch: it stores, unmarks what it returns and marks what
it no longer returns in its own range. Halving stops at MIN_SPLIT_SPAN, and the extra requests
of one top-level round are capped (MAX_SPLIT_REQUESTS, counted on the invocation's page budget,
so Google's rate limits and the budget hold as for any page); a part that cannot be fetched
again keeps the cut round's outcome: stored, advanced, nothing marked.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.fetch_window import FetchBudget
from app.google_health.data_types import query_time

# The narrowest half fetched again (a minute-level type holds ~60 records an hour).
MIN_SPLIT_SPAN = timedelta(hours=1)
# Extra requests one top-level round may spend on halves. A typical window needs a few; the cap
# only bounds a pathological answer.
MAX_SPLIT_REQUESTS = 32


@dataclass(frozen=True, slots=True)
class SplitAllowance:
    """The page budget's level below which no half is fetched for this top-level round."""

    floor: int

    @classmethod
    def starting(cls, budget: FetchBudget) -> SplitAllowance:
        return cls(budget.remaining - MAX_SPLIT_REQUESTS)

    def allows(self, budget: FetchBudget, requests: int) -> bool:
        return budget.remaining - requests >= self.floor


def halves(
    start: datetime, end: datetime
) -> tuple[tuple[datetime, datetime], tuple[datetime, datetime]] | None:
    """The older and the newer half, split on a whole second; ``None`` below the minimum.

    The halves meet exactly: their filters and deletion scopes (``query_time`` bounds) tile the
    window's own."""
    lower, upper = query_time(start), query_time(end, upper=True)
    if upper - lower < 2 * MIN_SPLIT_SPAN:
        return None
    middle = (lower + (upper - lower) / 2).replace(microsecond=0)
    return (start, middle), (middle, end)
