"""Exercise candidate configuration isolation using the restricted PostgreSQL app role."""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_pg_app_role import provisioned as provisioned

from app.services.operations.plugin_state_storage import ActivationPointers
from tests.test_plugin_api import interrupted_configuration, management_site, upgrade_candidate

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "workflow",
    [upgrade_candidate, interrupted_configuration],
    ids=["upgrade", "interrupted-profile"],
)
async def test_authenticated_profile_lifecycle(provisioned, tmp_path, workflow):
    _, engine = provisioned
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with management_site(
        sessions, ActivationPointers(tmp_path / "pointers"), tmp_path
    ) as site:
        await workflow(site)
