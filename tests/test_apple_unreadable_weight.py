"""Apple weights of one instant when one of them has no finite value: the others still count."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.providers import APPLE
from app.models.health import Weight
from app.services.dashboard_views import dashboard_profile as module
from app.services.readers import DashboardSources

NOON = datetime(2026, 9, 29, 12, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.mark.parametrize(
    "newest_first, value, uncertainties",
    [
        (("unreadable", "40"), 40, ()),
        (("40", "unreadable"), 40, ()),
        (("unreadable", "40", "40"), 40, ()),
        (("unreadable", "40", "50"), None, ("conflicting_values",)),
        (("40", "unreadable", "50"), None, ("conflicting_values",)),
    ],
)
async def test_an_unreadable_apple_weight_neither_hides_nor_contradicts_a_valid_one(
    sessions, monkeypatch, newest_first, value, uncertainties
):
    unreadable = Decimal("NaN")
    if sessions.kw["bind"].dialect.name == "sqlite":  # it cannot store the value
        unreadable, finite = Decimal(666), module.finite_number
        monkeypatch.setattr(
            module, "finite_number", lambda number: None if number == 666 else finite(number)
        )
    async with sessions.begin() as session:
        session.add_all(
            Weight(
                google_data_point_id=f"apple:weight:{9 - at}",  # Read from the highest down.
                provider=APPLE,
                timestamp=NOON,
                kilograms=unreadable if text == "unreadable" else Decimal(text),
            )
            for at, text in enumerate(newest_first)
        )
    scope = module.BodyScope(apple=True)
    async with sessions() as session:
        readers = module.body_readers(DashboardSources(), scope)
        series = (await module.body_series(session, NOON - DAY, NOON + DAY, readers, 10))["weight"]
        profile = await module.dashboard_profile(session, NOON + DAY, DashboardSources(), scope)
    [point] = series.points
    assert (point.value, tuple(point.uncertainties)) == (value, uncertainties)
    assert series.unreadable == []
    assert point.profile_item() == profile["weight"]
