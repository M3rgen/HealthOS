"""The downgrade must preserve grants and ambiguous remote delivery evidence."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from support.migration_chain import HEAD, MANAGED_WORK

from app.models.plugins import InstalledPlugin, PluginSendDelivery, PluginSendGrant

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("grant_only", (True, False), ids=("grant", "delivery"))
def test_downgrade_keeps_both_sender_tables_and_their_evidence(database_url, migrated, grant_only):
    engine = create_engine(make_url(database_url).set(drivername="postgresql+psycopg"))
    plugin = "example.outbound"
    attempt = str(uuid4())
    try:
        with engine.begin() as connection:
            connection.execute(
                InstalledPlugin.__table__.insert().values(id=plugin, registry_identity="synthetic")
            )
            data = {"plugin_id": plugin, "sender": "summary"}
            if grant_only:
                target = PluginSendGrant
                data.update(
                    epoch=attempt, authority_sha256="1" * 64, triggers=["manual"], enabled=True
                )
            else:
                target = PluginSendDelivery
                data.update(
                    id=attempt,
                    dedupe_sha256="1" * 64,
                    selection_sha256="2" * 64,
                    request_sha256="3" * 64,
                    grant_epoch=str(uuid4()),
                    status="ambiguous",
                    destination="api.example.org",
                    attempts=1,
                    request_bytes=12,
                    lease_owner=str(uuid4()),
                    lease_expires_at=datetime.now(UTC),
                )
            table = target.__table__
            connection.execute(table.insert().values(**data))
            before = connection.execute(select(table)).one()
        with pytest.raises(RuntimeError, match=table.name + " holds rows"):
            command.downgrade(migrated, MANAGED_WORK)
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == HEAD
            assert {PluginSendDelivery.__tablename__, PluginSendGrant.__tablename__} <= set(
                inspect(connection).get_table_names()
            )
            assert connection.execute(select(table)).one() == before
    finally:
        engine.dispose()
