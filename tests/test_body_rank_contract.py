"""The browser's source rank at one instant against the server's.

The 60-day review orders the records of ``GET /api/dashboard/body`` itself
(``frontend/src/body-days.js``), so it holds a second copy of the profile's rule.
"""

import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import get_args

from app.schemas.dashboard import BodyOrigin
from app.services.dashboard_views import dashboard_profile
from app.services.identities import Policy
from app.services.readers import DashboardSources

BODY_DAYS = Path(__file__).resolve().parents[1] / "frontend/src/body-days.js"
AT = datetime(2026, 10, 16, 12, tzinfo=UTC)


def browser_ranks() -> dict[str, int]:
    table = re.search(r"const rank = .*?\{((?: \w+: \d+,?)+) \}\[originOf\(", BODY_DAYS.read_text())
    assert table, "body-days.js no longer writes its rank as one table by origin"
    return {name: int(rank) for name, rank in re.findall(r"(\w+): (\d+)", table[1])}


async def server_ranks(monkeypatch) -> dict[str, set[int]]:
    """Every rank the server's readers give an origin, taken where they give it; no query runs."""
    ranks: dict[str, set[int]] = {}

    def projected(provider, source, origin, rank):
        ranks.setdefault(origin, set()).add(rank)
        return dashboard_profile.BodyReader("weight", None, None, None)

    async def weight_groups(*args, **kwargs):
        yield AT, 80.0

    monkeypatch.setattr(dashboard_profile, "weight_groups", weight_groups)
    monkeypatch.setattr(dashboard_profile, "_projected_weight", projected)
    dashboard_profile.body_readers(
        DashboardSources(), dashboard_profile.BodyScope(apple=True, sample=True)
    )
    google = dashboard_profile._ScalarGroup(dashboard_profile._GOOGLE_SCALARS[0], AT)
    google.add({}, "synthetic")
    weight = await dashboard_profile._google_weight(DashboardSources(), Policy()).latest(None, AT)
    assert weight.rank == google.result(Policy()).rank
    for value in (
        weight,
        google.result(Policy()),
        dashboard_profile._manual_value("weight", AT, Decimal(80)),
    ):
        ranks.setdefault(value.origin, set()).add(value.rank)
    return ranks


async def test_the_review_ranks_sources_at_one_instant_as_the_profile_does(monkeypatch):
    browser, server = browser_ranks(), await server_ranks(monkeypatch)

    assert set(browser) == set(server) == set(get_args(BodyOrigin))
    # Google and Apple are both "device" in the answer, so an origin can hold several ranks;
    # no other origin's rank may lie between them, or one number could not stand for them.
    assert len(server["device"]) == 2
    by_browser = sorted(browser, key=browser.__getitem__)
    assert len(set(browser.values())) == len(browser)
    for lower, higher in zip(by_browser, by_browser[1:], strict=False):
        assert max(server[lower]) < min(server[higher]), (lower, higher)
    # An entry without a value ranks 0 in the browser, below every source.
    assert min(browser.values()) > 0
