"""Webhook batch guards: unknown batches, unverified replays and a lost owner connection."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import OperationalError

from app.db.contracts import OwnershipLost
from app.sync import webhook_processing
from app.sync.webhook_processing import WebhookBatchProcessor

NOW = datetime(2026, 9, 1, 12, tzinfo=UTC)


async def test_an_unknown_legacy_batch_is_refused(sessions):
    processor = WebhookBatchProcessor(sessions, None, {"steps"})
    with pytest.raises(ValueError, match="Unknown webhook batch: missing"):
        await processor.prepare_existing_batch("missing")


def test_a_replay_is_stale_unless_recently_verified():
    age = webhook_processing.SIGNED_REPLAY_MAX_AGE
    assert webhook_processing._stale(None, NOW)  # never verified: never trusted as fresh
    assert not webhook_processing._stale(NOW - age, NOW)
    assert webhook_processing._stale(NOW - age - timedelta(seconds=1), NOW)
    assert not webhook_processing._stale((NOW - age).replace(tzinfo=None), NOW)


class Lost:
    @asynccontextmanager
    async def begin(self):
        raise OperationalError("SELECT 1", None, OSError("synthetic"))
        yield


async def test_a_lost_owner_connection_is_lost_ownership(sessions):
    await webhook_processing._owner_check(sessions)()  # a live connection passes
    with pytest.raises(OwnershipLost, match="webhook ownership connection was lost"):
        await webhook_processing._owner_check(Lost())()
