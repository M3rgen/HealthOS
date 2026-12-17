"""Mixed-provider JSON digests captured from deliberately synthetic provider inputs.

After an intentional fixture change, regenerate with
``pytest -q --tb=short --showlocals tests/test_provider_characterization.py``:
capture each case's computed ``digest`` into EXPECTED, then rerun without updating.
The JSON still comes from the real readers; never substitute hand-edited output.
"""

import re
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from derived_records import snapshot
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from starlette.responses import JSONResponse
from support.clock import freeze_app_clock
from test_dashboard_characterization import seed, strip_displayed_selections
from test_garmin_normalize import DAY, archive_day

from app.models.health import ExerciseSession
from app.services.dashboard_views.dashboard import dashboard_data
from app.services.dashboard_views.dashboard_workouts import list_workouts
from app.services.identities.source_precedence import Policy
from app.services.providers.garmin_normalize import normalize_window
from app.services.readers.dashboard_queries import DashboardQuery

# Frozen response includes the definitions of selected and alternative HRV values.
EXPECTED = {
    ("UTC", False, "live"): "502afc0479fcdbe4b8dce3eb299b6afc02cfa1c7fbf09f7ec98dc538c088e629",
    (
        "Europe/Paris",
        False,
        "live",
    ): "73407f6c9a39ebf036c4c6b83edb3bd622843d8d9536b83bccf4b9fd60ccc49b",
    (
        "America/New_York",
        False,
        "live",
    ): "6fdc6fcfa44a43e1f20a97185e070261a0bb2c0ee405740d877fb7f565777d2a",
    ("UTC", True, "live"): "9e77909c66fffcf74028ab2848d231d9786e6976dbcf5fd5cd3d9bb4470f7f05",
    (
        "Europe/Paris",
        True,
        "live",
    ): "2c34bdeb02977257ef5cace4e7f31b3f7f9d4c256b617235613ba6a199225952",
    (
        "America/New_York",
        True,
        "live",
    ): "553458a240d0efd0a3c3fd6e064d80448af6d27550dffbc31fa14990f73496e9",
    ("UTC", False, "deleted"): "8668927d2ed2a447c78cbaba66221947b2f89328ba6463a4717ba9dbdfcca26c",
    (
        "Europe/Paris",
        False,
        "deleted",
    ): "282779b3c6d571b6e099a98b5d9b6368ccfb3c0e6fc3dbe4ecf9f98686ba95f6",
    (
        "America/New_York",
        False,
        "deleted",
    ): "b87706c7b165b364efd814811e7c3b338f4bb7a6162da6bea4e76fc4d061a02c",
    ("UTC", True, "deleted"): "a4ac5a82e270ef8162cf589f31b9b35b38e4a67c63a627546bfe2eb3b08e37c1",
    (
        "Europe/Paris",
        True,
        "deleted",
    ): "dd3fa7dfd09095ebcf272ced0da7c4e8fc599afd531836d325ea5048437943f8",
    (
        "America/New_York",
        True,
        "deleted",
    ): "ad7b95acae458fcb873182b1f35841d7a525030fb662406602b572f9406fa6f1",
    ("UTC", False, "valid"): "502afc0479fcdbe4b8dce3eb299b6afc02cfa1c7fbf09f7ec98dc538c088e629",
    (
        "Europe/Paris",
        False,
        "valid",
    ): "73407f6c9a39ebf036c4c6b83edb3bd622843d8d9536b83bccf4b9fd60ccc49b",
    (
        "America/New_York",
        False,
        "valid",
    ): "6fdc6fcfa44a43e1f20a97185e070261a0bb2c0ee405740d877fb7f565777d2a",
    ("UTC", True, "valid"): "9e77909c66fffcf74028ab2848d231d9786e6976dbcf5fd5cd3d9bb4470f7f05",
    (
        "Europe/Paris",
        True,
        "valid",
    ): "2c34bdeb02977257ef5cace4e7f31b3f7f9d4c256b617235613ba6a199225952",
    (
        "America/New_York",
        True,
        "valid",
    ): "553458a240d0efd0a3c3fd6e064d80448af6d27550dffbc31fa14990f73496e9",
}


@pytest.mark.parametrize("zone", ["UTC", "Europe/Paris", "America/New_York"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("mode", ["live", "deleted", "valid"])
async def test_mixed_provider_json_stays_identical(sessions, monkeypatch, zone, reverse, mode):
    freeze_app_clock(monkeypatch, datetime(2026, 11, 7, 12, tzinfo=UTC))
    await seed(sessions, DAY, zone)
    await archive_day(sessions)
    async with sessions.begin() as session:
        await normalize_window(session, DAY, DAY)
        exercise = (await session.scalars(select(ExerciseSession))).one()
        exercise.id = UUID(int=100)
    policy = (
        Policy(activity=("FITBIT", "GARMIN"), health=("GARMIN", "FITBIT")) if reverse else Policy()
    )
    async with sessions() as session:
        before = await snapshot(session)
        data = await dashboard_data(
            session,
            policy=policy,
            include_source_deleted=mode != "live",
            valid_sources_only=mode == "valid",
            query=DashboardQuery(DAY, 3, zone),
            include_selected_sources=True,
        )
        workouts = await list_workouts(session, DAY, ZoneInfo(zone))
        selection_key = data.pop("selection_key")
        assert isinstance(selection_key, str) and re.fullmatch(r"[0-9a-f]{16}", selection_key)
        strip_displayed_selections(data, providers={"GOOGLE", "GARMIN"})
        body = JSONResponse(jsonable_encoder({"dashboard": data, "workouts": workouts})).body
        digest = sha256(body).hexdigest()
        assert await snapshot(session) == before
        assert digest == EXPECTED[zone, reverse, mode]
